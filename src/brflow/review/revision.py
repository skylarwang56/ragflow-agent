"""修订 Service（计划 Task 17 CLI 支撑；spec §4.4 draft edit / flow revise）。

语义（AGENTS.md §3、Global Constraints）：
- 修改已审核内容生成新版本：review_state=pending_review、revision_of 指向基准
  版本；历史批准保留但不授权新内容（导出按 content_hash 不匹配自然失效，
  invalidate 语义见 review.service.invalidate_for_new_version）；
- edit_draft 修订 process 对象：从基准版本复制全部步骤关系到新 flow_version
  （step 引用/position/conditions 原样）并计入内容哈希——只改标题/正文不丢
  步骤关系（R2）；
- 新版本落库 + 审计事件 + 任务回待审核（approved/exported → pending_review，
  转换表白名单）= 同一数据库事务；任务不在 approved/exported 时不推进；
- content_hash 走内容白名单（object_content_payload）：流程版本计入关系快照，
  图片引用落为资产哈希（引用未登记资产 → 整体拒绝，指名道姓）；
- flow revise 校验关系文件中每个步骤版本真实存在，并把该流程 missing_step 类
  open Finding 标记 resolved_by_revision（同事务 + 审计事件）；
- 角色 reviewer/admin + 基准版本 ACL 可见（默认拒绝）。
"""
from sqlalchemy.engine import Engine

from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import BrflowError, ReferenceValidationError
from ..hashing import canonical_hash, object_content_payload
from ..models.enums import (FindingKind, FindingResolution, ObjectType, ReviewState,
                            Role, TaskStatus)
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..storage.repo import Store
from ..util import utc_now_iso

_UNSET = object()  # 区分"未提供"与显式 None（全维度修订的字段哨兵）


def _back_to_review_pair(store: Store, task_id: str | None) -> tuple[str, str] | None:
    """任务在 approved/exported 时换发 token，返回 (token, from_status)；否则 None。

    同态换发（to_status=当前状态）获得条件写凭据，业务事务内经
    transition_in_conn 推进；换发未命中（并发状态漂移）→ 显式报错，不带旧凭据写入。
    """
    if not task_id:
        return None
    task = store.get_task(task_id)
    if task is None:
        return None
    if task.status == TaskStatus.APPROVED:
        got = store.try_acquire_task(task_id, {"approved"}, None, to_status="approved")
        return (got[1], "approved") if got else None
    if task.status == TaskStatus.EXPORTED:
        got = store.try_acquire_task(task_id, {"exported"}, None, to_status="exported")
        return (got[1], "exported") if got else None
    return None  # new/processing/pending_review/failed：不在"批准后修订"路径


def _next_version(store: Store, obj_id: str) -> int:
    """新版本号 = 该对象现有最大版本 +1（对象内版本，非全局序号）。"""
    return max((v.version for v in store.list_versions(obj_id)), default=0) + 1


def _base_or_fail(store: Store, obj_id: str, base_version: int) -> ObjectVersion:
    base = store.get_object(obj_id, base_version)
    if base is None:
        raise BrflowError(f"基准版本不存在：{obj_id} v{base_version}")
    return base


def _transition_back_in_conn(conn, task_id: str | None, pair: tuple[str, str] | None,
                             user_id: str) -> None:
    """事务内推进任务回待审核；条件写未命中 → StateTransitionError → 事务整体回滚。"""
    if not task_id or pair is None:
        return
    from ..pipeline.state_machine import transition_in_conn

    transition_in_conn(conn, task_id, pair[0], pair[1], "pending_review",
                       actor=user_id, note="批准后修订，任务回待审核")


def edit_draft(store: Store, engine: Engine, actor, obj_id: str, base_version: int, *,
               reason: str = "", title=_UNSET, body=_UNSET, image_refs=_UNSET,
               applicability=_UNSET, sources=_UNSET) -> ObjectVersion:
    """全维度修订（spec §4.4）：未提供的维度继承基准版本，统一生成新草稿版本。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    base = _base_or_fail(store, obj_id, base_version)
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    new_version = _next_version(store, obj_id)
    version = ObjectVersion(
        object_id=obj_id, version=new_version, otype=base.otype,
        title=base.title if title is _UNSET else title,
        body=base.body if body is _UNSET else body,
        image_refs=list(base.image_refs) if image_refs is _UNSET else list(image_refs),
        applicability=dict(base.applicability) if applicability is _UNSET else dict(applicability),
        source_refs=list(base.source_refs) if sources is _UNSET
        else [SourceRef(**s) for s in sources],
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": obj_id, "version": base_version},
        created_in_task=base.created_in_task)
    asset_ids = sorted(set(version.image_refs))
    asset_hashes = store.asset_hash_map(asset_ids)
    missing = set(asset_ids) - set(asset_hashes)
    if missing:
        raise ReferenceValidationError(f"修订引用的资产缺少登记记录：{sorted(missing)}")
    # 流程内容修订（R2 修复）：从基准版本复制全部步骤关系到新 flow_version
    # （step 引用/position/conditions 原样），并把关系快照纳入内容哈希——口径与
    # runner 草案阶段、revise_flow 一致（object_content_payload 的 relation_snapshot），
    # 只改标题/正文不再产生"新版本 0 步"的空流程。
    copied_steps: list[FlowStepRef] = []
    relation_snapshot: list[dict] | None = None
    if base.otype == ObjectType.PROCESS:
        copied_steps = [FlowStepRef(flow_object_id=r.flow_object_id,
                                    flow_version=new_version,
                                    step_object_id=r.step_object_id,
                                    step_version=r.step_version,
                                    position=r.position, conditions=dict(r.conditions))
                        for r in store.get_flow_relations(obj_id, base_version)]
        relation_snapshot = [s.model_dump() for s in copied_steps]
    content_hash = canonical_hash(object_content_payload(
        version, asset_hashes, relation_snapshot=relation_snapshot))
    pair = _back_to_review_pair(store, base.created_in_task)
    with engine.begin() as conn:
        store.insert_object_in_conn(conn, version, content_hash)
        if copied_steps:
            store.replace_flow_relations_in_conn(conn, obj_id, new_version, copied_steps)
        append_event(conn, actor=actor.user_id, action="draft_revised",
                     entity_type="object", entity_id=obj_id, entity_version=new_version,
                     content_hash=content_hash, task_id=base.created_in_task,
                     details={"reason": reason, "base_version": base_version})
        _transition_back_in_conn(conn, base.created_in_task, pair, actor.user_id)
    return version


def revise_flow(store: Store, engine: Engine, actor, flow_id: str, base_version: int,
                entries: list[dict], reason: str = "") -> ObjectVersion:
    """流程关系修订（spec §4.4）：新流程版本 + 重写该版本 FlowStep 集 + 任务回待审核。

    entries 为关系文件的已解析条目（step_object_id/step_version/position/conditions，
    由 CLI 层校验形状）；flow_object_id/flow_version 由本服务以新流程版本补全——
    关系快照锁定新版本的步骤引用。步骤版本不存在 → 指名道姓拒绝。该流程
    missing_step 类 open Finding 同事务标记 resolved_by_revision。
    """
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    base = _base_or_fail(store, flow_id, base_version)
    if base.otype != ObjectType.PROCESS:
        raise BrflowError(
            f"对象 {flow_id} 不是流程（otype={base.otype.value}），流程修订仅适用于 process")
    ensure_visible(actor, base.access_labels, f"流程 {flow_id} v{base_version}")
    if not entries:
        raise BrflowError("关系文件为空：流程修订至少包含一个步骤引用")
    new_version = _next_version(store, flow_id)
    steps = [FlowStepRef(flow_object_id=flow_id, flow_version=new_version,
                         step_object_id=e["step_object_id"],
                         step_version=e["step_version"], position=e["position"],
                         conditions=e.get("conditions", {})) for e in entries]
    # OBS-M-017 剩余 P2（M 2026-11-05）：新版本快照与写入统一按 position 序
    # （与 repo 读取口径、workbench 共用完整性校验一致）；关系文件条目的数组
    # 序不再影响 content_hash。
    steps.sort(key=lambda s: s.position)
    for s in steps:
        if store.get_object(s.step_object_id, s.step_version) is None:
            raise ReferenceValidationError(
                f"关系文件引用的步骤版本不存在：{s.step_object_id} v{s.step_version}")
    version = ObjectVersion(
        object_id=flow_id, version=new_version, otype=base.otype,
        title=base.title, body=base.body, image_refs=list(base.image_refs),
        applicability=dict(base.applicability), source_refs=list(base.source_refs),
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": flow_id, "version": base_version},
        created_in_task=base.created_in_task)
    asset_hashes = store.asset_hash_map(sorted(set(version.image_refs)))
    content_hash = canonical_hash(object_content_payload(
        version, asset_hashes, relation_snapshot=[s.model_dump() for s in steps]))
    pair = _back_to_review_pair(store, base.created_in_task)
    now = utc_now_iso()
    with engine.begin() as conn:
        store.insert_object_in_conn(conn, version, content_hash)
        store.replace_flow_relations_in_conn(conn, flow_id, new_version, steps)
        append_event(conn, actor=actor.user_id, action="flow_revised",
                     entity_type="object", entity_id=flow_id, entity_version=new_version,
                     content_hash=content_hash, task_id=base.created_in_task,
                     details={"reason": reason, "base_version": base_version,
                              "steps": len(steps)})
        for f in store.findings_for_task(base.created_in_task or ""):
            if (f.kind == FindingKind.MISSING_STEP and f.subject_id == flow_id
                    and f.resolution == FindingResolution.OPEN):
                store.resolve_finding_in_conn(conn, f.finding_id,
                                              FindingResolution.RESOLVED_BY_REVISION,
                                              actor.user_id, now)
                append_event(conn, actor=actor.user_id, action="finding_resolved",
                             entity_type="finding", entity_id=f.finding_id,
                             task_id=base.created_in_task,
                             details={"resolution": "resolved_by_revision",
                                      "via": "flow_revise"})
        _transition_back_in_conn(conn, base.created_in_task, pair, actor.user_id)
    return version
