"""run_probe 独立核验语义（探针交接补充指令3 + 二轮补充2）。

探针必须独立读取远端正文、图片与召回结果（不信任服务自报证据），且：
- 覆盖**全部图片载体**（含共享资产回退场景的载体文档）；
- 检查 **OCR 碎片未召回**（载体上不得残留有效非主题 chunk；检索不得返回非主题项）；
- **有效业务 chunk 数量与预期映射一致**（每 ACTIVE unit 恰一主题 chunk，无重复无碎片）；
- "主题命中但碎片泄漏"必须整体 finished=false。
任一独立检查或重复执行失败，整体 ``finished`` 必须为 false。
全 Mock，无真实网络；改写层只作用于独立核验客户端，被测服务流不受影响。
"""
from __future__ import annotations

import json

import httpx

from brflow.publish.probe import run_probe
from tests.unit.delivery_samples import DEMO_TARGET, fictional_bundle
from tests.unit.fake_ragflow_c import FakeRagFlow
from tests.unit.test_delivery_c_service import _auth, _make, CREDS, GATE

_GHOST_ID = "chk_ghost_ocr_fragment"  # 模拟未被隔离的 OCR 碎片


class _RewriteTransport(httpx.BaseTransport):
    """仅作用于独立核验客户端的响应改写层（服务的 transport 由 _make 另行注入）。"""

    def __init__(self, inner, mode: str):
        self._inner = inner
        self._mode = mode

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._inner(request)
        path = request.url.path
        if self._mode == "body" and request.method == "GET" and path.endswith("/chunks"):
            payload = json.loads(response.read())
            for chunk in payload["data"]["chunks"]:
                chunk["content"] = "（独立核验时正文已被替换）"
            return httpx.Response(200, json=payload)
        if self._mode == "leak_body" and request.method == "GET" and path.endswith("/chunks"):
            payload = json.loads(response.read())
            payload["data"]["chunks"].append(
                {"id": _GHOST_ID, "content": "（未隔离的OCR碎片）", "available": True})
            payload["data"]["total"] = len(payload["data"]["chunks"])
            return httpx.Response(200, json=payload)
        if self._mode == "no_image" and path.startswith("/v1/document/image/"):
            return httpx.Response(404, json={"code": 102, "message": "image not found"})
        if self._mode == "recall" and path == "/api/v1/retrieval":
            payload = json.loads(response.read())
            payload["data"]["chunks"] = []
            return httpx.Response(200, json=payload)
        if self._mode == "leak_retrieval" and path == "/api/v1/retrieval":
            payload = json.loads(response.read())
            payload["data"]["chunks"].append(
                {"id": _GHOST_ID, "content": "（未隔离的OCR碎片）", "available": False})
            return httpx.Response(200, json=payload)
        return response


class _GateFailsOnCall:
    """第 n 次调用起拒绝的闸门替身：模拟重复执行失败（apply 在入口过 gate）。"""

    def __init__(self, fail_from_call: int):
        self._fail_from = fail_from_call
        self.calls = 0

    def verify_publishable(self, bundle, operator) -> None:
        self.calls += 1
        if self.calls >= self._fail_from:
            raise RuntimeError(f"第 {self.calls} 次调用拒绝（测试注入）")


def _plan_for(fake, tmp_path):
    service = _make(fake, tmp_path)
    bundle = fictional_bundle()
    return service, bundle, service.plan(bundle, DEMO_TARGET, "M")


def test_probe_happy_path_records_independent_evidence(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=httpx.MockTransport(fake.handler))
    assert report["finished"] and report["repeat_finished"]
    assert len(report["checks"]) == 2
    assert report["errors"] == []
    check1 = report["checks"][0]
    independent = check1["independent"]
    # 两个 unit（载体路径 + 容器路径）都有独立正文读取、哈希一致与召回命中
    units = independent["units"]
    assert set(units) == {"unit_demo_account_application", "unit_demo_appendix_download"}
    for item in units.values():
        assert item["body"]["available"] is True
        assert item["body"]["matches_payload"] is True
        assert item["recall"]["hit"] is True
    # 全部图片载体：image_01 载体被独立读取（非空字节 + image/*）
    images = units["unit_demo_account_application"]["images"]
    assert images["image_01"]["bytes"] > 0
    assert images["image_01"]["content_type"].startswith("image/")
    assert check1["image_urls"]["image_01"]
    # 载体/容器级核验：本批映射文档全覆盖，无未隔离碎片
    documents = independent["documents"]
    assert documents, "至少覆盖一个图片载体文档"
    for entry in documents.values():
        assert entry["unexpected_active"] == []
    # 聚合核验：有效业务 chunk 数量与预期映射一致，无泄漏
    agg = independent["aggregate"]
    assert agg["expected_chunks"] == 2
    assert agg["count_matches"] is True
    assert agg["leaked"] == []
    # 服务仍回到 fake 的可检索口径：共 2 个有效 chunk，无重复
    assert len(fake.retrievable_chunks(list(fake.documents))) == 2


def test_probe_finished_false_when_remote_body_tampered(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=_RewriteTransport(fake.handler, "body"))
    assert report["finished"] is False
    assert report["repeat_finished"] is None  # 检查①失败即停，不进入重复执行
    assert report["checks"] == []
    assert any("哈希" in e or "正文" in e for e in report["errors"])


def test_probe_theme_hit_but_fragment_leak_in_retrieval(tmp_path):
    """主题命中但已隔离 OCR 碎片出现在召回中 → 整体 finished=false。"""
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=_RewriteTransport(fake.handler, "leak_retrieval"))
    assert report["finished"] is False
    assert report["checks"] == []
    assert report["repeat_finished"] is None
    assert any(("碎片" in e or "泄漏" in e) for e in report["errors"])


def test_probe_theme_hit_but_active_fragment_left_on_carrier(tmp_path):
    """主题命中但载体上残留有效（available=True）非主题 chunk → finished=false。"""
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=_RewriteTransport(fake.handler, "leak_body"))
    assert report["finished"] is False
    assert report["checks"] == []
    assert any(("碎片" in e or "未隔离" in e) for e in report["errors"])


def test_probe_finished_false_when_image_unreadable(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=_RewriteTransport(fake.handler, "no_image"))
    assert report["finished"] is False
    assert report["checks"] == []
    assert any("图片" in e for e in report["errors"])


def test_probe_finished_false_when_recall_misses(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, GATE,
                       transport=_RewriteTransport(fake.handler, "recall"))
    assert report["finished"] is False
    assert report["checks"] == []
    assert any("召回" in e for e in report["errors"])


def test_probe_finished_false_when_repeat_apply_fails(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    gate = _GateFailsOnCall(fail_from_call=2)  # 第一次放行，重复执行时拒绝
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, gate,
                       transport=httpx.MockTransport(fake.handler))
    assert gate.calls == 2
    assert report["repeat_finished"] is False
    assert report["finished"] is False
    assert len(report["checks"]) == 1  # 检查①已通过并保留；检查②不计入
    assert report["errors"]


def test_probe_apply_exception_reported_as_failure(tmp_path):
    fake = FakeRagFlow()
    service, bundle, plan = _plan_for(fake, tmp_path)
    gate = _GateFailsOnCall(fail_from_call=1)  # 首次即拒绝（异常路径）
    report = run_probe(service, plan, _auth(plan, bundle), bundle, CREDS, gate,
                       transport=httpx.MockTransport(fake.handler))
    assert report["finished"] is False
    assert report["repeat_finished"] is None
    assert report["checks"] == []
    assert report["errors"]
