"""WP2 修复永久测试（P0 评审 R4/R5/R6 探针的等价落库版本）：

- R4 审计链并发追加：prev_hash 唯一约束 + append_event 同事务重读链头重试——
  双线程屏障并发 approve → 两次批准均成功、恰一次唯一冲突重试、verify 零断链；
  单进程连发 50 条事件链完整；
- R5 resolve 越权：消解前校验 finding 主体资源可见性（默认拒绝）——受限资产
  的阻断 finding 不可被不可见该资产的 reviewer 消解，状态零更新；可见者可正常
  消解；finding 不存在指名拒绝；
- R6 查询角色门禁：查询入口统一 viewer+（viewer/reviewer/admin），roles=[] 的
  已配置身份在 CLI 与服务层均拒（formal 短路之前），双条件判定补齐。

探针来源：P0 独立评审补测（.review-work/ 评审证据目录）。R4 探针的屏障脚手架
假设"每次 approve 恰一条 INSERT"，与推荐修复（唯一冲突重试必产生第三次 INSERT）
机制不兼容（重试条在屏障处无配对、10s 超时 BrokenBarrierError；备选 BEGIN
IMMEDIATE 也会因写锁先于屏障被持有而死锁）——本文件的屏障仅对前两条 INSERT
配对，行为断言（两次批准均成功 + verify 无断链）与探针一致，并加"重试确实
发生"的证据断言。
"""
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import event, text

from brflow.audit.service import AuditVerifier, append_event
from brflow.auth.service import load_identities
from brflow.cli import main
from brflow.errors import BrflowError, PermissionDeniedError
from brflow.models.enums import FindingResolution, ObjectType, TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.query.service import query_flow, query_step
from brflow.review.service import approve, resolve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples/demo/parse_result_manual.json"
BLINDING = ROOT / "examples/demo_conflicts/parse_result_blinding.json"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    # 用 settings.db_url（CLI main() 经 load_settings 打开同一库文件，R6 CLI 用例依赖）
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    seed["users"] += [
        {"user_id": "roleless", "roles": [], "allowed_labels": ["general"]},
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]},
    ]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _build_demo_task(store: Store, engine, registry, task_id: str):
    doc_id = register_document(store, store.settings, DEMO)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _build_blinding_conflict_task(store: Store, engine, registry, tmp_path: Path, task_id: str):
    """带冲突标记的受限资产 finding（同评审探针构造）：s5_unblind.svg → blinded_sim
    的阻断 OCR_VISION_CONFLICT，由真实 pipeline 生成。"""
    payload = json.loads(BLINDING.read_text(encoding="utf-8"))
    next(i for i in payload["images"]
         if i["asset_ref"] == "s5_unblind.svg")["conflict_with_context"] = True
    shutil.copytree(BLINDING.parent / "assets", tmp_path / "assets")
    variant = tmp_path / "restricted_conflict.json"
    variant.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    doc_id = register_document(store, store.settings, variant)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _approve_all(store, engine, registry, task) -> None:
    for oid, ver in task.scope["object_versions"].items():
        approve(store, engine, registry.actor("bob"), oid, ver)


# ---- R4：审计链并发追加保护 ----

def test_concurrent_approvals_keep_single_audit_chain(env):
    """双线程屏障并发 approve：两次批准均成功、恰一次 prev_hash 唯一冲突重试、
    链完整（探针行为断言 + 重试证据）。"""
    store, engine, _, registry = env
    task = _build_demo_task(store, engine, registry, "task_wp2_r4")
    targets = [store.get_object(oid, v)
               for oid, v in list(task.scope["object_versions"].items())[:2]]
    barrier = threading.Barrier(2)
    attempts = {"n": 0}

    def synchronize_first_two(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO audit_events"):
            attempts["n"] += 1
            if attempts["n"] <= 2:  # 仅前两条（双方首试）配对；重试条不等待
                barrier.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", synchronize_first_two)
    try:
        def approve_target(obj):
            return approve(store, engine, registry.actor("bob"), obj.object_id, obj.version)

        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(approve_target, targets))
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_first_two)
    # 两次批准均成功且是两条不同批准记录
    assert len(records) == 2
    assert len({r.review_id for r in records}) == 2
    # 重试确实发生：双方首试读到同一链头，第二条必撞 prev_hash 唯一约束，
    # 同事务重读链头重试成功 → INSERT 尝试数 = 事件数 + 1 = 3
    assert attempts["n"] == 3, f"audit INSERT attempts={attempts['n']}（期望 3：2 成功 + 1 冲突重试）"
    problems = AuditVerifier.verify(engine)
    assert not problems, f"并发批准后审计链断链：{problems}"


def test_audit_chain_survives_50_sequential_appends(env):
    """单进程连发 50 条事件：链完整、逐条 prev_hash 链接且 hash 重算一致。"""
    store, engine, _, _ = env
    with engine.begin() as conn:
        for i in range(50):
            append_event(conn, actor="alice", action="wp2_probe", entity_type="test",
                         entity_id=f"e{i}", details={"i": i})
    problems = AuditVerifier.verify(engine)
    assert problems == []


# ---- R5：resolve 消解前校验主体资源可见性 ----

def _blinded_asset_finding(store, task):
    return next(f for f in store.findings_for_task(task.task_id)
                if f.subject_type == "asset"
                and store.get_asset(f.subject_id).access_labels == ["blinded_sim"])


def test_resolve_blinded_finding_requires_visibility(env, tmp_path):
    """limited reviewer（无 blinded_sim 标签）消解受限资产 finding → 默认拒绝，
    决议/操作者/时间零更新（探针等价断言）。"""
    store, engine, _, registry = env
    task = _build_blinding_conflict_task(store, engine, registry, tmp_path, "task_wp2_r5a")
    finding = _blinded_asset_finding(store, task)
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("limited"), finding.finding_id,
                FindingResolution.KEEP_BOTH)
    after = store.get_finding(finding.finding_id)
    assert after.resolution == FindingResolution.OPEN  # 状态零更新
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT resolved_by, resolved_at FROM findings WHERE id=:i"),
            {"i": finding.finding_id}).first()
    assert row is not None and row[0] is None and row[1] is None


def test_resolve_allowed_for_visible_reviewer(env, tmp_path):
    """对照组：alice（含 blinded_sim 标签）可正常消解同一 finding。"""
    store, engine, _, registry = env
    task = _build_blinding_conflict_task(store, engine, registry, tmp_path, "task_wp2_r5b")
    finding = _blinded_asset_finding(store, task)
    resolve(store, engine, registry.actor("alice"), finding.finding_id,
            FindingResolution.KEEP_BOTH, note="对照：可见者消解")
    after = store.get_finding(finding.finding_id)
    assert after.resolution == FindingResolution.KEEP_BOTH


def test_resolve_missing_finding_named_rejection(env):
    """finding 不存在 → BrflowError 指名拒绝，不静默零行更新、不记事件。"""
    store, engine, _, registry = env
    with pytest.raises(BrflowError, match="发现不存在"):
        resolve(store, engine, registry.actor("bob"), "fnd_missing_wp2",
                FindingResolution.KEEP_BOTH)


# ---- R6：查询入口统一角色门禁 ----

def test_query_cli_rejects_identity_without_any_role(env, capsys):
    """roles=[] 的已配置身份走 CLI query → rc=1（探针等价断言）。"""
    store, engine, settings, registry = env
    task = _build_demo_task(store, engine, registry, "task_wp2_r6a")
    _approve_all(store, engine, registry, task)
    flow = next(o for o in (store.get_object(oid, v) for oid, v in
                            task.scope["object_versions"].items())
                if o.otype == ObjectType.PROCESS)
    rc = main(["query", "flow", flow.object_id, "--version", "1", "--format", "json",
               "--as-user", "roleless"])
    out = capsys.readouterr()
    assert rc == 1, f"roleless query returned rc={rc}; body={out.out}"
    assert "角色不足" in out.err


def test_query_service_rejects_roleless_identity_before_formal_shortcut(env):
    """服务层收口：roleless 直接调 query_flow/query_step → PermissionDeniedError；
    formal 短路不先于角色检查（双条件判定不因模式绕过）。"""
    store, engine, _, registry = env
    actor = registry.actor("roleless")
    with pytest.raises(PermissionDeniedError):
        query_flow(store, actor, "obj_any", mode="preview")
    with pytest.raises(PermissionDeniedError):
        query_flow(store, actor, "obj_any", mode="formal")
    with pytest.raises(PermissionDeniedError):
        query_step(store, actor, "obj_any", mode="preview")


def test_query_roles_still_work_after_gate(env):
    """既有角色不受影响：alice（admin）批准后查询全流程 complete=True。"""
    store, engine, _, registry = env
    task = _build_demo_task(store, engine, registry, "task_wp2_r6c")
    _approve_all(store, engine, registry, task)
    flow = next(o for o in (store.get_object(oid, v) for oid, v in
                            task.scope["object_versions"].items())
                if o.otype == ObjectType.PROCESS)
    result = query_flow(store, registry.actor("alice"), flow.object_id, version=1)
    assert result["complete"] is True and len(result["order"]) == 3
