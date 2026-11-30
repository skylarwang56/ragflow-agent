"""探针兼容性模块 plan→apply 的离线 Mock 永久测试（二轮补充指令1/3）。

模块位置：``src/brflow/publish/probe_compat.py``（可入库；M 追认位置）。
覆盖：
- plan 阶段一次性生成并持久化图片、Bundle 快照与完整 PublishPlan（自足执行副本）；
- apply 阶段加载同一执行副本：校验 Bundle 哈希、图片哈希与精确目标，不重新生成图片；
- **main 入口在任何网络请求前完成全部校验**：批准绑定不一致 / 命令行目标不一致 /
  图片缺失或被篡改 / Bundle 篡改 → rc=2 且 **零新增网络请求**（plan 预检之后的
  request_log 必须保持原样）。
全部走 FakeRagFlow + MockTransport，无真实网络、无环境密钥。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from brflow.adapters.ragflow import RagFlowClient
from brflow.knowledge.contracts import KnowledgeBundle, PublishPlan, PublishTarget
from brflow.publish import probe_compat as module
from brflow.publish.naming import carrier_document_name
from brflow.publish.probe_compat import main, phase_apply, phase_plan
from tests.unit.delivery_samples import FAKE_PNG_BYTES
from tests.unit.fake_ragflow_c import FakeRagFlow

BASE_URL = "https://ragflow.example.invalid"
DATASET_ID = "demo-dataset-0000"


class _Key:
    def auth_headers(self):
        return {"Authorization": "Bearer fictional-probe-key"}


def _args(tmp_path):
    store_root = tmp_path / "probe-store"
    store_root.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        store_root=store_root, assets_dir=store_root / "assets", timeout=5.0,
        poll_interval=0.01, max_poll_attempts=4, key="fictional-probe-key",
        approve_batch=None)


def _client(fake):
    return RagFlowClient(BASE_URL, _Key(), dataset_id=DATASET_ID,
                         transport=httpx.MockTransport(fake.handler))


def _target(dataset_id: str = DATASET_ID):
    return PublishTarget(base_url=BASE_URL, dataset_id=dataset_id)


def _plan_and_load(tmp_path, fake):
    args = _args(tmp_path)
    target = _target()
    client = _client(fake)
    plan_path = args.store_root / "plan.json"
    assert phase_plan(args, client, target, plan_path) == 0
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    return args, target, client, plan_path, data


def _log_len(fake) -> int:
    """plan 阶段预检的合法请求数；apply 拒绝路径必须零新增。"""
    return len(fake.request_log)


def _patch_client(fake, monkeypatch):
    """main 内构造的任何客户端都指向 fake；据此断言拒绝路径零新增请求。"""

    def factory(base_url, credentials, *, dataset_id, timeout=30.0, **kw):
        return RagFlowClient(base_url, credentials, dataset_id=dataset_id,
                             timeout=timeout, transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(module, "RagFlowClient", factory)


# ------------------------------------------------------------------ 执行副本
def test_plan_persists_image_bundle_and_full_plan(tmp_path):
    fake = FakeRagFlow()
    args, target, client, plan_path, data = _plan_and_load(tmp_path, fake)
    # 完整计划：字段齐全，可原地重建 PublishPlan
    plan = PublishPlan.model_validate({
        "batch_id": data["batch_id"],
        "bundle_business_sha256": data["bundle_business_sha256"],
        "target": data["target"],
        "operator": data["operator"],
        "created_at": data["created_at"],
        "actions": data["actions"],
        "warnings": data["warnings"],
    })
    assert plan.actions and plan.target == target
    # 图片已生成并持久化；Bundle 快照与图片字节、业务哈希三方一致
    png = Path(data["image"]["path"]).read_bytes()
    assert hashlib.sha256(png).hexdigest() == data["bundle"]["assets"][0]["sha256"]
    assert data["bundle_business_sha256"] == data["bundle"]["business_sha256"]
    # 载体命名绑定 bundle 业务哈希（修正后的调用参数），且无命名空间冲突
    bundle = KnowledgeBundle.model_validate(data["bundle"])
    carrier = carrier_document_name(bundle.assets[0], bundle=bundle)
    assert data["bundle_business_sha256"] in carrier
    assert data["namespace_collisions"] == []


def test_apply_loads_same_execution_copy_and_finishes(tmp_path):
    fake = FakeRagFlow()
    args, target, client, plan_path, data = _plan_and_load(tmp_path, fake)
    image_path = Path(data["image"]["path"])
    image_before = image_path.read_bytes()
    args.approve_batch = data["batch_id"]
    rc = phase_apply(args, client, target, plan_path,
                     transport=httpx.MockTransport(fake.handler))
    assert rc == 0
    reports = list(args.store_root.glob("probe-report-*.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["finished"] is True and report["repeat_finished"] is True
    # apply 未改写持久化图片（同一执行副本）
    assert image_path.read_bytes() == image_before


def test_apply_rejects_tampered_image_and_does_not_regenerate(tmp_path):
    fake = FakeRagFlow()
    args, target, client, plan_path, data = _plan_and_load(tmp_path, fake)
    image_path = Path(data["image"]["path"])
    image_path.write_bytes(FAKE_PNG_BYTES)  # 换成另一个合法 PNG（与计划哈希不同）
    args.approve_batch = data["batch_id"]
    rc = phase_apply(args, client, target, plan_path,
                     transport=httpx.MockTransport(fake.handler))
    assert rc == 2
    # 关键断言：apply 未重新生成图片覆盖执行副本（否则哈希校验形同虚设）
    assert image_path.read_bytes() == FAKE_PNG_BYTES
    assert list(args.store_root.glob("probe-report-*.json")) == []


# ------------------------------------------------------- main 前置校验（零请求）
def _main_argv(tmp_path, plan_path, batch, *, dataset_id=DATASET_ID):
    return ["--base-url", BASE_URL, "--dataset-id", dataset_id,
            "--phase", "apply", "--plan-file", str(plan_path),
            "--approve-batch", batch,
            "--store-root", str(tmp_path / "probe-store"),
            "--assets-dir", str(tmp_path / "probe-store" / "assets")]


def test_main_rejects_wrong_approve_batch_before_any_request(tmp_path, monkeypatch):
    fake = FakeRagFlow()
    _, _, _, plan_path, data = _plan_and_load(tmp_path, fake)
    _patch_client(fake, monkeypatch)
    baseline = _log_len(fake)
    rc = main(_main_argv(tmp_path, plan_path, "batch_other_0000"), key="fictional")
    assert rc == 2
    assert len(fake.request_log) == baseline, \
        f"apply 拒绝期间出现新增请求：{fake.request_log[baseline:]}"


def test_main_rejects_target_mismatch_before_any_request(tmp_path, monkeypatch):
    fake = FakeRagFlow()
    _, _, _, plan_path, data = _plan_and_load(tmp_path, fake)
    _patch_client(fake, monkeypatch)
    baseline = _log_len(fake)
    rc = main(_main_argv(tmp_path, plan_path, data["batch_id"],
                         dataset_id="other-dataset-9999"), key="fictional")
    assert rc == 2
    assert len(fake.request_log) == baseline, \
        f"apply 拒绝期间出现新增请求：{fake.request_log[baseline:]}"


def test_main_rejects_bundle_tamper_before_any_request(tmp_path, monkeypatch):
    fake = FakeRagFlow()
    _, _, _, plan_path, data = _plan_and_load(tmp_path, fake)
    data["bundle"]["units"][0]["title"] += "（apply 前被篡改）"
    plan_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    _patch_client(fake, monkeypatch)
    baseline = _log_len(fake)
    rc = main(_main_argv(tmp_path, plan_path, data["batch_id"]), key="fictional")
    assert rc == 2
    assert len(fake.request_log) == baseline, \
        f"apply 拒绝期间出现新增请求：{fake.request_log[baseline:]}"


def test_main_rejects_missing_image_before_any_request(tmp_path, monkeypatch):
    fake = FakeRagFlow()
    _, _, _, plan_path, data = _plan_and_load(tmp_path, fake)
    Path(data["image"]["path"]).unlink()
    _patch_client(fake, monkeypatch)
    baseline = _log_len(fake)
    rc = main(_main_argv(tmp_path, plan_path, data["batch_id"]), key="fictional")
    assert rc == 2
    assert len(fake.request_log) == baseline, \
        f"apply 拒绝期间出现新增请求：{fake.request_log[baseline:]}"


def test_main_rejects_tampered_image_before_any_request(tmp_path, monkeypatch):
    fake = FakeRagFlow()
    _, _, _, plan_path, data = _plan_and_load(tmp_path, fake)
    image_path = Path(data["image"]["path"])
    image_path.write_bytes(FAKE_PNG_BYTES)
    _patch_client(fake, monkeypatch)
    baseline = _log_len(fake)
    rc = main(_main_argv(tmp_path, plan_path, data["batch_id"]), key="fictional")
    assert rc == 2
    assert len(fake.request_log) == baseline, \
        f"apply 拒绝期间出现新增请求：{fake.request_log[baseline:]}"
    assert image_path.read_bytes() == FAKE_PNG_BYTES  # 未重新生成覆盖
