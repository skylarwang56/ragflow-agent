"""WP3 修复永久测试（R7：修订获批自动替代任务审核范围）：

受控联动规则（评审 R7 修复方向）：approve(v2) 时若 pending_review 任务的 scope
含同对象更旧版本 → 条目替换为 v2 + scope_replaced 审计事件，随后按新 scope
重算任务状态。控制点 = 人工对该版本的批准（AGENTS.md §3：人工确认绑定新版本），
无需独立"调整范围"入口；历史版本与 flow_steps 关系锁定不回改。

- 探针适配：reject v1 → edit_draft v2 → approve v2 → 任务 approved、scope 指向
  v2、scope_replaced 事件恰一条（old/new 可追溯）、export_package 对象文件
  version=2；
- needs_context 闭环变体：待补上下文初稿（v1=needs_context 不可直接批准）经
  修订 v2 获批 + 阻断 finding 消解 + 幂等回放重算 → 任务 approved（评审点名的
  同类范围阻塞风险）；
- 幂等：重复 approve v2 → scope 不变、scope_replaced 事件仍恰 1 条；
- 流程对象替换：scope["relations"] 条目同步更新（元数据一致）。

既有 T17 用例（test_review_service.py）语义核对：重批同版本（old>=version）不
触发联动；修订陈旧性阻断、rejected 修订线放行、驳回不计有效批准的最终断言
均不受影响（approve v2 联动后 maybe_approve_task 按新 scope 判定，任务同样
可达 approved——且 scope 不再指向已废弃的 v1）。
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.errors import ExportInconsistentError
from brflow.export.package import export_package
from brflow.models.enums import (Decision, FindingResolution, FindingSeverity,
                                 ObjectType, ReviewState, TaskStatus)
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.review.revision import edit_draft, revise_flow
from brflow.review.service import approve, reject, resolve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples/demo/parse_result_manual.json"
CONFLICTS = ROOT / "examples/demo_conflicts/parse_result_blinding.json"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    # 用 settings.db_url：与 conftest/CLI 的库文件一致（探针对齐）
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text(
        (ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"),
        encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _build_task(store: Store, engine, registry, paths=(DEMO,), task_id="task_wp3"):
    doc_ids = [register_document(store, store.settings, p) for p in paths]
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=doc_ids))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _scope_objects(store: Store, task):
    return [store.get_object(o, v) for o, v in task.scope["object_versions"].items()]


def _scope_replaced_events(engine, task_id: str) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT details FROM audit_events WHERE action='scope_replaced' "
            "AND entity_id=:t ORDER BY seq"), {"t": task_id}).mappings().all()
    # text() 裸 SQL 不走 JSON 类型回读：details 以字符串返回
    return [json.loads(r["details"]) if isinstance(r["details"], str) else r["details"]
            for r in rows]


# ---- R7 主路径：驳回初稿 → 修订获批 → 任务闭环 + 导出 ----

def test_rejected_draft_completes_after_revision_approval(env):
    """reject v1 → edit_draft v2 → approve v2：R7 联动使任务 approved、scope 指向
    v2；默认导出被 F2 闭包校验拒绝（流程 v1 仍引用已驳回且不在包内的步骤 v1）→
    revise_flow 重钉步骤 v2 → approve 流程 v2（联动替换）→ 导出成功且流程 v2
    引用全部在包内并有效批准（复核 F2 补测语义：有效包或明确拒绝）。"""
    store, engine, settings, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, task_id="task_wp3_probe")
    target = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.STEP)
    flow = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS)
    for o in _scope_objects(store, task):
        if o.object_id != target.object_id:
            approve(store, engine, bob, o.object_id, o.version)
    reject(store, engine, bob, target.object_id, 1, "Revise text")
    revised = edit_draft(store, engine, bob, target.object_id, 1,
                         body="Corrected fictional content", reason="address rejection")
    approve(store, engine, bob, revised.object_id, revised.version)

    after = store.get_task(task.task_id)
    assert after.status == TaskStatus.APPROVED, (
        f"v1={store.get_object(target.object_id, 1).review_state.value}; "
        f"v2={store.get_object(target.object_id, 2).review_state.value}; "
        f"task={after.status.value}; "
        f"scope={after.scope['object_versions'][target.object_id]}")
    # v1 驳回历史保留（不被抹写、不要求重批被驳回内容）；审核范围指向获批 v2
    assert store.get_object(target.object_id, 1).review_state == ReviewState.REJECTED
    assert after.scope["object_versions"][target.object_id] == 2
    # F2 闭包校验：默认导出被拒——流程 v1 锁定的步骤 v1 已驳回且不在包内
    # （消息附该引用版本当前状态 rejected，复审建议项）
    with pytest.raises(ExportInconsistentError,
                       match=r"不在导出对象集内.*rejected.*请修订流程引用并批准后重试"):
        export_package(store, engine, settings, bob, task.task_id)
    assert store.snapshots_for_task(task.task_id, "package") == []

    # 受控闭环：revise_flow 重钉全部步骤到当前范围版本（target→v2，其余→v1）
    entries = [{"step_object_id": oid, "step_version": ver, "position": i + 1,
                "conditions": {}}
               for i, (oid, ver) in enumerate(sorted(after.scope["object_versions"].items()))
               if oid != flow.object_id]
    reflowed = revise_flow(store, engine, bob, flow.object_id, 1, entries,
                           reason="重钉获批步骤（虚构）")
    approve(store, engine, bob, reflowed.object_id, reflowed.version)  # 联动替换流程条目
    final = store.get_task(task.task_id)
    assert final.status == TaskStatus.APPROVED
    assert final.scope["object_versions"][flow.object_id] == 2

    # scope_replaced 事件恰 2 条：步骤 1→2、流程 1→2，old/new 可追溯
    events = _scope_replaced_events(engine, task.task_id)
    assert {(e["object_id"], e["old_version"], e["new_version"]) for e in events} == {
        (target.object_id, 1, 2), (flow.object_id, 1, 2)}
    # 导出成功且闭包一致：流程 v2 引用的每对 (step, version) 都在包内且 approved
    exported = export_package(store, engine, settings, bob, task.task_id)
    manifest = json.loads((Path(exported["dir"]) / "manifest.json").read_bytes())
    included = {(o["object_id"], o["version"]) for o in manifest["objects"]}
    assert (target.object_id, 2) in included and (flow.object_id, 2) in included
    rel = json.loads((Path(exported["dir"]) / f"relations/{flow.object_id}.json").read_bytes())
    assert rel["flow_version"] == 2
    for s in rel["steps"]:
        assert (s["step_object_id"], s["step_version"]) in included, (
            f"包内流程引用越界：{s['step_object_id']} v{s['step_version']}")
        assert store.get_object(
            s["step_object_id"], s["step_version"]).review_state == ReviewState.APPROVED


# ---- needs_context 变体：待补上下文初稿经修订闭环（评审点名同类风险） ----

def test_needs_context_draft_closes_loop_via_revision(env):
    """v1=needs_context 不可直接批准 → edit_draft v2 → approve v2（联动替换）→
    消解阻断 finding → 幂等回放重算 → 任务 approved，scope 指向 v2。"""
    store, engine, settings, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, (CONFLICTS,), "task_wp3_nc")
    scope = dict(task.scope["object_versions"])
    needs_ctx = next(o for o in _scope_objects(store, task)
                     if o.review_state == ReviewState.NEEDS_CONTEXT)
    others = [(oid, v) for oid, v in scope.items() if oid != needs_ctx.object_id]
    for oid, v in others:
        approve(store, engine, bob, oid, v)

    # needs_context 直接批准被拒（既有门禁不动摇），修订是唯一闭环路径
    with pytest.raises(Exception, match="不可批准"):
        approve(store, engine, bob, needs_ctx.object_id, 1)
    revised = edit_draft(store, engine, bob, needs_ctx.object_id, 1,
                         body="补充上下文后的正文（虚构）", reason="补上下文")
    approve(store, engine, bob, revised.object_id, revised.version)
    assert store.get_task(task.task_id).scope["object_versions"][needs_ctx.object_id] == 2

    # 修复初稿不消解资产级阻断 finding：任务仍 pending_review，逐条消解后
    # 经批准路径幂等回放触发重算（resolve ≠ 批准，不推进状态）
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW
    for f in store.findings_for_task(task.task_id):
        if f.severity == FindingSeverity.BLOCKING and f.resolution == FindingResolution.OPEN:
            resolve(store, engine, bob, f.finding_id, FindingResolution.KEEP_BOTH)
    approve(store, engine, bob, revised.object_id, revised.version)  # 幂等回放重算
    after = store.get_task(task.task_id)
    assert after.status == TaskStatus.APPROVED
    assert after.scope["object_versions"][needs_ctx.object_id] == 2
    # v1 的 needs_context 历史保留
    assert store.get_object(needs_ctx.object_id, 1).review_state == ReviewState.NEEDS_CONTEXT


# ---- 幂等：重复批准不重复替换/记事件 ----

def test_scope_replacement_is_idempotent_on_repeated_approval(env):
    store, engine, _, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, task_id="task_wp3_idem")
    target = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.STEP)
    for o in _scope_objects(store, task):
        if o.object_id != target.object_id:
            approve(store, engine, bob, o.object_id, o.version)
    reject(store, engine, bob, target.object_id, 1, "Revise")
    revised = edit_draft(store, engine, bob, target.object_id, 1,
                         body="修订正文（虚构）", reason="address rejection")
    approve(store, engine, bob, revised.object_id, revised.version)
    assert len(_scope_replaced_events(engine, task.task_id)) == 1

    # 重复 approve v2（幂等回放）：scope 不变、scope_replaced 事件仍 1 条
    approve(store, engine, bob, revised.object_id, revised.version)
    after = store.get_task(task.task_id)
    assert after.scope["object_versions"][target.object_id] == 2
    assert len(_scope_replaced_events(engine, task.task_id)) == 1
    # 批准记录仍只有一条（同三元组幂等）
    h = store.get_object_hash(target.object_id, 2)
    assert store.get_review(target.object_id, 2, h, Decision.APPROVED) is not None
    with engine.connect() as conn:
        n = conn.execute(text(
            "SELECT COUNT(*) FROM review_records WHERE object_id=:o AND version=2 "
            "AND decision='approved'"), {"o": target.object_id}).scalar()
    assert n == 1


# ---- 流程对象替换：scope["relations"] 条目同步 ----

def test_flow_revision_replacement_syncs_relations_entry(env):
    store, engine, _, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, task_id="task_wp3_flow")
    flow = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS)
    for o in _scope_objects(store, task):
        if o.object_id != flow.object_id:
            approve(store, engine, bob, o.object_id, o.version)
    revised = edit_draft(store, engine, bob, flow.object_id, 1,
                         title="流程标题修订（虚构）", reason="review")
    approve(store, engine, bob, revised.object_id, revised.version)
    after = store.get_task(task.task_id)
    assert after.status == TaskStatus.APPROVED
    assert after.scope["object_versions"][flow.object_id] == 2
    # relations 元数据条目同步（导出侧关系自 R3 起从 DB 派生，此为一致性冗余）
    assert after.scope["relations"][flow.object_id] == 2


# ---- R7 回归锚点：scope 替换不触碰 flow_steps v1 行 ----

def test_scope_replacement_leaves_flow_steps_v1_rows_untouched(env):
    """流程对象经 R7 替换到 v2 前后，flow v1 的 flow_steps 行逐行不变——
    历史版本与关系锁定不被联动改写（评审语义的回归锚点）。"""
    store, engine, _, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, task_id="task_wp3_lock")
    flow = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS)
    for o in _scope_objects(store, task):
        if o.object_id != flow.object_id:
            approve(store, engine, bob, o.object_id, o.version)
    revised = edit_draft(store, engine, bob, flow.object_id, 1,
                         title="流程标题修订（虚构）", reason="review")
    with engine.connect() as conn:
        rows_before = conn.execute(text(
            "SELECT flow_object_id, flow_version, step_object_id, step_version, "
            "position, conditions FROM flow_steps WHERE flow_object_id=:f "
            "ORDER BY position, rowid"), {"f": flow.object_id}).mappings().all()
    approve(store, engine, bob, revised.object_id, revised.version)
    # 联动确实发生（锚点有意义的前提）：scope 已指向 v2
    after = store.get_task(task.task_id)
    assert after.scope["object_versions"][flow.object_id] == 2
    with engine.connect() as conn:
        rows_after = conn.execute(text(
            "SELECT flow_object_id, flow_version, step_object_id, step_version, "
            "position, conditions FROM flow_steps WHERE flow_object_id=:f "
            "ORDER BY position, rowid"), {"f": flow.object_id}).mappings().all()
    assert [tuple(r) for r in rows_before] == [tuple(r) for r in rows_after]
    # v1 行仍在（历史版本保留）；查询含 v2 行（edit_draft 复制），全表逐行不变
    v1_rows = [r for r in rows_before if r["flow_version"] == 1]
    assert v1_rows, "前提失效：flow v1 应有步骤关系行"
