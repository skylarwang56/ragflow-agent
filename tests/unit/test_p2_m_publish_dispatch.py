"""M 分流组合验证（OBS-C-009 M 侧）：P1/P2 发布服务按布局分流。

依据：M.md §13.2 与用户指令（2026-11-03）——由 C 补齐冻结接口 check(batch_id)；
M 确认批次布局持久化并完成 P1/P2 服务分流；用实际服务组合验证
plan/apply/check/resume、旧批次兼容和错误路径，通过后才接入默认网页发布路径。

覆盖边界（诚实记录）：
- FakeRagFlow MockTransport 内存态组合验证（无真实网络）；真实 RAGFlow 验证由
  M 获批探针单独执行并单独记录，本文件不替代、不冒充；
- 单文档 check(batch_id) 已由 C 交付（本地核对 + remote_check_client_factory
  远端核对；工厂为 C 标注的 M 接线裁定项，本文件验证两种注入态）：无凭据→
  如实未确认（None）；有凭据→Mock 远端核对一致。真实 RAGFlow 由 M 获批探针
  单独执行并单独记录；
- 旧批次兼容 = 既有 batches_dir 根零迁移：dispatch 出现前直接落盘的旧布局
  批次照常路由（存储根分离即归属依据）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from brflow.auth.service import load_identities
from brflow.errors import BrflowError
from brflow.integration.publish_entry import build_publish_dispatch, derive_bundle
from brflow.knowledge.contracts import (
    REMOTE_LAYOUT_LEGACY,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    BatchAuthorization,
    BatchState,
    UnitPublishStatus,
    UnitRemoteState,
)
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.publish import FileBatchStore
from brflow.review.service import approve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from tests.unit.delivery_samples import DEMO_TARGET
from tests.unit.fake_ragflow_c import FakeRagFlow
from tests.unit.test_delivery_a_parser import build_delivery_a_manual

_IDENTITIES = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"


class _Creds:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer fictional-dispatch-key"}


CREDS = _Creds()


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'dispatch.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    registry = load_identities(_IDENTITIES)
    return store, engine, registry


def _approved_bundle(env, settings, tmp_path, name: str):
    """虚构 DOCX → 解析 → 处理 → 逐对象批准 → 确定性编译 bundle（纵向既有链）。"""
    store, engine, registry = env
    bob = registry.actor("bob")
    docx_path = build_delivery_a_manual(tmp_path / name / "delivery_a_manual.docx")
    doc_id = register_document(store, settings, docx_path, fictional=True)
    task_id = f"task_dispatch_{name}"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    run_task(store, engine, task_id, bob)
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        approve(store, engine, bob, oid, ver)
    return derive_bundle(store, settings, task_id, actor="bob")


def _dispatch(store, settings, registry, tmp_path, fake, *, include_single=True):
    return build_publish_dispatch(
        store, settings, registry, batches_dir=tmp_path / "batches",
        transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6, include_single=include_single)


def _authz(plan, bundle) -> BatchAuthorization:
    return BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=plan.target.fingerprint, granted_by="alice",
        granted_at=_utc(), note="虚构分流批次授权")


def test_dispatch_legacy_cycle_plan_apply_check_resume(env, settings, tmp_path):
    """旧布局经 dispatch 全周期：plan→apply→check→resume 幂等，无新增网络写入。"""
    store, engine, registry = env
    bundle = _approved_bundle(env, settings, tmp_path, "legacy")
    fake = FakeRagFlow()
    dispatch, gate = _dispatch(store, settings, registry, tmp_path, fake)

    plan = dispatch.plan(bundle, DEMO_TARGET, "bob")
    assert plan.layout == REMOTE_LAYOUT_LEGACY, "默认路由必须仍为 P1 旧布局"
    result = dispatch.apply(plan, _authz(plan, bundle), bundle, CREDS, gate)
    assert result.finished and result.errors == [], f"旧布局发布未完成：{result.errors}"

    chk = dispatch.check(plan.batch_id)
    assert chk.exists and chk.finished and chk.consistent is True

    writes = len(fake.request_log)
    resumed = dispatch.resume(plan.batch_id, CREDS, gate)
    assert resumed.finished and resumed.errors == []
    assert len(fake.request_log) == writes, "已完成批次 resume 不得新增网络写入"


def test_dispatch_routes_preexisting_legacy_batch(env, settings, tmp_path):
    """旧批次兼容：dispatch 出现前直接落盘的旧布局批次，check 正常路由核对；
    记账不完整的旧批次 resume 按受控规则停下 unresolved，不盲目重发。"""
    store, engine, registry = env
    fake = FakeRagFlow()
    legacy_store = FileBatchStore(tmp_path / "batches")
    legacy_store.save(BatchState(
        batch_id="pb_old_legacy_001", bundle_business_sha256="0" * 64,
        target_fingerprint=DEMO_TARGET.fingerprint, operator="bob", status="done",
        units={"u_old_1": UnitRemoteState(
            unit_id="u_old_1", status=UnitPublishStatus.ACTIVE, chunk_id="chunk_old_1",
            payload_sha256="a" * 64, readback_sha256="a" * 64, retrievable=True,
            assets={})}), None)
    dispatch, gate = _dispatch(store, settings, registry, tmp_path, fake)

    chk = dispatch.check("pb_old_legacy_001")
    assert chk.exists and chk.finished and chk.consistent is True

    resumed = dispatch.resume("pb_old_legacy_001", CREDS, gate)
    assert resumed.finished is False
    assert any("恢复输入不完整" in e for e in resumed.errors), resumed.errors
    assert legacy_store.load("pb_old_legacy_001").status == "unresolved", \
        "受控停机必须落盘（不盲目重发、可人工核查后续接）"


def test_dispatch_single_doc_cycle_and_check(env, settings, tmp_path):
    """单文档布局经 dispatch：plan→apply→resume 幂等；check 本地核对 + 远端核对
    （凭据注入为 C 标注的 M 裁定项）：无凭据→如实未确认，有凭据→Mock 远端一致。"""
    store, engine, registry = env
    bundle = _approved_bundle(env, settings, tmp_path, "single")
    fake = FakeRagFlow()
    dispatch, gate = _dispatch(store, settings, registry, tmp_path, fake)

    plan = dispatch.plan(bundle, DEMO_TARGET, "bob",
                         layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)
    assert plan.layout == REMOTE_LAYOUT_SINGLE_DOCUMENT
    result = dispatch.apply(plan, _authz(plan, bundle), bundle, CREDS, gate)
    assert result.finished and result.errors == [], f"单文档 Mock 发布未完成：{result.errors}"

    resumed = dispatch.resume(plan.batch_id, CREDS, gate)
    assert resumed.finished and resumed.errors == []

    chk_local = dispatch.check(plan.batch_id)
    assert chk_local.exists and chk_local.finished
    assert chk_local.consistent is None, "未注入远端核对凭据时必须如实未确认"
    assert "未注入" in (chk_local.details.get("remote", {}).get("reason") or "")

    dispatch_remote, _gate2 = build_publish_dispatch(
        store, settings, registry, batches_dir=tmp_path / "batches",
        transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6,
        remote_check_credentials=CREDS)
    chk_remote = dispatch_remote.check(plan.batch_id)
    assert chk_remote.finished
    assert chk_remote.consistent is True, \
        f"Mock 远端核对未通过：{chk_remote.details}"
    assert chk_remote.details["remote"]["executed"] is True


def test_dispatch_error_paths(env, settings, tmp_path):
    """错误路径：未知批次、未知布局拒绝路由、未装配单文档通道显式拒绝。"""
    store, engine, registry = env
    bundle = _approved_bundle(env, settings, tmp_path, "errors")
    fake = FakeRagFlow()
    dispatch, gate = _dispatch(store, settings, registry, tmp_path, fake)

    chk = dispatch.check("pb_unknown_001")
    assert chk.exists is False
    with pytest.raises(BrflowError, match="无法确定布局归属"):
        dispatch.resume("pb_unknown_001", CREDS, gate)

    plan = dispatch.plan(bundle, DEMO_TARGET, "bob")
    bad = plan.model_copy(update={"layout": "future_layout_x"})
    with pytest.raises(BrflowError, match="不可路由"):
        dispatch.apply(bad, _authz(bad, bundle), bundle, CREDS, gate)

    dispatch2, _gate2 = _dispatch(store, settings, registry, tmp_path, fake,
                                  include_single=False)
    with pytest.raises(BrflowError, match="未装配"):
        dispatch2.plan(bundle, DEMO_TARGET, "bob",
                       layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)


def test_dispatch_dual_root_ownership_conflict_rejected(env, settings, tmp_path):
    """OBS-M-005：同一 batch_id 落在两根 → 归属冲突必须明确拒绝——

    check/resume 不调用任一服务、不推进任何记账；apply 拒绝在另一根已有同批次
    时创建第二份归属（两个方向同验）。单根存在/均不存在的行为由既有用例钉住。
    """
    store, engine, registry = env
    bundle = _approved_bundle(env, settings, tmp_path, "conflict")
    fake = FakeRagFlow()
    dispatch, gate = _dispatch(store, settings, registry, tmp_path, fake)
    legacy_root = FileBatchStore(tmp_path / "batches")
    single_root = FileBatchStore(tmp_path / "batches" / "single_document_v1")

    def _minimal(batch_id: str) -> BatchState:
        return BatchState(
            batch_id=batch_id, bundle_business_sha256="0" * 64,
            target_fingerprint=DEMO_TARGET.fingerprint, operator="bob",
            status="done",
            units={"u_dual": UnitRemoteState(
                unit_id="u_dual", status=UnitPublishStatus.ACTIVE,
                chunk_id="chunk_dual", payload_sha256="a" * 64,
                readback_sha256="a" * 64, retrievable=True, assets={})})

    # 双根同批次：check / resume 一律拒绝
    legacy_root.save(_minimal("pb_dual_001"), None)
    single_root.save(_minimal("pb_dual_001"), None)
    with pytest.raises(BrflowError, match="归属冲突"):
        dispatch.check("pb_dual_001")
    with pytest.raises(BrflowError, match="归属冲突"):
        dispatch.resume("pb_dual_001", CREDS, gate)

    # apply 第二归属拒绝（旧布局方向）：legacy plan 的 batch_id 预置进单文档根
    plan = dispatch.plan(bundle, DEMO_TARGET, "bob")
    single_root.save(_minimal(plan.batch_id), None)
    before = len(fake.request_log)
    with pytest.raises(BrflowError, match="第二份归属"):
        dispatch.apply(plan, _authz(plan, bundle), bundle, CREDS, gate)
    assert len(fake.request_log) == before, "拒绝时不得调用任何服务（零网络写入）"

    # apply 第二归属拒绝（单文档方向）：single plan 的 batch_id 预置进旧布局根
    plan_s = dispatch.plan(bundle, DEMO_TARGET, "bob",
                           layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)
    legacy_root.save(_minimal(plan_s.batch_id), None)
    before = len(fake.request_log)
    with pytest.raises(BrflowError, match="第二份归属"):
        dispatch.apply(plan_s, _authz(plan_s, bundle), bundle, CREDS, gate)
    assert len(fake.request_log) == before, "拒绝时不得调用任何服务（零网络写入）"

    # 冲突批次未被任何拒绝路径改动（记账保持调用方原样，可人工核查处置）
    assert legacy_root.load("pb_dual_001").status == "done"
    assert single_root.load("pb_dual_001").status == "done"
