"""M 主控纵向集成测试：虚构DOCX → 解析 → 批准 → 编译 → 快照 → Mock发布。

链路（执行单 §14.7/用户指令④）：A 的解析与虚构手册 → 既有 pipeline/审核 →
B 的编译（经 contracts 契约入口委托）→ knowledge 快照 → C 的发布服务
（FakeRagFlow 内存态 Mock，无真实网络）→ M 的 StorePublicationGate。

验证边界（诚实记录）：
- 覆盖：纵向闭环、完整主题同 unit（两子节+条件+图）、批准证据经 gate 当前
  状态核验、gate 拒绝时零网络写入、重复应用不产生重复写入、resume 幂等；
- 不覆盖（另行报告）：真实 RAGFlow 在线探针、ClinMate API 验证、前端渲染。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from brflow.auth.service import load_identities
from brflow.errors import VersionNotApprovedError
from brflow.integration import publish_entry as pe
from brflow.knowledge.contracts import (
    BatchAuthorization,
    CompileInputs,
    compile_bundle,
    compute_business_hash,
)
from brflow.knowledge.snapshot import write_knowledge_snapshot
from brflow.models.enums import ReviewState, TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.publish import FileBatchStore, RagFlowPublishService
from brflow.review.publish_gate import StorePublicationGate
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
        return {"Authorization": "Bearer fictional-vertical-key"}


CREDS = _Creds()


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'vertical.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    registry = load_identities(_IDENTITIES)
    return store, engine, registry


def _compile_inputs_from_store(store, settings, task_id: str, doc_id: str) -> CompileInputs:
    """M 接线层组装：委托产品函数 integration.publish_entry（单一实现来源）。"""
    return pe.assemble_compile_inputs(store, settings, task_id, actor="bob")


def test_vertical_fictional_docx_to_mock_publish(env, settings, tmp_path):
    store, engine, registry = env
    bob = registry.actor("bob")  # reviewer：可审可发（gate 角色）

    # 1. A：虚构手册 DOCX → 解析（真实本地确定性解析）
    docx_path = build_delivery_a_manual(tmp_path / "manual" / "delivery_a_manual.docx")
    doc_id = register_document(store, settings, docx_path, fictional=True)
    assert doc_id

    # 2. 既有 pipeline：任务执行至 pending_review，bob 逐对象批准
    task_id = "task_vertical_001"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    run_task(store, engine, task_id, bob)
    task = store.get_task(task_id)
    assert task.status == TaskStatus.PENDING_REVIEW
    scope_versions: dict[str, int] = task.scope["object_versions"]
    assert scope_versions, "任务 scope 应包含解析产出的对象版本"
    for oid, ver in scope_versions.items():
        approve(store, engine, bob, oid, ver, note="纵向测试批准（虚构）")
        obj = store.get_object(oid, ver)
        assert obj.review_state == ReviewState.APPROVED

    # 3. B：契约入口编译（委托 compiler）→ 两子节同 unit 的完整主题
    inputs = _compile_inputs_from_store(store, settings, task_id, doc_id)
    assert len(inputs.approvals) == len(scope_versions)
    bundle = compile_bundle(inputs)
    assert bundle.contract_version == "knowledge-contracts-v3"
    assert bundle.business_sha256 == compute_business_hash(bundle.units, bundle.assets)
    account_units = [u for u in bundle.units if "账号申请" in u.title]
    assert len(account_units) == 1, "账号申请必须恰好编译为一个完整主题 unit"
    account = account_units[0]
    body = account.body_text + "".join(p.body for p in account.parts)
    assert "统一收集用户信息并申请账户" in body and "模板获取" in body, \
        "两子节必须同 unit 且正文完整保留"
    assert account.asset_refs, "账号申请配图必须保留资产引用"

    # 4. B：knowledge.json 快照（现有文件完成协议，非发布动作）
    snap = write_knowledge_snapshot(store, engine, bundle, operator="bob", task_id=task_id)
    assert snap["kind"] == "knowledge"

    # 5. C：Mock 发布闭环（FakeRagFlow 内存态，无真实网络）
    fake = FakeRagFlow()  # 默认 base/dataset 与 DEMO_TARGET 一致
    svc = RagFlowPublishService(
        FileBatchStore(tmp_path / "batches"),
        http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=4,
        asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path).read_bytes(),
    )
    gate = StorePublicationGate(store, registry)
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    assert plan.actions, "计划必须可审查（含具体动作）"
    authz = BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint, granted_by="alice",
        granted_at=_utc(), note="纵向测试批次授权（虚构）")

    result = svc.apply(plan, authz, bundle, CREDS, gate)
    assert result.finished, f"发布未完成：{result.errors}"
    assert result.errors == []
    for st in result.units.values():
        assert st.status.value == "active"
        assert st.readback_sha256 == st.payload_sha256, "读回必须与提交载荷一致"
        assert st.retrievable is True
        for a in st.assets.values():
            assert a.url_verified and a.carrier_isolated is True
    assert fake.request_log, "Mock 链路应发生网络写入（gate 通过后）"
    writes_after_first_apply = len(fake.request_log)
    all_chunk_ids = {c["id"] for chunks in fake.chunks.values() for c in chunks}
    unit_chunk_ids = {st.chunk_id for st in result.units.values()}
    assert len(unit_chunk_ids) == len(result.units), "一主题一有效业务 chunk"
    assert unit_chunk_ids <= all_chunk_ids, "每个 unit chunk 必须真实存在于远端读回"

    # 6. 重复保护：同计划重复 apply → 直接返回 done，不产生新网络写入
    again = svc.apply(plan, authz, bundle, CREDS, gate)
    assert again.finished and again.errors == []
    assert len(fake.request_log) == writes_after_first_apply, "重复 apply 不得新增网络写入"

    # 7. resume 幂等：已完成批次 resume → finished，无新增写入
    resumed = svc.resume(plan.batch_id, CREDS, gate)
    assert resumed.finished
    assert len(fake.request_log) == writes_after_first_apply

    # 8. gate 拒绝（当前批准状态失效）：零网络写入
    first_oid = next(iter(scope_versions))
    store.update_review_state(first_oid, scope_versions[first_oid], ReviewState.PENDING_REVIEW)
    plan2 = svc.plan(bundle, DEMO_TARGET, "bob")  # 上一批次 done，可开新批次
    authz2 = BatchAuthorization(
        batch_id=plan2.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint, granted_by="alice",
        granted_at=_utc())
    log_len = len(fake.request_log)
    with pytest.raises(VersionNotApprovedError):
        svc.apply(plan2, authz2, bundle, CREDS, gate)
    assert len(fake.request_log) == log_len, "gate 拒绝必须发生在任何网络写入之前"

    # 9. （身份/角色校验已按用户 2026-10-30 决定撤回：本机单人模式，
    #     operator 仅审计语义；内容纪律核验见第 8 步与 stale-snapshot 测试。）


def test_vertical_gate_rejects_stale_approval_snapshot(env, settings, tmp_path):
    """批准证据快照 ≠ 现行批准记录时（批准后修订），gate 必须拒绝。"""
    store, engine, registry = env
    bob = registry.actor("bob")
    docx_path = build_delivery_a_manual(tmp_path / "manual2" / "delivery_a_manual.docx")
    doc_id = register_document(store, settings, docx_path, fictional=True)
    task_id = "task_vertical_002"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    run_task(store, engine, task_id, bob)
    scope_versions = store.get_task(task_id).scope["object_versions"]
    for oid, ver in scope_versions.items():
        approve(store, engine, bob, oid, ver)
    inputs = _compile_inputs_from_store(store, settings, task_id, doc_id)
    bundle = compile_bundle(inputs)

    # 篡改证据快照（模拟快照被改动/批准后重新生成了内容哈希）
    from brflow.knowledge.contracts import KnowledgeBundle
    data = bundle.model_dump(mode="json")
    data["approvals"][0]["record_hash"] = "0" * 64
    stale = KnowledgeBundle.model_validate(data)
    gate = StorePublicationGate(store, registry)
    with pytest.raises(VersionNotApprovedError):
        gate.verify_publishable(stale, "bob")
