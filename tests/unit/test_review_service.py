"""审核 Service 测试（计划 Task 12）：三元组批准/幂等、阻断 Finding 联动、
批准不授权新版本、角色拒绝、resolve ≠ 批准。

环境复用 Task 11 的 env/_import 模式：真实跑通 demo / demo_conflicts 任务到
pending_review，再在其上驱动审核动作。
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.errors import PermissionDeniedError, VersionNotApprovedError
from brflow.hashing import canonical_hash, object_content_payload
from brflow.models.enums import (FindingResolution, FindingSeverity, ReviewState,
                                 TaskStatus)
from brflow.models.objects import ObjectVersion
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task
from brflow.review.service import (approve, invalidate_for_new_version,
                                   maybe_approve_task, reject, resolve)
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'review.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((Path(__file__).resolve().parents[2] / "config" / "identities.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, registry


def _import(store, payload_path: Path, assets_dir: Path) -> str:
    import hashlib

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    from brflow.models.assets import Asset
    from brflow.models.documents import ImportedDocument
    from brflow.models.enums import AssetOrigin
    from brflow.storage import ids

    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    return doc_id


def _run_to_pending(store, engine, registry, task_id: str, example: str, payload_name: str):
    doc_id = _import(store, EXAMPLES / example / payload_name, EXAMPLES / example / "assets")
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


@pytest.fixture()
def env_with_pending_task(env):
    """demo 正常路径任务：6 个对象全部 pending_review，无 finding。"""
    store, engine, registry = env
    task = _run_to_pending(store, engine, registry, "task_1", "demo", "parse_result_manual.json")
    return store, engine, registry, task


@pytest.fixture()
def env_with_conflict_task(env):
    """demo_conflicts 冲突任务：5 个对象（S8 为 needs_context）+ 3 条 blocking finding。"""
    store, engine, registry = env
    task = _run_to_pending(store, engine, registry, "task_2", "demo_conflicts",
                           "parse_result_blinding.json")
    return store, engine, registry, task


# ---- 断言助手 ----

def _approvable(store, task):
    """任务 scope 内当前可批准（pending_review）的 (oid, ver) 列表。"""
    out = []
    for oid, ver in task.scope["object_versions"].items():
        if store.get_object(oid, ver).review_state == ReviewState.PENDING_REVIEW:
            out.append((oid, ver))
    return out


def _blocking_findings(store, task_id):
    return [f for f in store.findings_for_task(task_id)
            if f.severity == FindingSeverity.BLOCKING]


def _needs_context_id(store, task):
    for oid, ver in task.scope["object_versions"].items():
        if store.get_object(oid, ver).review_state == ReviewState.NEEDS_CONTEXT:
            return oid
    return None


# ---- 用例 1：批准绑定三元组 + 重复批准幂等 ----

def test_approve_binds_triple_and_idempotent(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    oid, ver = sorted(task.scope["object_versions"].items())[0]

    r1 = approve(store, engine, bob, oid, ver, note="演示批准（虚构）")
    r2 = approve(store, engine, bob, oid, ver, note="重复批准（虚构）")

    assert r1.review_id == r2.review_id  # 幂等：同一批准记录
    assert (r1.object_id, r1.version, r1.content_hash) == (
        oid, ver, store.get_object_hash(oid, ver))  # 三元组与库中一致
    assert r1.decision.value == "approved" and r1.reviewer == "bob"
    assert store.get_object(oid, ver).review_state == ReviewState.APPROVED
    # 首次 approve 一条事件 + 幂等回放一条事件（不重复写批准记录）
    with engine.connect() as conn:
        first = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='approve' "
            "AND entity_id=:o AND entity_version=:v"), {"o": oid, "v": ver}).scalar()
        idem = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='approve_idempotent' "
            "AND entity_id=:o AND entity_version=:v"), {"o": oid, "v": ver}).scalar()
    assert first == 1 and idem == 1
    # 仅批准 1/6 个对象：任务不得被推进
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW


# ---- 用例 2：阻断 Finding 未消解禁止任务批准 ----

def test_blocker_finding_prevents_task_approval(env_with_conflict_task):
    store, engine, registry, task = env_with_conflict_task
    bob = registry.actor("bob")
    tid = task.task_id
    blockers = _blocking_findings(store, tid)
    assert len(blockers) == 3  # ocr_vision_conflict + missing_context + version_conflict

    # 1) 阻断发现未消解：逐对象批准全部 pending_review 对象 → 任务仍 pending_review
    for oid, ver in _approvable(store, task):
        approve(store, engine, bob, oid, ver)
    assert store.get_task(tid).status == TaskStatus.PENDING_REVIEW

    # 2) needs_context 对象不可直接批准（缺上下文必须先转人工补充）
    s8 = _needs_context_id(store, task)
    assert s8 is not None
    with pytest.raises(VersionNotApprovedError):
        approve(store, engine, bob, s8, 1)

    # 3) 逐条消解阻断发现（keep_both）；info 级重复候选保持 open 也不阻断。
    #    resolve 不触发任务重算：S8 尚无批准，任务仍 pending_review。
    for f in blockers:
        resolve(store, engine, bob, f.finding_id, FindingResolution.KEEP_BOTH)
    assert store.get_task(tid).status == TaskStatus.PENDING_REVIEW

    # 4) 模拟补上下文后重新提交审核（P0 无独立入口，等价 draft edit 调用方联动）
    store.update_review_state(s8, 1, ReviewState.PENDING_REVIEW)

    # 5) 消解后最后一次 approve → 任务 pending_review → approved
    approve(store, engine, bob, s8, 1)
    assert store.get_task(tid).status == TaskStatus.APPROVED


# ---- 用例 3：批准历史保留但不授权新版本 ----

def test_approve_after_edit_does_not_authorize_new_version(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    oid, ver = sorted(task.scope["object_versions"].items())[0]
    v1_hash = store.get_object_hash(oid, ver)
    r1 = approve(store, engine, bob, oid, ver)

    # 模拟 draft edit：同对象手工落新版本 v2（pending_review）
    v1 = store.get_object(oid, ver)
    v2 = ObjectVersion(object_id=oid, version=2, otype=v1.otype,
                       title="修订标题（虚构）", body="修订正文（虚构）",
                       image_refs=[], applicability=v1.applicability, source_refs=[],
                       access_labels=v1.access_labels,
                       review_state=ReviewState.PENDING_REVIEW,
                       revision_of={"object_id": oid, "version": 1},
                       created_in_task=task.task_id)
    store.insert_object(v2, canonical_hash(object_content_payload(v2, {})))
    v2_hash = store.get_object_hash(oid, 2)
    assert v2_hash != v1_hash  # 内容变了 hash 必变

    # v1 批准历史保留，且绑定的是 v1 的 hash
    assert store.get_object(oid, 1).review_state == ReviewState.APPROVED
    again = store.get_review(oid, 1, v1_hash, "approved")
    assert again is not None and again.review_id == r1.review_id

    # v2 状态独立：无任何批准授权（导出校验将按 hash 不匹配拒绝，T15 钉）
    assert store.get_object(oid, 2).review_state == ReviewState.PENDING_REVIEW
    assert store.get_review(oid, 2, v2_hash, "approved") is None
    # 计划 Produces：新版本使旧批准进入待联动清单（历史保留，不删除）
    old = invalidate_for_new_version(store, engine, oid, 2)
    assert [r.review_id for r in old] == [r1.review_id]


# ---- 用例 4：viewer 角色不可批准 ----

def test_viewer_cannot_approve(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    carol = registry.actor("carol")
    oid, ver = sorted(task.scope["object_versions"].items())[0]
    with pytest.raises(PermissionDeniedError):
        approve(store, engine, carol, oid, ver)
    # 角色拒绝发生在任何写入之前：状态与批准记录均未变化
    assert store.get_object(oid, ver).review_state == ReviewState.PENDING_REVIEW
    assert store.approvals_for([oid]) == []


# ---- 用例 5：resolve ≠ 批准（不触发任务状态重算） ----

def test_resolve_is_not_approval(env_with_conflict_task):
    store, engine, registry, task = env_with_conflict_task
    bob = registry.actor("bob")
    tid = task.task_id

    # 制造"除阻断发现外全部就绪"的状态：全部对象批准（含补上下文后的 S8）
    for oid, ver in _approvable(store, task):
        approve(store, engine, bob, oid, ver)
    s8 = _needs_context_id(store, task)
    store.update_review_state(s8, 1, ReviewState.PENDING_REVIEW)
    approve(store, engine, bob, s8, 1)
    assert store.get_task(tid).status == TaskStatus.PENDING_REVIEW  # 阻断发现未消解

    # escalate 逐条消解：即便批准条件已齐备，resolve 也不推进任务
    for f in _blocking_findings(store, tid):
        resolve(store, engine, bob, f.finding_id, FindingResolution.ESCALATE, note="升级处理（虚构）")
        assert store.get_task(tid).status == TaskStatus.PENDING_REVIEW
    resolved = {f.finding_id: f for f in store.findings_for_task(tid)}
    with engine.connect() as conn:
        for f in _blocking_findings(store, tid):
            assert resolved[f.finding_id].resolution == FindingResolution.ESCALATE
            by, at = conn.execute(text(
                "SELECT resolved_by, resolved_at FROM findings WHERE id=:i"),
                {"i": f.finding_id}).first()
            assert by == "bob" and at is not None  # 决议落列（模型不含 resolved_by）

    # 对照：显式重算（即批准路径的收尾动作）才推进任务
    maybe_approve_task(store, engine, tid, bob)
    assert store.get_task(tid).status == TaskStatus.APPROVED


# ---- 补充：reject 落记录、翻转状态、不触发任务重算 ----

def test_reject_records_decision_and_flips_state(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    oid, ver = sorted(task.scope["object_versions"].items())[0]

    rec = reject(store, engine, bob, oid, ver, reason="正文与配图冲突，退回修订")
    assert rec.decision.value == "rejected" and rec.reviewer == "bob"
    assert rec.note == "正文与配图冲突，退回修订"
    stored = store.get_review(oid, ver, store.get_object_hash(oid, ver), "rejected")
    assert stored is not None and stored.review_id == rec.review_id
    assert store.get_object(oid, ver).review_state == ReviewState.REJECTED
    # reject 不触发任务重算（其余对象未批准，任务保持 pending_review）
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW
    with engine.connect() as conn:
        n = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='reject' AND entity_id=:o"),
            {"o": oid}).scalar()
    assert n == 1


# ---- 评审修复 1：被驳回对象不得计入"全部有效批准"（spec §9.1/§11） ----

def test_rejected_object_is_not_valid_approval_for_task(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    items = sorted(task.scope["object_versions"].items())
    (x, ver), rest = items[0], items[1:]

    approve(store, engine, bob, x, ver)
    reject(store, engine, bob, x, ver, reason="复核后驳回（虚构）")
    # 同 hash 的 approved 记录仍在，但对象当前状态是 rejected
    assert store.get_review(x, ver, store.get_object_hash(x, ver), "approved") is not None
    assert store.get_object(x, ver).review_state == ReviewState.REJECTED

    # 批准其余全部对象：任务不得推进（被驳回 ≠ 有效批准）
    for oid, v in rest:
        approve(store, engine, bob, oid, v)
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW

    # 重开批准路径未被堵死：模拟重新提交审核后 re-approve 同版本 → 任务正常推进
    store.update_review_state(x, ver, ReviewState.PENDING_REVIEW)
    r_again = approve(store, engine, bob, x, ver)
    assert store.get_object(x, ver).review_state == ReviewState.APPROVED
    assert store.get_task(task.task_id).status == TaskStatus.APPROVED
    # 三元组绑定不变：re-approve 命中同一条批准记录（幂等）
    assert r_again.content_hash == store.get_object_hash(x, ver)


# ---- 评审修复 2：reject 幂等，二次驳回不产生幻影记录 ----

def test_reject_is_idempotent_no_phantom_record(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    oid, ver = sorted(task.scope["object_versions"].items())[0]

    r1 = reject(store, engine, bob, oid, ver, reason="首次驳回（虚构）")
    r2 = reject(store, engine, bob, oid, ver, reason="二次驳回（虚构）")
    assert r1.review_id == r2.review_id  # 返回同一条落库记录，无幻影 review_id
    stored = store.get_review(oid, ver, store.get_object_hash(oid, ver), "rejected")
    assert stored is not None and stored.review_id == r1.review_id
    assert store.get_object(oid, ver).review_state == ReviewState.REJECTED

    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT COUNT(*) FROM review_records WHERE object_id=:o AND decision='rejected'"),
            {"o": oid}).scalar()
        ev_reject = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='reject' AND entity_id=:o"),
            {"o": oid}).scalar()
        ev_idem = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='reject_idempotent' AND entity_id=:o"),
            {"o": oid}).scalar()
    assert rows == 1                                   # review_records 仍只有一行
    assert ev_reject == 1 and ev_idem == 1             # 首次记 reject，重入记 reject_idempotent


# ---- 复审修复：重批后再驳回必须生效（状态对账 + 保留本轮理由） ----

def test_reject_after_reapprove_reconciles_state(env_with_pending_task):
    store, engine, registry, task = env_with_pending_task
    bob = registry.actor("bob")
    items = sorted(task.scope["object_versions"].items())
    (x, ver), rest = items[0], items[1:]

    approve(store, engine, bob, x, ver)
    r1 = reject(store, engine, bob, x, ver, reason="第一轮驳回（虚构）")
    # 重提 + re-approve（同修复 1 场景的模拟方式：P0 无独立重提入口）
    store.update_review_state(x, ver, ReviewState.PENDING_REVIEW)
    approve(store, engine, bob, x, ver)
    assert store.get_object(x, ver).review_state == ReviewState.APPROVED

    # 重批后再驳回：不得被幂等早退吞掉
    r2 = reject(store, engine, bob, x, ver, reason="重批后复核驳回（本轮理由）")
    assert r2.review_id == r1.review_id  # 同三元组仍是同一条落库记录
    assert store.get_object(x, ver).review_state == ReviewState.REJECTED  # 状态对账翻转
    with engine.connect() as conn:
        detail = conn.execute(text(
            "SELECT details FROM audit_events WHERE action='reject_idempotent' "
            "AND entity_id=:o ORDER BY seq DESC LIMIT 1"), {"o": x}).scalar()
    assert json.loads(detail)["note"] == "重批后复核驳回（本轮理由）"  # 事件保留本轮 note

    # 对象已被否决：即便其余对象全部批准、demo 任务无阻断发现，任务也不得 approved
    for oid, v in rest:
        approve(store, engine, bob, oid, v)
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW
    maybe_approve_task(store, engine, task.task_id, bob)  # 显式重算同样不得推进
    assert store.get_task(task.task_id).status == TaskStatus.PENDING_REVIEW


# ---- 评审修复 3：修订陈旧性阻断自动批准（批准路径不得绕回 approved） ----

def test_revision_blocks_stale_auto_approve_until_v2_approved(env):
    """flow revise 后任务回待审核；对无关对象幂等 re-approve 不得把任务推回
    approved（修订版从未获批，旧批准不授权新内容）；修订版 v2 获批后任务才可
    approved（重开路径不堵死）。"""
    from brflow.review.revision import revise_flow

    store, engine, registry = env
    bob = registry.actor("bob")
    task = _run_to_pending(store, engine, registry, "task_stale", "demo",
                           "parse_result_manual.json")
    scope = dict(task.scope["object_versions"])
    for oid, ver in scope.items():
        approve(store, engine, bob, oid, ver)
    assert store.get_task("task_stale").status == TaskStatus.APPROVED

    latest = store.latest_versions(list(scope))
    flow_id = next(oid for oid, v in latest.items()
                   if v.otype.value == "process" and "查询" in v.title)
    step_id = next(oid for oid, v in latest.items() if v.otype.value == "step")

    revise_flow(store, engine, bob, flow_id, 1,
                [{"step_object_id": step_id, "step_version": 1, "position": 1,
                  "conditions": {}}], reason="流程修订演示（虚构）")
    assert store.get_task("task_stale").status == TaskStatus.PENDING_REVIEW

    # 无关对象（步骤 v1）幂等 re-approve：不得把任务绕回 approved
    approve(store, engine, bob, step_id, 1)  # 幂等路径仍会重算任务状态
    assert store.get_task("task_stale").status == TaskStatus.PENDING_REVIEW

    # 批准修订版 v2 后，任务可达 approved（重开路径不堵死）
    approve(store, engine, bob, flow_id, 2)
    assert store.get_task("task_stale").status == TaskStatus.APPROVED


# ---- T17 复审遗留（T18 补测）：陈旧性检查"更新版本已 rejected → 不阻"分支 ----

def test_revision_rejected_v2_unblocks_task_approval(env):
    """修订版 v2 被驳回（修订线死亡）后，陈旧性检查不再阻塞：scope 内 v1 批准仍
    有效，任务可达 approved——不被已死亡的修订线永久堵死。"""
    from brflow.review.revision import edit_draft

    store, engine, registry = env
    bob = registry.actor("bob")
    task = _run_to_pending(store, engine, registry, "task_rej", "demo",
                           "parse_result_manual.json")
    scope = dict(task.scope["object_versions"])
    for oid, ver in scope.items():
        approve(store, engine, bob, oid, ver)
    assert store.get_task("task_rej").status == TaskStatus.APPROVED

    oid_v1 = sorted(scope)[0]
    v2 = edit_draft(store, engine, bob, oid_v1, 1, body="修订正文（虚构演示）",
                    reason="案例：修订后被驳回")
    assert store.get_task("task_rej").status == TaskStatus.PENDING_REVIEW  # 新版本待审核 → 阻塞

    reject(store, engine, bob, oid_v1, v2.version, reason="修订驳回（虚构）")
    # 新版本已 rejected → 不阻：显式重算后任务可达 approved（v1 批准仍有效）
    maybe_approve_task(store, engine, "task_rej", bob)
    assert store.get_task("task_rej").status == TaskStatus.APPROVED
    assert store.get_object(oid_v1, 1).review_state == ReviewState.APPROVED  # v1 不受影响
