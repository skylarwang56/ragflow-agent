"""检查工作台编辑服务（W2；用户启动 Prompt §三2/§四）。

语义边界：
- 检查≠正式审核：编辑**不需要批准记录**即成为任务当前有效结果（由任务 scope
  表达），但新版本 review_state 诚实为 pending_review——不谎报 approved/published，
  不伪造批准记录；旧通道语义不变（export package 批准门槛、"修订获批才替换
  scope"的 R7 联动均不受影响，本模块走独立的 workbench_* 审计事件）；
- 同一事务：新版本落库 + 流程关系重写 + scope CAS 替换 + 审计事件；CAS 有界
  重试（3 次，同 R7 口径），scope 整体等值比较防并发编辑丢失；
- 引用级联：编辑/拆分/合并后，**任务 scope 内**引用受影响 (对象,版本) 的流程
  全部升版并重写步骤引用，保证"scope ⊇ 流程锁定引用"闭包一致（检查编辑后
  可直接导出，不因编辑断链）；非本任务 scope 的流程引用（历史/其他任务）
  锁定不回改；旧版本与旧流程关系行保留（历史不回改）；
- 来源与图片不丢失：拆分双方继承原 source_refs，配图归属显式划分（并集守恒）；
  合并取来源/图片并集；适用条件不一致时不合并条件（置空 + 事件记录），不编造；
- 流程中的步骤顺序属流程关系：重排生成新流程版本（scope relations 条目同步），
  不改共享步骤自身版本，不影响其他流程对该步骤的引用与顺序；
- 权限：reviewer/admin 角色 + 基准版本资源可见（默认拒绝）；任务状态门槛：
  仅 pending_review/approved/exported 可编辑。
"""
from sqlalchemy.engine import Engine

from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import (BrflowError, ReferenceValidationError, StateTransitionError,
                      StateTransitionError)
from ..hashing import canonical_hash, object_content_payload
from ..models.enums import ObjectType, ReviewState, Role, TaskStatus
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..storage import ids
from .revision import _next_version

# 检查编辑的任务状态门槛：处理完成后的三种状态（new/processing/failed 拒绝）
_EDITABLE_STATUSES = {TaskStatus.PENDING_REVIEW, TaskStatus.APPROVED,
                      TaskStatus.EXPORTED}
_ALLOWED_STR = {s.value for s in _EDITABLE_STATUSES}
_UNSET = object()


class _CasMiss(Exception):
    """scope CAS 未命中（并发修改），触发事务回滚后有界重试。"""


def _require_editable_task(store, task_id: str):
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    if task.status not in _EDITABLE_STATUSES:
        raise BrflowError(
            f"任务 {task_id} 当前状态为 {task.status.value}，检查编辑需在处理完成后进行"
            "（处理中/失败的任务不构成可编辑的有效结果）")
    return task


def _scope_version(scope: dict, obj_id: str) -> int:
    ver = (scope.get("object_versions") or {}).get(obj_id)
    if ver is None:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 不在任务当前结果范围内"
            "（可能已被拆分/合并，或属于其他任务）")
    return ver


def _base_or_fail(store, obj_id: str, base_version: int) -> ObjectVersion:
    base = store.get_object(obj_id, base_version)
    if base is None:
        raise BrflowError(f"对象版本不存在：{obj_id} v{base_version}")
    return base


def _asset_hashes_or_fail(store, image_refs: list[str]) -> dict[str, str]:
    asset_ids = sorted(set(image_refs))
    hashes = store.asset_hash_map(asset_ids)
    missing = set(asset_ids) - set(hashes)
    if missing:
        raise ReferenceValidationError(f"配图引用的资产缺少登记记录：{sorted(missing)}")
    return hashes


def _copy_sources(base: ObjectVersion) -> list[SourceRef]:
    return [SourceRef(**s.model_dump()) for s in base.source_refs]


def _cas_commit(store, engine: Engine, task_id: str, apply_fn) -> dict:
    """CAS 有界重试：apply_fn(conn, scope) 在事务内完成业务写入并返回新 scope；
    CAS 未命中整体回滚后重读重试（最多 3 次，同 R7 口径）。"""
    last: Exception | None = None
    for _ in range(3):
        task = store.get_task(task_id)
        if task is None:
            raise BrflowError(f"任务不存在：{task_id}")
        if task.status not in _EDITABLE_STATUSES:
            raise BrflowError(
                f"任务 {task_id} 状态已变为 {task.status.value}，检查编辑被拒")
        scope = dict(task.scope or {})
        try:
            with engine.begin() as conn:
                new_scope = apply_fn(conn, scope)
                if not store.update_scope_in_conn(
                        conn, task_id, old_scope=scope, new_scope=new_scope,
                        allowed_statuses=_ALLOWED_STR):
                    raise _CasMiss()
            return new_scope
        except _CasMiss as exc:
            last = exc
            continue
    raise BrflowError(
        f"结果范围已被并发修改（重试 3 次未命中：{last}），请刷新页面后重试")


def _rewrite_scope_flows(store, conn, versions: dict, relations: dict, *,
                         replace_map: dict | None = None,
                         coalesce: dict | None = None) -> tuple[dict, dict]:
    """scope 内引用受影响 (对象,版本) 的流程全部升版并重写步骤引用（同 conn）。

    replace_map: {(old_obj, old_ver): [(new_obj, new_ver), ...]}——按序展开替换；
    coalesce: {"targets": set[(obj, ver)], "to": (obj, ver)}——多目标合并为一个
    引用（保留首次出现位置与其条件，其余出现位置移除）。
    返回更新后的 (versions, relations)（新流程版本条目已写入）。
    """
    replace_map = replace_map or {}
    targets = (coalesce or {}).get("targets") or set()
    merged_ref = (coalesce or {}).get("to")
    for flow_id in list(relations.keys()):
        flow_ver = relations[flow_id]
        rels = store.get_flow_relations(flow_id, flow_ver)

        def _refs_of(entries: list[FlowStepRef]) -> list[tuple[str, int]]:
            return [(e.step_object_id, e.step_version) for e in entries]

        existing = _refs_of(rels)
        affected = any(k in replace_map or k in targets for k in existing)
        if not affected:
            continue
        new_entries: list[FlowStepRef] = []
        emitted = False
        changed = False
        for r in rels:
            key = (r.step_object_id, r.step_version)
            if key in targets and merged_ref is not None:
                changed = True
                if not emitted:
                    new_entries.append(FlowStepRef(
                        flow_object_id=flow_id, flow_version=0,
                        step_object_id=merged_ref[0], step_version=merged_ref[1],
                        position=0, conditions=dict(r.conditions)))
                    emitted = True
                continue
            if key in replace_map:
                changed = True
                for k, (nobj, nver) in enumerate(replace_map[key]):
                    new_entries.append(FlowStepRef(
                        flow_object_id=flow_id, flow_version=0,
                        step_object_id=nobj, step_version=nver, position=0,
                        conditions=dict(r.conditions) if k == 0 else {}))
                continue
            new_entries.append(FlowStepRef(
                flow_object_id=flow_id, flow_version=0,
                step_object_id=r.step_object_id, step_version=r.step_version,
                position=0, conditions=dict(r.conditions)))
        if not changed:
            continue
        flow_base = store.get_object(flow_id, flow_ver)
        if flow_base is None:
            raise BrflowError(f"流程版本不存在：{flow_id} v{flow_ver}")
        new_flow_ver = _next_version(store, flow_id)
        final_entries = [FlowStepRef(
            flow_object_id=flow_id, flow_version=new_flow_ver,
            step_object_id=e.step_object_id, step_version=e.step_version,
            position=pos, conditions=e.conditions)
            for pos, e in enumerate(new_entries, start=1)]
        new_flow = ObjectVersion(
            object_id=flow_id, version=new_flow_ver, otype=flow_base.otype,
            title=flow_base.title, body=flow_base.body,
            image_refs=list(flow_base.image_refs),
            applicability=dict(flow_base.applicability),
            source_refs=_copy_sources(flow_base),
            access_labels=list(flow_base.access_labels),
            review_state=ReviewState.PENDING_REVIEW,
            revision_of={"object_id": flow_id, "version": flow_ver},
            created_in_task=flow_base.created_in_task)
        asset_hashes = _asset_hashes_or_fail(store, new_flow.image_refs)
        content_hash = canonical_hash(object_content_payload(
            new_flow, asset_hashes,
            relation_snapshot=[e.model_dump() for e in final_entries]))
        store.insert_object_in_conn(conn, new_flow, content_hash)
        store.replace_flow_relations_in_conn(conn, flow_id, new_flow_ver,
                                             final_entries)
        versions[flow_id] = new_flow_ver
        relations[flow_id] = new_flow_ver
    return versions, relations


def apply_object_edit(store, engine: Engine, actor, task_id: str, obj_id: str,
                      base_version: int, *, title=_UNSET, body=_UNSET,
                      image_refs=_UNSET, applicability=_UNSET, reason: str = "") -> ObjectVersion:
    """检查编辑：未提供的维度继承基准版本；新版本即时成为任务当前有效结果。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, obj_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（可能已在其他操作中更新，请刷新后重试）")
    base = _base_or_fail(store, obj_id, base_version)
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    new_version_num = _next_version(store, obj_id)
    version = ObjectVersion(
        object_id=obj_id, version=new_version_num, otype=base.otype,
        title=base.title if title is _UNSET else title,
        body=base.body if body is _UNSET else body,
        image_refs=list(base.image_refs) if image_refs is _UNSET else list(image_refs),
        applicability=dict(base.applicability) if applicability is _UNSET
        else dict(applicability),
        source_refs=_copy_sources(base),
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": obj_id, "version": base_version},
        created_in_task=base.created_in_task)
    asset_hashes = _asset_hashes_or_fail(store, version.image_refs)
    copied_steps: list[FlowStepRef] = []
    if base.otype == ObjectType.PROCESS:
        # 流程内容修订复制全部步骤关系到新版本（同 edit_draft R2 口径：只改
        # 标题/正文不丢步骤关系）。
        copied_steps = [FlowStepRef(flow_object_id=obj_id,
                                    flow_version=new_version_num,
                                    step_object_id=r.step_object_id,
                                    step_version=r.step_version,
                                    position=r.position,
                                    conditions=dict(r.conditions))
                        for r in store.get_flow_relations(obj_id, base_version)]
        content_hash = canonical_hash(object_content_payload(
            version, asset_hashes, relation_snapshot=[
                s.model_dump() for s in copied_steps]))
    else:
        content_hash = canonical_hash(
            object_content_payload(version, asset_hashes))

    def apply(conn, scope_now: dict) -> dict:
        store.insert_object_in_conn(conn, version, content_hash)
        if copied_steps:
            store.replace_flow_relations_in_conn(conn, obj_id, new_version_num,
                                                 copied_steps)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions[obj_id] = new_version_num
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations,
            replace_map={(obj_id, base_version): [(obj_id, new_version_num)]})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id, action="workbench_edit_applied",
                     entity_type="object", entity_id=obj_id,
                     entity_version=new_version_num, content_hash=content_hash,
                     task_id=task_id,
                     details={"base_version": base_version, "reason": reason,
                              "channel": "workbench", "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return version


def split_object(store, engine: Engine, actor, task_id: str, obj_id: str,
                 base_version: int, *, head_title: str, tail_title: str,
                 body_head: str, body_tail: str,
                 head_image_refs: list[str]) -> tuple[ObjectVersion, ObjectVersion]:
    """拆分内容单元为两张卡片：来源双方继承、配图显式归属（并集守恒）、
    scope 内流程引用展开为（上）（下）连续两条。流程对象不支持拆分。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, obj_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（请刷新后重试）")
    base = _base_or_fail(store, obj_id, base_version)
    if base.otype == ObjectType.PROCESS:
        raise BrflowError(
            "流程对象不支持拆分（步骤顺序属流程关系）；请使用流程步骤重排或内容修订")
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    head_refs = list(head_image_refs)
    unknown = [r for r in head_refs if r not in base.image_refs]
    if unknown:
        raise ReferenceValidationError(
            f"配图归属无效（不在原对象配图列表）：{unknown}")
    tail_refs = [r for r in base.image_refs if r not in head_refs]
    head_hashes = _asset_hashes_or_fail(store, head_refs)
    tail_hashes = _asset_hashes_or_fail(store, tail_refs)

    def _make(oid: str, title: str, body: str, refs: list[str],
              hashes: dict[str, str]) -> tuple[ObjectVersion, str]:
        version = ObjectVersion(
            object_id=oid, version=1, otype=base.otype, title=title, body=body,
            image_refs=list(refs), applicability=dict(base.applicability),
            source_refs=_copy_sources(base),
            access_labels=list(base.access_labels),
            review_state=ReviewState.PENDING_REVIEW,
            revision_of={"object_id": obj_id, "version": base_version},
            created_in_task=base.created_in_task)
        content_hash = canonical_hash(object_content_payload(version, hashes))
        return version, content_hash

    head_id, tail_id = ids.new_object_id(), ids.new_object_id()
    head, head_hash = _make(head_id, head_title, body_head, head_refs, head_hashes)
    tail, tail_hash = _make(tail_id, tail_title, body_tail, tail_refs, tail_hashes)

    def apply(conn, scope_now: dict) -> dict:
        store.insert_object_in_conn(conn, head, head_hash)
        store.insert_object_in_conn(conn, tail, tail_hash)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions.pop(obj_id, None)
        versions[head.object_id] = 1
        versions[tail.object_id] = 1
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations,
            replace_map={(obj_id, base_version): [(head.object_id, 1),
                                                  (tail.object_id, 1)]})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id, action="workbench_split_applied",
                     entity_type="object", entity_id=obj_id,
                     entity_version=base_version, task_id=task_id,
                     details={"head": head.object_id, "tail": tail.object_id,
                              "channel": "workbench", "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return head, tail


def merge_objects(store, engine: Engine, actor, task_id: str,
                  first: tuple[str, int], second: tuple[str, int], *,
                  title: str) -> ObjectVersion:
    """合并两张卡片：正文顺序拼接、图片/来源并集、适用条件不一致时不合并条件
    （置空 + 事件记录，不编造）；scope 内流程引用合并为单一引用（首次出现位置）。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    (a_id, a_ver), (b_id, b_ver) = first, second
    if a_id == b_id:
        raise BrflowError("不能合并同一对象")
    scope = dict(store.get_task(task_id).scope or {})
    for oid, ver in ((a_id, a_ver), (b_id, b_ver)):
        current = _scope_version(scope, oid)
        if current != ver:
            raise StateTransitionError(
                f"版本冲突：对象 {oid} 当前有效版本为 v{current}，提交基于 "
                f"v{ver}（请刷新后重试）")
    base_a = _base_or_fail(store, a_id, a_ver)
    base_b = _base_or_fail(store, b_id, b_ver)
    if base_a.otype != base_b.otype:
        raise BrflowError(
            f"合并对象类型不一致：{base_a.otype.value} vs {base_b.otype.value}")
    if base_a.otype == ObjectType.PROCESS:
        raise BrflowError("流程对象不支持合并（流程关系请使用步骤重排/内容修订）")
    ensure_visible(actor, base_a.access_labels, f"对象 {a_id} v{a_ver}")
    ensure_visible(actor, base_b.access_labels, f"对象 {b_id} v{b_ver}")

    applicability = dict(base_a.applicability)
    applicability_conflict = base_a.applicability != base_b.applicability
    if applicability_conflict:
        applicability = {}  # 条件不一致：不合并、不编造，事件记录转人工
    body = (base_a.body.rstrip() + "\n\n" + base_b.body).strip()
    if not base_a.body.strip():
        body = base_b.body.strip()
    elif not base_b.body.strip():
        body = base_a.body.strip()
    image_refs = list(base_a.image_refs)
    for ref in base_b.image_refs:
        if ref not in image_refs:
            image_refs.append(ref)
    sources = _copy_sources(base_a)
    seen = {(s.document_id, canonical_hash(s.locator), s.excerpt_hash)
            for s in sources}
    for s in base_b.source_refs:
        key = (s.document_id, canonical_hash(s.locator), s.excerpt_hash)
        if key not in seen:
            sources.append(SourceRef(**s.model_dump()))
            seen.add(key)
    merged_id = ids.new_object_id()
    merged = ObjectVersion(
        object_id=merged_id, version=1, otype=base_a.otype, title=title,
        body=body, image_refs=image_refs, applicability=applicability,
        source_refs=sources, access_labels=list(base_a.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": a_id, "version": a_ver,
                     "merged_with": {"object_id": b_id, "version": b_ver}},
        created_in_task=base_a.created_in_task)
    merged_hash = canonical_hash(object_content_payload(
        merged, _asset_hashes_or_fail(store, merged.image_refs)))

    def apply(conn, scope_now: dict) -> dict:
        store.insert_object_in_conn(conn, merged, merged_hash)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions.pop(a_id, None)
        versions.pop(b_id, None)
        versions[merged.object_id] = 1
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations,
            coalesce={"targets": {(a_id, a_ver), (b_id, b_ver)},
                      "to": (merged.object_id, 1)})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id, action="workbench_merge_applied",
                     entity_type="object", entity_id=merged.object_id,
                     entity_version=1, content_hash=merged_hash, task_id=task_id,
                     details={"merged": [a_id, b_id],
                              "applicability_conflict": applicability_conflict,
                              "channel": "workbench", "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return merged


def reorder_flow_steps(store, engine: Engine, actor, task_id: str, flow_id: str,
                       base_version: int, step_object_ids: list[str]) -> ObjectVersion:
    """流程步骤重排：生成新流程版本（顺序属流程关系），scope 同步；
    只能重排现有步骤（不能增删）；不改步骤自身版本；重复条件化引用的流程
    （同一步骤多条件出现）无法用对象列表表达 → 明确拒绝。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, flow_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：流程 {flow_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（请刷新后重试）")
    base = _base_or_fail(store, flow_id, base_version)
    if base.otype != ObjectType.PROCESS:
        raise BrflowError(f"对象 {flow_id} 不是流程，步骤重排仅适用于流程")
    ensure_visible(actor, base.access_labels, f"流程 {flow_id} v{base_version}")
    rels = store.get_flow_relations(flow_id, base_version)
    by_obj: dict[str, FlowStepRef] = {}
    for r in rels:
        if r.step_object_id in by_obj:
            raise BrflowError(
                "流程含同一步骤的重复条件化引用，整体重排无法表达条件差异；"
                "请逐条修订该流程关系")
        by_obj[r.step_object_id] = r
    requested = list(step_object_ids)
    if (sorted(requested) != sorted(by_obj)
            or len(set(requested)) != len(requested)):
        raise BrflowError(
            "重排列表与流程当前步骤集合不一致（只能重排现有步骤，不能增删）")
    new_flow_ver = _next_version(store, flow_id)
    steps = [FlowStepRef(flow_object_id=flow_id, flow_version=new_flow_ver,
                         step_object_id=obj,
                         step_version=by_obj[obj].step_version,
                         position=pos,
                         conditions=dict(by_obj[obj].conditions))
             for pos, obj in enumerate(requested, start=1)]
    new_flow = ObjectVersion(
        object_id=flow_id, version=new_flow_ver, otype=base.otype,
        title=base.title, body=base.body, image_refs=list(base.image_refs),
        applicability=dict(base.applicability), source_refs=_copy_sources(base),
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": flow_id, "version": base_version},
        created_in_task=base.created_in_task)
    content_hash = canonical_hash(object_content_payload(
        new_flow, _asset_hashes_or_fail(store, new_flow.image_refs),
        relation_snapshot=[s.model_dump() for s in steps]))

    def apply(conn, scope_now: dict) -> dict:
        store.insert_object_in_conn(conn, new_flow, content_hash)
        store.replace_flow_relations_in_conn(conn, flow_id, new_flow_ver, steps)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions[flow_id] = new_flow_ver
        relations[flow_id] = new_flow_ver
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id,
                     action="workbench_flow_reordered",
                     entity_type="object", entity_id=flow_id,
                     entity_version=new_flow_ver, content_hash=content_hash,
                     task_id=task_id,
                     details={"base_version": base_version,
                              "order": requested, "channel": "workbench",
                              "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return new_flow
