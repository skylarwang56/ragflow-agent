"""OBS-M-024：发布链逐版本完整性核验（M，2026-11-05）。

背景（评审静态复核）：组装层直接读取当前流程关系、发布闸门只核对象状态与
批准记录，均未把当前正文、图片登记哈希及关系重算后与批准内容核对——两流程
共享步骤、其中一条关系丢失时，孤立步骤检查可通过、批准记录一致，最终可能
发布残缺流程（工作台完整性保护未覆盖发布入口）。

收口口径（评审建议）：复用并收敛现有逐版本完整性判据（workbench 共用判据：
position 主判据 + 持久化插入序存量兼容，同一已保存哈希为唯一事实），在发布
组装（assemble_compile_inputs）与执行闸门（StorePublicationGate）核验；不复制
第三套排序规则。关闭回归覆盖"共享步骤关系缺失"与"同版本内容漂移"；
apply 拒绝且零网络写入；存量旧序版本不误伤。

全部虚构数据 + SimulatedText/FakeRagFlow MockTransport，无真实网络。
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from brflow.adapters.simulated.adapters import SimulatedText
from brflow.auth.service import load_identities
from brflow.errors import BrflowError, PermissionDeniedError
from brflow.hashing import canonical_hash, object_content_payload
from brflow.integration import publish_entry as pe
from brflow.knowledge.contracts import compile_bundle
from brflow.models.enums import TaskStatus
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

ROOT = Path(__file__).resolve().parents[2]
_IDENTITIES = ROOT / "config" / "identities.example.json"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(
        f"sqlite:///{settings.data_root / 'publish_integrity.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text(
        _IDENTITIES.read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, registry


def _payload() -> dict:
    """两流程共享步骤 s2（f1: s1,s2,s3；f2: s2,s4）——单流程孤立检查无法
    发现的共享步骤关系缺失场景。"""
    steps = [{"otype": "step", "key": k, "title": f"（虚构）步骤{k}",
              "body": f"（虚构）步骤{k}正文。", "access_labels": ["general"],
              "applicability": {}, "source": {"section_id": None}}
             for k in ("s1", "s2", "s3", "s4")]
    flows = [
        {"otype": "process", "key": "f1", "title": "（虚构）流程一",
         "body": "（虚构）流程一正文。", "access_labels": ["general"],
         "applicability": {}, "source": {"section_id": None},
         "relations": [{"step_key": "s1", "position": 1, "conditions": {}},
                       {"step_key": "s2", "position": 2,
                        "conditions": {"note": "（虚构）共享步骤条件"}},
                       {"step_key": "s3", "position": 3, "conditions": {}}]},
        {"otype": "process", "key": "f2", "title": "（虚构）流程二",
         "body": "（虚构）流程二正文。", "access_labels": ["general"],
         "applicability": {}, "source": {"section_id": None},
         "relations": [{"step_key": "s2", "position": 1, "conditions": {}},
                       {"step_key": "s4", "position": 2, "conditions": {}}]}]
    return {"simulated": True,
            "document": {"filename": "fiction-publish-integrity.json",
                         "format": "json"},
            "sections": [], "images": [],
            "proposed_objects": steps + flows}


def _approved_task(store, engine, settings, registry, tmp_path, task_id: str,
                   pre_approve=None) -> dict:
    """跑任务 → bob 批准全部 → 返回 {title: (object_id, version)} 索引。

    pre_approve：批准前构造钩子（OBS-M-024 补充：批准绑定批准时点的保存
    哈希，"先构造旧口径、再批准"用本钩子表达，不把批准后改哈希写成允许）。"""
    payload_path = tmp_path / "fiction-publish-integrity.json"
    payload_path.write_text(json.dumps(_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    bob = registry.actor("bob")
    built = run_task(store, engine, task_id, bob,
                     adapters={"text": SimulatedText()})
    assert built.status == TaskStatus.PENDING_REVIEW
    if pre_approve is not None:
        pre_approve()
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        approve(store, engine, bob, oid, ver)
    by_title = {}
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        by_title[store.get_object(oid, ver).title] = (oid, ver)
    return by_title


def _delete_flow_relation_row(engine, flow_id: str, version: int,
                              position: int) -> None:
    with engine.begin() as conn:
        result = conn.execute(text(
            "DELETE FROM flow_steps WHERE flow_object_id=:oid "
            "AND flow_version=:ver AND position=:pos"),
            {"oid": flow_id, "ver": version, "pos": position})
        assert result.rowcount == 1


def test_assembly_refuses_shared_step_relation_missing(env, settings, tmp_path):
    """共享步骤关系缺失：另一流程仍引用该步骤（孤立检查可通过、批准记录一致），
    发布组装必须按逐版本完整性判据指名拒绝，不产出残缺流程的发布输入。"""
    store, engine, registry = env
    by_title = _approved_task(store, engine, settings, registry, tmp_path,
                              "task_pubint_shared")
    f1_id, f1_ver = by_title["（虚构）流程一"]
    pe.assemble_compile_inputs(store, settings, "task_pubint_shared",
                               actor="bob")  # 完整构成先确认可组装
    _delete_flow_relation_row(engine, f1_id, f1_ver, position=2)

    with pytest.raises(BrflowError) as exc:
        pe.assemble_compile_inputs(store, settings, "task_pubint_shared",
                                   actor="bob")
    assert f1_id in str(exc.value), "组装拒绝必须指名残缺对象"


def test_gate_refuses_relation_missing_and_apply_zero_network(env, settings, tmp_path):
    """执行闸门核验当前内容 == 获批内容：关系缺失 → PermissionDeniedError；
    经服务 apply 同样拒绝且零网络写入（gate 先于任何请求）。"""
    store, engine, registry2 = env
    by_title = _approved_task(store, engine, settings, registry2, tmp_path,
                              "task_pubint_gate")
    f1_id, f1_ver = by_title["（虚构）流程一"]

    bundle = compile_bundle(pe.assemble_compile_inputs(
        store, settings, "task_pubint_gate", actor="bob"))
    gate = StorePublicationGate(store, registry2)
    gate.verify_publishable(bundle, "bob")  # 完整构成先确认可发布

    fake = FakeRagFlow()
    transport = httpx.MockTransport(fake.handler)
    svc = RagFlowPublishService(
        FileBatchStore(tmp_path / "b"), transport=transport,
        poll_interval=0.01, max_poll_attempts=2,
        asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path)
        .read_bytes())
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    from datetime import datetime, timezone
    from brflow.knowledge.contracts import BatchAuthorization
    authz = BatchAuthorization(
        batch_id=plan.batch_id,
        bundle_business_sha256=plan.bundle_business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint,
        granted_by="bob", granted_at=datetime.now(timezone.utc).isoformat())

    _delete_flow_relation_row(engine, f1_id, f1_ver, position=2)

    class _Creds:
        def auth_headers(self):
            return {"Authorization": "Bearer fictional"}

    with pytest.raises(PermissionDeniedError):
        gate.verify_publishable(bundle, "bob")
    with pytest.raises(PermissionDeniedError):
        svc.apply(plan, authz, bundle, _Creds(), gate)
    assert fake.request_log == [], "闸门拒绝必须零网络写入"


def test_gate_refuses_same_version_content_drift(env, settings, tmp_path):
    """同版本内容漂移（绕过修订流程直改行）：组装层拒绝并指名漂移对象，
    不把漂移内容当作获批内容进入发布输入。闸门独立拦截见下一用例。"""
    store, engine, registry = env
    by_title = _approved_task(store, engine, settings, registry, tmp_path,
                              "task_pubint_drift")
    step_id, step_ver = by_title["（虚构）步骤s1"]
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET body=:b "
            "WHERE object_id=:oid AND version=:ver"),
            {"b": "（虚构）被直改的漂移正文。", "oid": step_id, "ver": step_ver})

    with pytest.raises(BrflowError) as exc:
        pe.assemble_compile_inputs(store, settings, "task_pubint_drift",
                                   actor="bob")
    assert step_id in str(exc.value)


def test_gate_content_check_refuses_drift_directly(env, settings, tmp_path):
    """闸门独立核验（不经组装层）：漂移发生在组装之后、apply 之前同样拦截。"""
    store, engine, registry = env
    by_title = _approved_task(store, engine, settings, registry, tmp_path,
                              "task_pubint_drift2")
    step_id, step_ver = by_title["（虚构）步骤s1"]
    bundle = compile_bundle(pe.assemble_compile_inputs(
        store, settings, "task_pubint_drift2", actor="bob"))
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET body=:b "
            "WHERE object_id=:oid AND version=:ver"),
            {"b": "（虚构）组装后被直改的正文。", "oid": step_id,
             "ver": step_ver})
    with pytest.raises(PermissionDeniedError):
        StorePublicationGate(store, registry).verify_publishable(bundle, "bob")


def test_publish_allows_legacy_insertion_order_flow(env, settings, tmp_path):
    """存量兼容不误伤：**批准前**构造旧口径（持久化插入序哈希）版本、随后
    批准——批准记录绑定旧口径哈希，判据以同一已保存哈希核对通过 → 组装与
    闸门照常放行（与工作台共用回退一致）。（OBS-M-024 补充订正：原构造为
    批准后重写哈希，恰是绑定判据必须拒绝的形态，不能作为存量兼容的证明。）"""
    store, engine, registry = env
    task_id = "task_pubint_legacy"

    def _make_legacy():
        """批准前：反转插入序并按旧口径重算保存哈希（批准将绑定该哈希）。"""
        scope = store.get_task(task_id).scope["object_versions"]
        f1_id, f1_ver = next(
            (oid, ver) for oid, ver in scope.items()
            if store.get_object(oid, ver).title == "（虚构）流程一")
        base = store.get_object(f1_id, f1_ver)
        rels = store.get_flow_relations(f1_id, f1_ver)
        legacy_rows = list(reversed(rels))
        legacy_hash = canonical_hash(object_content_payload(
            base, store.asset_hash_map(base.image_refs),
            relation_snapshot=[r.model_dump() for r in legacy_rows]))
        with engine.begin() as conn:
            store.replace_flow_relations_in_conn(conn, f1_id, f1_ver,
                                                 legacy_rows)
            store.update_object_hash_in_conn(conn, f1_id, f1_ver, legacy_hash)

    _approved_task(store, engine, settings, registry, tmp_path, task_id,
                   pre_approve=_make_legacy)

    inputs = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    assert inputs.flow_relations, "存量旧序版本必须照常进入发布输入"
    bundle = compile_bundle(inputs)
    StorePublicationGate(store, registry).verify_publishable(bundle, "bob")


def test_saved_hash_must_match_approval_record(env, settings, tmp_path):
    """OBS-M-024 补充关闭条件：批准后正文与保存哈希被同步改写、旧批准记录
    保留 → 保存哈希与批准记录内容哈希不一致。此时"实际内容==保存哈希"（内容
    判据）与"证据快照==批准记录"（快照核验）各自自洽，绑定核验是唯一拦截面：
    组装层指名拒绝、执行闸门拒绝、经服务 apply 拒绝且零网络写入。"""
    from brflow.errors import VersionNotApprovedError

    store, engine, registry = env
    by_title = _approved_task(store, engine, settings, registry, tmp_path,
                              "task_pubint_bind")
    step_id, step_ver = by_title["（虚构）步骤s1"]

    # 污染前：基线可组装、可发布（排除误伤），并预生成 plan/apply 驱动
    bundle = compile_bundle(pe.assemble_compile_inputs(
        store, settings, "task_pubint_bind", actor="bob"))
    gate = StorePublicationGate(store, registry)
    gate.verify_publishable(bundle, "bob")
    fake = FakeRagFlow()
    transport = httpx.MockTransport(fake.handler)
    svc = RagFlowPublishService(
        FileBatchStore(tmp_path / "b"), transport=transport,
        poll_interval=0.01, max_poll_attempts=2,
        asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path)
        .read_bytes())
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    from datetime import datetime, timezone
    from brflow.knowledge.contracts import BatchAuthorization
    authz = BatchAuthorization(
        batch_id=plan.batch_id,
        bundle_business_sha256=plan.bundle_business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint,
        granted_by="bob", granted_at=datetime.now(timezone.utc).isoformat())

    # 攻击：正文与保存哈希一起改为 H2，批准记录仍绑 H1
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET body=:b "
            "WHERE object_id=:oid AND version=:ver"),
            {"b": "（虚构）批准后被整体替换且保存哈希同步重算的正文。",
             "oid": step_id, "ver": step_ver})
    replaced = store.get_object(step_id, step_ver)
    h2 = canonical_hash(object_content_payload(
        replaced, store.asset_hash_map(replaced.image_refs)))
    with engine.begin() as conn:
        store.update_object_hash_in_conn(conn, step_id, step_ver, h2)

    # 组装层：保存哈希 != 批准记录哈希 → 指名拒绝
    with pytest.raises(BrflowError) as exc:
        pe.assemble_compile_inputs(store, settings, "task_pubint_bind",
                                   actor="bob")
    assert step_id in str(exc.value), "组装拒绝必须指名绑定失效对象"

    # 执行闸门：现行批准记录不再覆盖当前保存内容
    with pytest.raises(VersionNotApprovedError):
        gate.verify_publishable(bundle, "bob")

    class _Creds:
        def auth_headers(self):
            return {"Authorization": "Bearer fictional"}

    # 经服务 apply：同样拒绝且零网络写入
    with pytest.raises(BrflowError):
        svc.apply(plan, authz, bundle, _Creds(), gate)
    assert fake.request_log == [], "绑定拒绝必须零网络写入"


def test_pending_bundle_refused_by_publish_apply(env, settings, tmp_path):
    """统一 MD 免批准交付通道的发布侧防线（契约层显式拒绝）：
    pending 任务经 ``require_approvals=False`` 可编译为交付 bundle
    （approval_coverage="partial"，批准证据如实为空），但 verify_apply_inputs
    拒绝非 complete bundle；执行闸门独立拒绝；经服务 apply 在首个网络请求
    之前拒绝且零网络写入——免批准交付物不能借发布通道外发。"""
    from datetime import datetime, timezone

    from brflow.errors import ContractError, VersionNotApprovedError
    from brflow.knowledge.contracts import BatchAuthorization

    store, engine, registry = env
    task_id = "task_pubint_pending"
    payload_path = tmp_path / "fiction-publish-integrity.json"
    payload_path.write_text(json.dumps(_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    bob = registry.actor("bob")
    built = run_task(store, engine, task_id, bob,
                     adapters={"text": SimulatedText()})
    assert built.status == TaskStatus.PENDING_REVIEW

    bundle = compile_bundle(pe.assemble_compile_inputs(
        store, settings, task_id, actor="bob", require_approvals=False))
    assert bundle.approval_coverage == "partial", \
        "免批准交付快照必须如实标记批准覆盖不完整"
    assert bundle.approvals == [], "pending 交付物不得伪造批准证据"

    # 执行闸门独立拒绝（与契约层互为双保险）
    gate = StorePublicationGate(store, registry)
    with pytest.raises(VersionNotApprovedError):
        gate.verify_publishable(bundle, "bob")

    fake = FakeRagFlow()
    transport = httpx.MockTransport(fake.handler)
    svc = RagFlowPublishService(
        FileBatchStore(tmp_path / "b"), transport=transport,
        poll_interval=0.01, max_poll_attempts=2,
        asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path)
        .read_bytes())
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    authz = BatchAuthorization(
        batch_id=plan.batch_id,
        bundle_business_sha256=plan.bundle_business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint,
        granted_by="bob", granted_at=datetime.now(timezone.utc).isoformat())

    class _Creds:
        def auth_headers(self):
            return {"Authorization": "Bearer fictional"}

    with pytest.raises(ContractError):
        svc.apply(plan, authz, bundle, _Creds(), gate)
    assert fake.request_log == [], "契约层拒绝必须零网络写入"
