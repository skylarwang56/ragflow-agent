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
from sqlalchemy.exc import IntegrityError

from brflow.audit.service import AuditVerifier, append_event
from brflow.auth.service import load_identities
from brflow.cli import main
from brflow.errors import BrflowError, PermissionDeniedError
from brflow.models.enums import (FindingKind, FindingResolution, FindingSeverity,
                                 ObjectType, TaskStatus)
from brflow.models.review import Finding
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.query.service import query_flow, query_step
from brflow.review.service import approve, resolve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from brflow.storage.tables import audit_events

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


def test_append_retry_exhaustion_rolls_back_caller_transaction(env):
    """重试耗尽（评审后加固）：prev_hash 持续冲突 → 抛最后一次 IntegrityError，
    调用方事务整体回滚——业务行与审计事件均不落库，不产生"业务成功而审计缺失"
    的提交。冲突构造：先正常落一条种子事件，再插入幻影行（seq=0，不影响链头
    读取）占用种子事件 hash 的 prev 槽位——此后每次尝试读到的 prev 都指向已
    被占用的槽位 → 3 次尝试全冲突。"""
    store, engine, _, _ = env
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="wp2_seed",
                     entity_type="test", entity_id="e_seed")
        head_hash = conn.execute(text(
            "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")).scalar()
        conn.execute(audit_events.insert().values(
            seq=0, event_id="evt_phantom_slot", ts="2026-01-01T00:00:00Z",
            actor="phantom", action="occupy_slot", entity_type="test", entity_id="slot",
            details={}, prev_hash=head_hash, hash="h_phantom_slot"))
    with pytest.raises(IntegrityError) as exc_info:
        with engine.begin() as conn:
            # 同事务的业务写入（回滚后必须随之消失）
            conn.exec_driver_sql(
                "CREATE TABLE wp2_business_side (id INTEGER PRIMARY KEY, tag TEXT)")
            conn.exec_driver_sql(
                "INSERT INTO wp2_business_side (tag) VALUES ('biz_row')")
            append_event(conn, actor="alice", action="wp2_exhaust",
                         entity_type="test", entity_id="e_exhaust")
    assert "audit_events.prev_hash" in str(exc_info.value)
    with engine.connect() as conn:
        # 业务行随审计失败整体回滚（pysqlite legacy 下 DDL 走 autocommit，
        # 回滚粒度是事务内的 INSERT 行，表壳会留下——断言行数为 0）
        exists = conn.execute(text(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='wp2_business_side'")).scalar()
        n_biz = (conn.execute(text("SELECT COUNT(*) FROM wp2_business_side")).scalar()
                 if exists else 0)
        # 事件未落库（幻影槽位行除外）
        n_event = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE entity_id='e_exhaust'")).scalar()
    assert n_biz == 0, "调用方事务的业务写入未回滚"
    assert n_event == 0, "冲突事件不应有任何一次尝试落库"


def test_non_prev_hash_unique_conflict_raises_without_retry(env, monkeypatch):
    """非 prev_hash 唯一冲突（评审后加固）：伪造 event_id 撞唯一约束 → 原样上抛，
    不进入重试（首试即抛，不重读链头重插）。"""
    store, engine, _, _ = env
    import brflow.audit.service as audit_service

    ids_calls = {"n": 0}

    def constant_id():
        ids_calls["n"] += 1
        return "evt_fixed_wp2"

    monkeypatch.setattr(audit_service.ids, "new_event_id", constant_id)
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="wp2_fixed_id",
                     entity_type="test", entity_id="e_first")
    with pytest.raises(IntegrityError, match="audit_events.event_id"):
        with engine.begin() as conn:
            append_event(conn, actor="alice", action="wp2_fixed_id",
                         entity_type="test", entity_id="e_second")
    # 首试即上抛的证据：第二次调用只构造了 1 个 event_id（进入重试会构造 3 个）
    assert ids_calls["n"] == 2
    # 冲突调用整体回滚：第二条事件不存在
    with engine.connect() as conn:
        n = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE entity_id='e_second'")).scalar()
    assert n == 0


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


# ---- F1：draft 配对 finding 消解校验配对草稿可见性（外部复核 P1） ----

def _build_restricted_pair_task(store: Store, engine, registry, tmp_path: Path,
                                task_id: str):
    """双 blinded_sim 草稿（同正文、不同适用条件）→ 真实 pipeline 生成
    VERSION_CONFLICT 阻断 finding（subject_type=draft，复核 F1 场景）。"""
    payload = {
        "simulated": True,
        "document": {"filename": "restricted-fiction.json", "format": "json"},
        "sections": [], "images": [],
        "proposed_objects": [
            {"otype": "step", "key": "secretA", "title": "Restricted fictional step",
             "body": "Same fictional instruction", "access_labels": ["blinded_sim"],
             "applicability": {"version": "A"}},
            {"otype": "step", "key": "secretB", "title": "Restricted fictional step",
             "body": "Same fictional instruction", "access_labels": ["blinded_sim"],
             "applicability": {"version": "B"}},
        ],
    }
    path = tmp_path / "restricted_pair.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    doc_id = register_document(store, store.settings, path)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return next(f for f in store.findings_for_task(task_id)
                if f.kind == FindingKind.VERSION_CONFLICT)


def test_hidden_draft_pair_cannot_be_resolved_by_general_only_reviewer(env, tmp_path):
    """F1 探针适配：受限配对草稿（blinded_sim）的阻断 finding，
    general-only reviewer 消解 → 默认拒绝，finding 保持 open、状态零更新。"""
    store, engine, _, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path,
                                          "task_wp2_f1a")
    assert finding.subject_type == "draft"
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("limited"), finding.finding_id,
                FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.OPEN
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT resolved_by, resolved_at FROM findings WHERE id=:i"),
            {"i": finding.finding_id}).first()
    assert row is not None and row[0] is None and row[1] is None


def test_visible_reviewer_resolves_draft_pair_finding(env, tmp_path):
    """F1 对照组：bob（general+blinded_sim）对同一 finding 可正常消解。"""
    store, engine, _, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path,
                                          "task_wp2_f1b")
    resolve(store, engine, registry.actor("bob"), finding.finding_id,
            FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.KEEP_BOTH


def test_unresolvable_draft_pair_subject_defaults_to_deny(env, tmp_path):
    """F1 默认拒绝：伪造越界 subject_id（draft[0]~draft[99]）→ 主体不可解析
    （索引越界），拒绝消解、状态零更新——不放行任何无法核实可见性的主体。"""
    store, engine, _, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path,
                                          "task_wp2_f1c")
    store.insert_finding(Finding(
        finding_id="fnd_forged_wp2", task_id=finding.task_id,
        kind=FindingKind.VERSION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="draft", subject_id="draft[0]~draft[99]"))
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("bob"), "fnd_forged_wp2",
                FindingResolution.KEEP_BOTH)
    assert store.get_finding("fnd_forged_wp2").resolution == FindingResolution.OPEN


def test_malformed_stage_results_defaults_to_deny(env, tmp_path):
    """F1 加固（P1 PR-2 后语义收窄为历史行）：subject_labels 为 NULL 的
    历史行（迁移 0003 前落库）+ stage_results["text:drafts"] 畸形 → 统一转
    PermissionDeniedError 默认拒绝，不逃逸 AttributeError；finding 状态零更新。
    （持久化映射完好的新 finding 不再依赖 stage_results——见
    test_report_findings_acl::test_draft_pair_resolvable_after_stage_results_loss。）"""
    store, engine, _, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path,
                                          "task_wp2_f1d")
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE build_tasks SET stage_results=:s WHERE id=:t"),
            {"s": json.dumps({"text:drafts": "corrupted"}),
             "t": finding.task_id})
        conn.execute(text(
            "UPDATE findings SET subject_labels=NULL WHERE id=:i"),
            {"i": finding.finding_id})
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("bob"), finding.finding_id,
                FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.OPEN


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
