"""审核 Service：approve / reject / resolve / 任务批准重算。

语义（计划 Task 12；AGENTS.md §3、§5；spec §9.1/§11）：
- 批准绑定三元组 (object_id, version, content_hash)；重复批准幂等返回同一记录，
  幂等回放记 approve_idempotent 事件并同样重算任务状态；
- 修改已审核内容产生新版本：历史批准保留但不授权新内容（导出校验按 hash
  不匹配自然失效）；invalidate_for_new_version 仅供调用方在同事务联动取清单；
- 陈旧性检查：scope 对象存在更新版本且仍 pending_review → 任务不得自动批准
  （批准后修订的门禁不得被幂等 re-approve 绕回 approved）；更新版本已
  rejected/approved 时不阻塞；
- 阻断性 Finding 未消解 → 任务保持 pending_review；批准路径收尾时重算任务状态
  （maybe_approve_task：状态+记录双查，被驳回 ≠ 有效批准），条件不满足一律
  静默返回（不是错误）；
- resolve ≠ 批准：只更新 finding，绝不触发任务状态重算；
- reject 幂等：同三元组二次驳回回读既有记录返回（记 reject_idempotent 事件，
  details 保留本轮理由）并对账对象状态（重批后再驳回生效），
  幻影 review_id 与重复 reject 事件不会产生；
- 状态推进由程序负责：任务推进经 try_acquire_task 换发 token + transition 白名单。
"""
from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import StateTransitionError, VersionNotApprovedError
from ..models.enums import (Decision, FindingResolution, FindingSeverity,
                            ReviewState, Role, TaskStatus)
from ..models.review import ReviewRecord
from ..storage import ids
from ..util import utc_now_iso

# resolve 入口允许的目标决议；resolved_by_revision 仅在修订后由系统置位，
# open 表示未消解（无操作不落）。
_RESOLVABLE = (FindingResolution.KEEP_BOTH, FindingResolution.REJECT_DRAFT,
               FindingResolution.ESCALATE)


def _require_reviewer(actor) -> None:
    require_role(actor, Role.REVIEWER, Role.ADMIN)


def approve(store, engine, actor, obj_id: str, version: int, note: str = "") -> ReviewRecord:
    """批准一个对象版本：绑定 (object_id, version, content_hash) 三元组。

    角色=reviewer/admin → ensure_visible → 状态必须为 pending_review（对已 approved
    的重复批准走幂等返回路径）。成功后翻转对象状态、追加事件，并按需重算任务状态。
    """
    _require_reviewer(actor)
    obj = store.get_object(obj_id, version)
    if obj is None:
        raise VersionNotApprovedError(f"对象版本不存在：{obj_id} v{version}")
    ensure_visible(actor, obj.access_labels, f"对象 {obj_id}")
    if obj.review_state not in (ReviewState.PENDING_REVIEW, ReviewState.APPROVED):
        raise VersionNotApprovedError(
            f"对象 {obj_id} v{version} 当前状态 {obj.review_state.value}，不可批准（仅 pending_review 可批准）")
    # content_hash 不在 ObjectVersion 模型上，存于表列（T4 约定 get_object_hash 读取）
    content_hash = store.get_object_hash(obj_id, version)

    # 幂等：同三元组已有批准 → 原样返回（重复批准不产生第二条记录）
    existing = store.get_review(obj_id, version, content_hash, Decision.APPROVED)
    if existing:
        with engine.begin() as conn:
            append_event(conn, actor=actor.user_id, action="approve_idempotent",
                         entity_type="object", entity_id=obj_id, entity_version=version,
                         content_hash=content_hash,
                         details={"review_id": existing.review_id})
        # 幂等回放同样重算任务：驳回后重新批准走本路径，重开批准不得被堵死；
        # 对象状态若因驳回/重提而偏离（同 hash 内容未变），随既有批准记录回到 approved
        if obj.review_state != ReviewState.APPROVED:
            store.update_review_state(obj_id, version, ReviewState.APPROVED)
        maybe_approve_task(store, engine, obj.created_in_task, actor)
        return existing

    record = ReviewRecord(review_id=ids.new_review_id(), object_id=obj_id, version=version,
                          content_hash=content_hash, decision=Decision.APPROVED,
                          reviewer=actor.user_id, decided_at=utc_now_iso(), note=note)
    if not store.insert_review(record):
        # 并发幂等：唯一约束冲突 → 回读既有批准记录返回
        return store.get_review(obj_id, version, content_hash, Decision.APPROVED)
    store.update_review_state(obj_id, version, ReviewState.APPROVED)
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="approve", entity_type="object",
                     entity_id=obj_id, entity_version=version, content_hash=content_hash,
                     task_id=obj.created_in_task, details={"note": note})
    maybe_approve_task(store, engine, obj.created_in_task, actor)
    return store.get_review(obj_id, version, content_hash, Decision.APPROVED)


def maybe_approve_task(store, engine, task_id, actor) -> None:
    """批准路径收尾重算：scope 内每对象当前 hash 均有有效批准、且 blocking+open
    findings 为零 → 换发 token 后 transition(pending_review→approved)。
    任务不存在/不在 pending_review/任一条件不满足 → 静默返回（不是错误）。"""
    if not task_id:
        return
    task = store.get_task(task_id)
    if task is None or task.status != TaskStatus.PENDING_REVIEW:
        return
    scope = task.scope.get("object_versions", {})
    if not scope:
        return  # 空范围任务不因"无对象可审"而自动批准
    for oid, ver in scope.items():
        # 状态 + 记录双查（spec §9.1/§11）：被驳回对象即便同 hash 的批准记录仍在，
        # 也不得计入"全部有效批准"（修改已审核内容的授权以对象当前状态为准）
        obj = store.get_object(oid, ver)
        if obj is None or obj.review_state != ReviewState.APPROVED:
            return
        # 陈旧性检查（评审修复 3）：该对象存在更新版本且仍待审核 → 任务不得自动
        # 批准——scope 里的旧批准不授权修订后内容，"批准后修订，任务回待审核"
        # 的门禁不得被幂等 re-approve 绕回 approved。更新版本已 rejected（修订线
        # 死亡）或已 approved（修订获批）时不阻塞，本分支自然放行。
        if any(v.version > ver and v.review_state == ReviewState.PENDING_REVIEW
               for v in store.list_versions(oid)):
            return
        h = store.get_object_hash(oid, ver)
        if store.get_review(oid, ver, h, Decision.APPROVED) is None:
            return
    blockers = [f for f in store.findings_for_task(task_id)
                if f.severity == FindingSeverity.BLOCKING
                and f.resolution == FindingResolution.OPEN]
    if blockers:
        return  # 阻断项未消解：保持 pending_review
    # 同态换发 token 获得条件写凭据（try_acquire_task 默认目标态 processing 不适用本路径）
    got = store.try_acquire_task(task_id, {"pending_review"}, None, to_status="pending_review")
    if got is None:
        return
    _, token = got
    from ..pipeline.state_machine import transition

    try:
        transition(store, engine, task_id, token, "pending_review", "approved",
                   actor=actor.user_id, note="全部有效批准+阻断 Finding 已消解")
    except StateTransitionError:
        pass  # 并发下另一批准路径已换发 token 并完成推进：条件已被满足，按幂等静默返回


def reject(store, engine, actor, obj_id: str, version: int, reason: str) -> ReviewRecord:
    """驳回一个对象版本：落 rejected 批准记录并翻转状态；不触发任务重算。"""
    _require_reviewer(actor)
    obj = store.get_object(obj_id, version)
    if obj is None:
        raise VersionNotApprovedError(f"对象版本不存在：{obj_id} v{version}")
    ensure_visible(actor, obj.access_labels, f"对象 {obj_id}")
    content_hash = store.get_object_hash(obj_id, version)
    # 幂等（与 approve 同模式）：同三元组已有 rejected 记录 → 回读返回，
    # 不重复落库、不重复记 reject 事件（选择：重入记 reject_idempotent 事件留痕）
    existing = store.get_review(obj_id, version, content_hash, Decision.REJECTED)
    if existing:
        with engine.begin() as conn:
            append_event(conn, actor=actor.user_id, action="reject_idempotent",
                         entity_type="object", entity_id=obj_id, entity_version=version,
                         content_hash=content_hash, task_id=obj.created_in_task,
                         details={"review_id": existing.review_id, "note": reason})
        # 状态对账（镜像 approve 幂等分支）：重批后再驳回必须生效——对象当前状态
        # 若非 rejected（如同三元组 re-approve 后的 approved），随本次否决翻转，
        # 防止审核者最新驳回被幂等早退吞掉后任务仍可达 approved
        if obj.review_state != ReviewState.REJECTED:
            store.update_review_state(obj_id, version, ReviewState.REJECTED)
        return existing
    record = ReviewRecord(review_id=ids.new_review_id(), object_id=obj_id, version=version,
                          content_hash=content_hash, decision=Decision.REJECTED,
                          reviewer=actor.user_id, decided_at=utc_now_iso(), note=reason)
    if not store.insert_review(record):
        # 并发幂等：唯一约束冲突 → 回读既有记录返回（不记事件，与 approve 并发路径一致）
        return store.get_review(obj_id, version, content_hash, Decision.REJECTED)
    store.update_review_state(obj_id, version, ReviewState.REJECTED)
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="reject", entity_type="object",
                     entity_id=obj_id, entity_version=version, content_hash=content_hash,
                     task_id=obj.created_in_task, details={"reason": reason})
    return record


def resolve(store, engine, actor, finding_id: str, resolution: FindingResolution,
            note: str = "") -> None:
    """消解一条 finding（escalate/keep_both/reject_draft）。

    明确：resolve 不是批准——只更新 finding 的决议/时间/操作者并追加事件，
    不触发任务状态重算（任务推进只发生在批准路径的 maybe_approve_task）。
    """
    _require_reviewer(actor)
    if resolution not in _RESOLVABLE:
        raise StateTransitionError(
            f"resolve 不接受 {resolution.value}：resolved_by_revision 仅在修订后由系统置位，"
            "open 表示未消解")
    store.resolve_finding(finding_id, resolution, actor.user_id, utc_now_iso())
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="finding_resolved",
                     entity_type="finding", entity_id=finding_id,
                     details={"resolution": resolution.value, "note": note})
    # 明确不调用 maybe_approve_task（resolve ≠ 批准）


def invalidate_for_new_version(store, engine, obj_id: str,
                               new_version: int) -> list[ReviewRecord]:
    """新版本使旧批准待联动：返回该对象早于 new_version 的全部批准记录。

    历史保留、不删除（AGENTS.md §3：修改已审核内容生成待审核修订）；导出校验按
    content_hash 不匹配自然失效。engine 供调用方同事务联动的签名占位（本函数只读）。
    """
    return [r for r in store.approvals_for([obj_id]) if r.version < new_version]
