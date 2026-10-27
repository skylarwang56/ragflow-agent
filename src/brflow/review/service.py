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
- resolve ≠ 批准：只更新 finding，绝不触发任务状态重算；消解前校验 finding
  主体资源可见性（asset/object/flow → 资源标签；draft 配对 → 配对双方草稿
  标签，经 stage_results 解析，默认拒绝不可解析主体——F1 修复，无放行分支），
  更新决议与审计事件同事务；
- reject 幂等：同三元组二次驳回回读既有记录返回（记 reject_idempotent 事件，
  details 保留本轮理由）并对账对象状态（重批后再驳回生效），
  幻影 review_id 与重复 reject 事件不会产生；
- 状态推进由程序负责：任务推进经 try_acquire_task 换发 token + transition 白名单；
- 修订替代审核范围（R7 修复）：批准的版本若新于任务 scope 条目，经控制点（人工
  批准）触发受控联动——scope 条目 CAS 替换 + scope_replaced 审计事件同事务，
  随后按新 scope 重算；幂等（scope 已是同/新版本不重复替换/记事件）；历史版本
  与 flow_steps 关系锁定不回改（导出闭包校验属 P1，见交付说明 §1.5）；
"""
import re

from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import (BrflowError, PermissionDeniedError, StateTransitionError,
                      VersionNotApprovedError)
from ..models.enums import (Decision, FindingResolution, FindingSeverity,
                            ReviewState, Role, TaskStatus)
from ..models.review import ReviewRecord
from ..storage import ids
from ..util import utc_now_iso

# resolve 入口允许的目标决议；resolved_by_revision 仅在修订后由系统置位，
# open 表示未消解（无操作不落）。
_RESOLVABLE = (FindingResolution.KEEP_BOTH, FindingResolution.REJECT_DRAFT,
               FindingResolution.ESCALATE)

# draft 配对主体 subject_id 形如 draft[i]~draft[j]（checks 阶段全量草稿列表下标）
_DRAFT_PAIR_RE = re.compile(r"^draft\[(\d+)\]~draft\[(\d+)\]$")


def _require_reviewer(actor) -> None:
    require_role(actor, Role.REVIEWER, Role.ADMIN)


def _replace_scope_on_revision_approval(store, engine, actor, obj_id: str,
                                        version: int, task_id: str | None) -> None:
    """R7 受控联动：获批修订版本替代任务审核范围中的同对象更旧版本。

    控制点 = 人工对该版本的批准（AGENTS.md §3：修改已审核内容生成待审核修订、
    人工确认绑定新版本）——无需独立"调整范围"入口。条件：任务 pending_review
    且 scope 含同对象更旧版本（v1 状态不限：rejected/needs_context/approved 均
    替换，后者消解 T17 遗留的"修订获批后仍按旧版出货"）。scope 条件写（CAS）
    与 scope_replaced 审计事件同一事务；CAS 未命中（并发已替换/状态漂移）→
    重读现状有界重试，scope 已是同/新版本则幂等跳过、不重复记事件。重算
    （maybe_approve_task）在本联动之后执行，天然按替换后的新 scope 判定；
    历史版本与 flow_steps 关系锁定不回改。CAS 3 次均未命中（并发窗口下任务
    已非 pending_review 或 scope 已变）→ 静默放弃联动，以库内现状为准，靠
    approve 幂等回放（同版本重批路径同样挂本联动）再收敛。
    """
    if not task_id:
        return
    for _ in range(3):  # CAS 未命中重读现状重试（有界）；正常路径一次命中
        task = store.get_task(task_id)
        if task is None or task.status != TaskStatus.PENDING_REVIEW:
            return  # 任务不在待审核：无范围联动（幂等：批准后重开必先回待审核）
        old_version = task.scope.get("object_versions", {}).get(obj_id)
        if old_version is None or old_version >= version:
            return  # scope 未含该对象或已是同/新版本：不重复替换、不重复记事件
        replaced = False
        with engine.begin() as conn:
            replaced = store.replace_scope_entry_in_conn(
                conn, task_id, obj_id, old_version, version)
            if replaced:
                append_event(conn, actor=actor.user_id, action="scope_replaced",
                             entity_type="task", entity_id=task_id, task_id=task_id,
                             details={"object_id": obj_id,
                                      "old_version": old_version,
                                      "new_version": version,
                                      "trigger": "revision_approved"})
        if replaced:
            return


def approve(store, engine, actor, obj_id: str, version: int, note: str = "") -> ReviewRecord:
    """批准一个对象版本：绑定 (object_id, version, content_hash) 三元组。

    角色=reviewer/admin → ensure_visible → 状态必须为 pending_review（对已 approved
    的重复批准走幂等返回路径）。成功后翻转对象状态、追加事件，并按需重算任务状态。
    R7：若任务 scope 含同对象更旧版本，本次获批版本经受控联动替代该条目
    （scope_replaced 事件），随后按新 scope 重算任务状态——驳回/待补上下文
    初稿经修订获批后任务可正常闭环。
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
        _replace_scope_on_revision_approval(store, engine, actor, obj_id, version,
                                            obj.created_in_task)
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
    _replace_scope_on_revision_approval(store, engine, actor, obj_id, version,
                                        obj.created_in_task)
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


def _ensure_draft_pair_visible(store, actor, finding) -> None:
    """draft 配对主体的可见性（F1 修复，默认拒绝）：subject_id 形如
    ``draft[i]~draft[j]``，i/j 是 checks 阶段全量草稿列表的下标；草稿条目
    （含 access_labels）持久化在任务 stage_results["text:drafts"]["drafts"]。
    消解阻断 finding 是任务批准的闸门，属写权限——两个被比较草稿的标签都必须
    对操作者可见；任一步不可解析（任务/stage_results 缺失、无草稿、索引越界、
    标签缺失）→ PermissionDeniedError。断链长期方案（finding 生成时持久化
    配对资源映射）记交付说明 P1，P0 用 stage_results 现有数据。
    """
    match = _DRAFT_PAIR_RE.match(finding.subject_id or "")
    if match is None:
        raise PermissionDeniedError(
            f"发现主体不可解析，默认拒绝消解：{finding.subject_type}:{finding.subject_id}")
    task = store.get_task(finding.task_id) if finding.task_id else None
    entries = None
    # 畸形持久化数据（stage_results/text:drafts 非 dict）不逃逸 AttributeError，
    # 统一按"主体不可解析"默认拒绝（复审建议项）
    if task is not None and isinstance(task.stage_results, dict):
        text_stage = task.stage_results.get("text:drafts")
        if isinstance(text_stage, dict):
            entries = text_stage.get("drafts")

    def _labels_at(idx: int, ref: str) -> list[str]:
        try:
            draft = entries[idx].get("draft")  # type: ignore[index]
            labels = draft.get("access_labels")
        except (TypeError, IndexError, AttributeError, KeyError) as exc:
            raise PermissionDeniedError(
                f"发现主体草稿不可解析，默认拒绝消解：{ref}"
                f"（任务 {finding.task_id} 的 text 阶段草稿缺失或索引越界）") from exc
        if not isinstance(labels, list):
            raise PermissionDeniedError(
                f"发现主体草稿缺少资源标签，默认拒绝消解：{ref}")
        return labels

    ensure_visible(actor, _labels_at(int(match.group(1)), f"draft[{match.group(1)}]"),
                   f"发现配对草稿 draft[{match.group(1)}]")
    ensure_visible(actor, _labels_at(int(match.group(2)), f"draft[{match.group(2)}]"),
                   f"发现配对草稿 draft[{match.group(2)}]")


def _ensure_finding_subject_visible(store, actor, finding) -> None:
    """finding 主体资源可见性（R5/F1 修复，默认拒绝）：主体解析到已登记资源且
    资源标签对操作者不可见时，拒绝消解——不更新任何状态。

    - asset → 资产 access_labels；object/flow → 对象版本 access_labels
      （finding 未带版本时取最新版本）；主体资源不存在 → 指名拒绝；
    - draft 配对 → 配对双方草稿的 access_labels（F1 修复：经 stage_results
      解析，默认拒绝不可解析主体；消解阻断 finding 属写权限，无放行分支）；
    - 其余未知主体类型的可见性无法核实 → 默认拒绝。
    """
    if finding.subject_type == "draft":
        _ensure_draft_pair_visible(store, actor, finding)
        return
    if finding.subject_type == "asset":
        asset = store.get_asset(finding.subject_id)
        if asset is None:
            raise PermissionDeniedError(
                f"发现主体资产不存在，默认拒绝消解：{finding.subject_id}")
        ensure_visible(actor, asset.access_labels, f"发现主体资产 {finding.subject_id}")
        return
    if finding.subject_type in ("object", "flow"):
        obj = (store.get_object(finding.subject_id, finding.subject_version)
               if finding.subject_version is not None
               else store.latest_versions([finding.subject_id]).get(finding.subject_id))
        if obj is None:
            raise PermissionDeniedError(
                f"发现主体对象不存在，默认拒绝消解：{finding.subject_id}")
        ensure_visible(actor, obj.access_labels,
                       f"发现主体对象 {finding.subject_id} v{obj.version}")
        return
    raise PermissionDeniedError(
        f"发现主体类型未知，可见性无法核实，默认拒绝消解："
        f"{finding.subject_type}:{finding.subject_id}")


def resolve(store, engine, actor, finding_id: str, resolution: FindingResolution,
            note: str = "") -> None:
    """消解一条 finding（escalate/keep_both/reject_draft）。

    明确：resolve 不是批准——只更新 finding 的决议/时间/操作者并追加事件，
    不触发任务状态重算（任务推进只发生在批准路径的 maybe_approve_task）。
    R5 修复次序：先查角色 → 校验决议取值 → 查 finding（不存在指名拒绝）→
    主体资源可见性（默认拒绝）→ 全部通过后才在同一事务内更新决议 + 追加事件；
    权限不足不产生任何写入。
    """
    _require_reviewer(actor)
    if resolution not in _RESOLVABLE:
        raise StateTransitionError(
            f"resolve 不接受 {resolution.value}：resolved_by_revision 仅在修订后由系统置位，"
            "open 表示未消解")
    finding = store.get_finding(finding_id)
    if finding is None:
        raise BrflowError(f"发现不存在：{finding_id}")
    _ensure_finding_subject_visible(store, actor, finding)
    with engine.begin() as conn:
        store.resolve_finding_in_conn(conn, finding_id, resolution,
                                      actor.user_id, utc_now_iso())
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
