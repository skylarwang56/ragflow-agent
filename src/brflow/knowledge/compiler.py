"""完整主题编译器（会话B）。

契约：``knowledge-contracts-v1``（唯一来源 ``brflow.knowledge.contracts``，
主控M维护）；本模块实现冻结签名 ``compile_bundle(inputs) -> KnowledgeBundle``
（纯函数：无网络、无发布副作用、不猜远端 URL）。

编译策略 ``brflow-compiler-v1``（最小增量；执行单 §8/§14.5，§15 为事实基准）：

- 一个完整业务主题默认一个 unit：顶层对象（process/section）各一 unit；
- section 正文完整保留、不重拆（账号申请两子节等同块保留在同一 unit 的正文与
  part 中；编译器不重新解析文档内容，§15.3.3）；
- process 的步骤经 ``flow_relations`` 按 position 归入父流程 unit（不默认生成
  单步 unit/碎片）；共享步骤在每个引用流程中完整展开（同版本数据源，各流程
  条件分别落地到对应 part，不串用）；一个主题一个 unit 与内部 step 对象并存；
- 顺序：unit 顺序 = 调用方固定 scope 顺序（M 接线时按已保存/来源顺序传入
  ``objects``）；流程内部按关系 position；编译器不推导"先申请后获取"之类业务
  执行依赖（执行单 §1）；
- ``unit_overrides`` 人工边界修正，最小确定性语义：
  - ``merge``   ：列入对象（process/section）合并为一个 unit，标题取
    ``unit_title`` 或首对象标题；
  - ``regroup`` ：同 merge，但 ``unit_title`` 必填（人工重定义主题标题）；
  - ``split``   ：列入的顶层对象各自成独立 unit；流程步骤禁止 split（防碎片）；
  - 步骤归属一律由流程关系决定，不进 override 成员表；
- process 自身完整保留（M 2026-10-30 指示修复①）：流程对象自己的正文与配图
  渲染进检索正文并纳入资产闭包检查（未登记/格式非法/越界一律阻断），进入
  unit.asset_refs 与 bundle 资产清单；单成员 unit 作主题级前置内容，多成员
  合并 unit 中流程成员独立成节（保留成员归属，见下条归属规则）；
- 适用条件按归属渲染（M 2026-10-30 指示修复②）：主题条件、章节/步骤/流程成员
  自身条件、流程关系条件分别以"适用条件（主题/章节/步骤/流程/流程关系）：
  {JSON 原样}"成行进入检索正文，值不推导、不改写；结构化归属同时保留在
  unit.applicability 与 part.applicability（流程关系条件在 part 内记为
  flow_conditions）。归属规则（M 2026-10-30 三次复核缺陷修复）：
  - 单成员 unit：条件属主题本身，unit 级渲染一次（"适用条件（主题）"）；
    流程成员正文与配图作主题级前置内容（不冒充子节）；
  - 多成员合并 unit：不出主题级条件行；流程成员独立成节（BundlePart），
    其自身正文、配图、条件以"适用条件（流程）"按成员归属保留——修复前第二
    及后续流程成员的条件在 Bundle 中无处落结构、正文中也不渲染（丢失）；
    process+section 混合合并同理；步骤仍按 FlowStepRef.position 跟随各自
    流程成员之后；
- 批准双查（AGENTS.md §11.2）：``review_state == approved`` 且存在版本级
  ``ApprovalRef``，缺一即 ``ContractError``；批准证据快照
  （record_hash/decided_by/decided_at）复制进 ``bundle.approvals`` 并强制覆盖
  unit 内全部对象版本（契约 v2 复核点4：bundle 自足可验）；
- ACL 形状检查与 auth 默认拒绝语义一致（auth/service.can_see）：对象/引用资产
  空标签、unit 成员标签交集为空 → 拒绝；实际按操作者的可见性校验仍由 M 接线；
- 资产：引用闭包校验（缺图阻断，不静默降级为纯文字）、sha256/大小格式、
  图注取 ``Asset.source_ref["caption"]`` 原文，不编造；编译只产出
  ``{{asset_url:<asset_id>}}`` 占位；``Asset.rel_path``（现有落库为绝对路径）
  经 ``normalize_asset_rel_path(inputs.assets_root)`` 相对化为受控 POSIX 路径
  （契约 v2 复核点5，本机路径绝不进发布载荷）；
- 正文：源文正文原样透传（含源文 URL，契约 v2 复核点2 不再误拒）；图片绑定
  仅经占位符，正文中 Markdown 图片目标非占位符由契约校验器拒绝；
- 超长：超过 ``max_unit_chars`` 明确阻断并指出需调整主题边界，不静默拆片；
  ``None`` = 编译期不设阈值（大小与风险记录进快照 meta，交发布侧策略）。

契约 v2（knowledge-contracts-v2，M ~10:50 修订通知）已在本实现落地：资产路径
相对化、批准证据快照、来源 URL 透传。编译→发布对接的接入按 M 通知暂缓，由 M
统一接线。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..errors import ContractError
from ..models.enums import ObjectType, ReviewState
from ..models.objects import ObjectVersion
from ..models.relations import FlowStepRef
from ..util import utc_now_iso
from . import render
from .contracts import (
    ApprovalRef,
    BundleAsset,
    BundleUnit,
    CompileInputs,
    ConsistencyStatus,
    KnowledgeBundle,
    ObjectRef,
    UnitPart,
    normalize_asset_rel_path,
)

COMPILER_STRATEGY_VERSION = "brflow-compiler-v1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class _Group:
    """一个待编译 unit 的静态分组（成员为 scope 内 object_id）。"""

    unit_id: str
    title: str
    member_ids: list[str]
    seq: int  # 同首成员时的稳定次序（override 声明序）


def compile_bundle(inputs: CompileInputs) -> KnowledgeBundle:
    """固定任务 scope/操作者 → KnowledgeBundle（纯函数，签名冻结）。"""
    _check_basic(inputs)
    objects = _check_scope(inputs)
    _check_approvals(inputs, objects)
    by_flow = _check_relations(inputs, objects)
    assets_by_id = _check_asset_inputs(inputs)
    groups, claimed = _group_units(inputs, objects)
    _check_orphan_steps(objects, by_flow)
    units = [_build_unit(g, inputs, objects, by_flow, assets_by_id) for g in groups]
    _check_unit_sizes(units, inputs.max_unit_chars)
    bundle_assets = _bundle_assets(units, inputs, assets_by_id)
    return KnowledgeBundle(
        compiler_strategy_version=COMPILER_STRATEGY_VERSION,
        task_id=inputs.task_id,
        source_sha256=inputs.source_sha256,
        compiled_at=utc_now_iso(),
        units=units,
        assets=bundle_assets,
        approvals=_approval_evidence(inputs, objects),
        # 交付语义（require_approvals=False，统一 MD 免批准下载）如实标记
        # partial；发布语义恒 complete，既有行为不变。
        approval_coverage="complete" if inputs.require_approvals else "partial",
    )


# ---------------------------------------------------------------------------
# 输入形状与 scope
# ---------------------------------------------------------------------------


def _check_basic(inputs: CompileInputs) -> None:
    if not inputs.task_id:
        raise ContractError("编译输入缺少 task_id")
    if not inputs.actor:
        raise ContractError("编译输入缺少受控操作者标识（actor）")
    if not inputs.source_sha256:
        raise ContractError("编译输入缺少源文档哈希（source_sha256）")
    if not inputs.objects:
        raise ContractError("编译 scope 为空：没有可编译的对象")


def _check_scope(inputs: CompileInputs) -> dict[str, ObjectVersion]:
    objects: dict[str, ObjectVersion] = {}
    for o in inputs.objects:
        prior = objects.get(o.object_id)
        if prior is not None:
            if prior == o:
                raise ContractError(f"对象重复输入：{o.object_id}")
            raise ContractError(
                f"对象 {o.object_id} 在 scope 中存在多个版本"
                f"（v{prior.version}/v{o.version}）：版本歧义，不同版本不得拼入同一主题")
        if not o.access_labels:
            raise ContractError(
                f"对象 {o.object_id} 未标注访问标签：默认拒绝语义下不可发布，"
                f"请补齐 ACL 后重试")
        objects[o.object_id] = o
    return objects


def _check_approvals(
    inputs: CompileInputs, objects: dict[str, ObjectVersion]
) -> None:
    """批准双查（待M复核点：批准证据形态收敛于此）。

    ``require_approvals=False``（统一 MD 免批准交付通道，M 2026-11-06）时
    跳过本查：交付语义不要求批准，也不伪造批准证据（pending 任务
    approvals 如实为空）；发布用途由 verify_apply_inputs（拒绝非 complete
    bundle）与执行闸门独立把守，交付通道不改变任何审核状态。"""
    if not inputs.require_approvals:
        return
    records = {(a.object_id, a.version) for a in inputs.approvals}
    for oid, o in objects.items():
        if o.review_state != ReviewState.APPROVED:
            raise ContractError(
                f"对象 {oid} v{o.version} 审核状态为 {o.review_state.value}"
                f"（非 approved）：批准状态+记录双查不通过，拒绝编译发布内容")
        if (oid, o.version) not in records:
            raise ContractError(
                f"对象 {oid} v{o.version} 缺少版本级批准记录（ApprovalRef）："
                f"批准双查不通过")


def _check_relations(
    inputs: CompileInputs, objects: dict[str, ObjectVersion]
) -> dict[str, list[FlowStepRef]]:
    """流程关系闭包与版本一致性校验；返回 flow_object_id → 按 position 排序。"""
    by_flow: dict[str, list[FlowStepRef]] = {}
    for r in inputs.flow_relations:
        flow = objects.get(r.flow_object_id)
        if flow is None:
            raise ContractError(
                f"流程关系引用不在 scope 的流程对象：{r.flow_object_id}（闭包破损）")
        if flow.otype != ObjectType.PROCESS:
            raise ContractError(
                f"流程关系的主体不是流程对象：{r.flow_object_id}"
                f"（{flow.otype.value}）")
        if flow.version != r.flow_version:
            raise ContractError(
                f"流程 {r.flow_object_id} 关系版本 v{r.flow_version} 与 "
                f"scope v{flow.version} 不一致")
        step = objects.get(r.step_object_id)
        if step is None:
            raise ContractError(
                f"流程关系引用不在 scope 的步骤对象：{r.step_object_id}（闭包破损）")
        if step.otype != ObjectType.STEP:
            raise ContractError(
                f"流程关系引用的对象不是步骤：{r.step_object_id}"
                f"（{step.otype.value}）")
        if step.version != r.step_version:
            raise ContractError(
                f"步骤 {r.step_object_id} 关系版本 v{r.step_version} 与 "
                f"scope v{step.version} 不一致")
        by_flow.setdefault(r.flow_object_id, []).append(r)
    for flow_oid, rels in by_flow.items():
        rels.sort(key=lambda r: r.position)
        positions = [r.position for r in rels]
        if len(set(positions)) != len(positions):
            raise ContractError(
                f"流程 {flow_oid} 的步骤关系 position 存在重复：顺序不明确，"
                f"转人工处理，不编造顺序")
    return by_flow


def _check_asset_inputs(inputs: CompileInputs) -> dict:
    assets_by_id = {}
    for a in inputs.assets:
        if a.asset_id in assets_by_id:
            raise ContractError(f"资产重复输入：{a.asset_id}")
        assets_by_id[a.asset_id] = a
    unknown = sorted(set(inputs.asset_consistency) - set(assets_by_id))
    if unknown:
        raise ContractError(f"asset_consistency 指向未登记资产：{unknown}")
    return assets_by_id


def _validate_asset_use(
    asset_id: str, assets_by_id: dict, owner: str
) -> None:
    """引用资产的闭包与格式校验（缺图阻断，不静默降级）。"""
    a = assets_by_id.get(asset_id)
    if a is None:
        raise ContractError(
            f"{owner} 引用的资产未登记：{asset_id}（缺图阻断，不静默降级为纯文字）")
    if not _SHA256_RE.match(a.sha256):
        raise ContractError(f"资产 {asset_id} 的 sha256 格式不合法：{a.sha256!r}")
    if a.byte_size < 0:
        raise ContractError(f"资产 {asset_id} 的 byte_size 非法：{a.byte_size}")
    if not a.access_labels:
        raise ContractError(
            f"资产 {asset_id} 未标注访问标签：默认拒绝语义下不可发布")


# ---------------------------------------------------------------------------
# 分组（unit 边界）
# ---------------------------------------------------------------------------


def _group_units(
    inputs: CompileInputs, objects: dict[str, ObjectVersion]
) -> tuple[list[_Group], dict[str, str]]:
    order = {o.object_id: i for i, o in enumerate(inputs.objects)}
    claimed: dict[str, str] = {}  # object_id -> override_id
    groups: list[_Group] = []

    def _singleton(oid: str, seq: int) -> _Group:
        return _Group(f"unit_{oid}", objects[oid].title, [oid], seq)

    for ov in inputs.unit_overrides:
        missing = [oid for oid in ov.object_ids if oid not in objects]
        if missing:
            raise ContractError(
                f"边界修正 {ov.override_id} 引用不在 scope 的对象：{missing}")
        for oid in ov.object_ids:
            if objects[oid].otype == ObjectType.STEP:
                raise ContractError(
                    f"边界修正 {ov.override_id}：流程步骤 {oid} 不进 override 成员表，"
                    f"步骤归属由流程关系决定（调整请改流程关系或走解析/检查阶段）")
            if oid in claimed:
                raise ContractError(
                    f"对象 {oid} 出现在多个边界修正中"
                    f"（{claimed[oid]} / {ov.override_id}）：人工边界冲突，转人工处理")
            claimed[oid] = ov.override_id
        if ov.action == "merge":
            title = ov.unit_title or objects[ov.object_ids[0]].title
            groups.append(_Group(f"unit_{ov.override_id}", title,
                                 list(ov.object_ids), len(groups)))
        elif ov.action == "regroup":
            if not ov.unit_title:
                raise ContractError(
                    f"边界修正 {ov.override_id}（regroup）必须提供 unit_title")
            groups.append(_Group(f"unit_{ov.override_id}", ov.unit_title,
                                 list(ov.object_ids), len(groups)))
        elif ov.action == "split":
            for oid in ov.object_ids:
                groups.append(_singleton(oid, len(groups)))
        else:  # pragma: no cover — Literal 已在契约层约束
            raise ContractError(f"未知边界修正动作：{ov.action}")

    for o in inputs.objects:
        if o.object_id in claimed or o.otype == ObjectType.STEP:
            continue
        groups.append(_singleton(o.object_id, len(groups)))

    groups.sort(key=lambda g: (min(order[m] for m in g.member_ids), g.seq))
    return groups, claimed


def _check_orphan_steps(
    objects: dict[str, ObjectVersion],
    by_flow: dict[str, list[FlowStepRef]],
) -> None:
    covered: set[str] = set()
    for rels in by_flow.values():
        covered.update(r.step_object_id for r in rels)
    orphans = sorted(
        oid for oid, o in objects.items()
        if o.otype == ObjectType.STEP and oid not in covered)
    if orphans:
        raise ContractError(
            f"步骤对象缺少流程关系归属：{orphans}（缺上下文转人工处理，"
            f"不默认单步成 unit，不静默丢弃）")


# ---------------------------------------------------------------------------
# unit 构建
# ---------------------------------------------------------------------------


def _intersect(left: set[str] | None, labels: list[str]) -> set[str]:
    return set(labels) if left is None else (left & set(labels))


def _part_from_object(
    o: ObjectVersion, position: int, assets_by_id: dict,
    extra_applicability: dict | None = None,
) -> UnitPart:
    for aid in o.image_refs:
        _validate_asset_use(aid, assets_by_id, f"对象 {o.object_id}")
    part_app = dict(o.applicability)
    if extra_applicability:
        part_app["flow_conditions"] = dict(extra_applicability)
    return UnitPart(
        position=position, title=o.title, body=o.body,
        asset_refs=list(dict.fromkeys(o.image_refs)),
        applicability=part_app, source_refs=list(o.source_refs),
    )


def _build_unit(
    group: _Group,
    inputs: CompileInputs,
    objects: dict[str, ObjectVersion],
    by_flow: dict[str, list[FlowStepRef]],
    assets_by_id: dict,
) -> BundleUnit:
    parts: list[UnitPart] = []
    parts_conditions: list[list[str]] = []
    obj_refs: list[ObjectRef] = []
    labels: set[str] | None = None
    unit_applicability: dict | None = None
    source_seen: set[str] = set()
    source_refs = []
    preamble_bodies: list[str] = []
    preamble_images: list[str] = []
    single_member = len(group.member_ids) == 1

    for oid in group.member_ids:
        o = objects[oid]
        obj_refs.append(ObjectRef(object_id=o.object_id, version=o.version,
                                  otype=o.otype.value))
        labels = _intersect(labels, o.access_labels)
        if unit_applicability is None:
            unit_applicability = dict(o.applicability)
        for sr in o.source_refs:
            key = sr.model_dump_json()
            if key not in source_seen:
                source_seen.add(key)
                source_refs.append(sr)
        if o.otype == ObjectType.PROCESS:
            # 流程成员自身内容保留 + 配图闭包检查（M 指示修复①及三次复核补充）：
            # 单成员 unit → 主题级前置内容（已验收行为）；
            # 多成员合并 unit → 流程成员独立成节，正文/配图/自身条件按成员归属
            # 保留（修复前后续流程成员条件在 Bundle 丢失、正文无归属行）。
            if single_member:
                for aid in o.image_refs:
                    _validate_asset_use(aid, assets_by_id, f"流程 {oid}")
                    if aid not in preamble_images:
                        preamble_images.append(aid)
                if o.body.strip():
                    preamble_bodies.append(o.body)
            else:
                parts.append(_part_from_object(o, len(parts) + 1, assets_by_id))
                parts_conditions.append(render.condition_lines([
                    (render.PROCESS_CONDITION_LABEL, dict(o.applicability)),
                ]))
            rels = by_flow.get(oid) or []
            if not rels:
                raise ContractError(
                    f"流程 {oid} 没有任何步骤关系：无法构成完整主题，"
                    f"阻断（不发布空 unit）")
            for r in rels:
                s = objects[r.step_object_id]
                labels = _intersect(labels, s.access_labels)
                obj_refs.append(ObjectRef(object_id=s.object_id, version=s.version,
                                          otype=s.otype.value))
                parts.append(_part_from_object(s, len(parts) + 1, assets_by_id,
                                               extra_applicability=r.conditions))
                parts_conditions.append(render.condition_lines([
                    (render.STEP_CONDITION_LABEL, dict(s.applicability)),
                    (render.FLOW_CONDITION_LABEL, dict(r.conditions)),
                ]))
        else:
            parts.append(_part_from_object(o, len(parts) + 1, assets_by_id))
            # 单成员章节：自身条件即主题条件（unit 行渲染一次，不重复出 part 行）
            own_label = None if single_member else render.SECTION_CONDITION_LABEL
            parts_conditions.append(render.condition_lines([
                (own_label, dict(o.applicability)),
            ]))

    asset_refs: list[str] = []
    for aid in preamble_images:
        if aid not in asset_refs:
            asset_refs.append(aid)
    for p in parts:
        for aid in p.asset_refs:
            if aid not in asset_refs:
                asset_refs.append(aid)
    for aid in asset_refs:  # 资产标签参与 unit 可见性交集
        labels = _intersect(labels, assets_by_id[aid].access_labels)

    if not labels:
        raise ContractError(
            f"unit {group.unit_id} 成员对象/资产的访问标签交集为空："
            f"权限上下文不一致，转人工处理")

    unit_condition = (
        render.condition_line(render.UNIT_CONDITION_LABEL, unit_applicability or {})
        if single_member else None)

    captions = {aid: assets_by_id[aid].source_ref.get("caption")
                for aid in asset_refs}

    def _marked_or_default(body: str, refs: list[str], owner: str):
        """§2a 图文内嵌（M 2026-11-11 接手，frozen-contract §2a/§4）：有独立行
        内嵌标记 → 校验一图一位与引用一致（默认拒绝，不信任写入侧、不静默
        降级）后原位渲染为资产图片占位，尾部不再追加图片行；无标记 → 旧格式
        行为完全不变（图片按引用顺序渲染在正文后）。"""
        marker_ids = render.image_marker_ids(body)
        if not marker_ids:
            return body, render.image_lines(refs, captions)
        seen: set[str] = set()
        for aid in marker_ids:
            if aid in seen:
                raise ContractError(
                    f"{owner} 正文内嵌标记重复（同一图片至多一个标记）：{aid}")
            seen.add(aid)
        if seen != set(refs):
            detail = sorted(seen.symmetric_difference(set(refs)))
            raise ContractError(
                f"{owner} 图文内嵌标记与配图清单不一致：{detail}")
        return render.translate_inline_markers(body, captions), []

    parts_render = []
    for i, p in enumerate(parts):
        body_r, imgs_r = _marked_or_default(
            p.body, p.asset_refs,
            f"unit {group.unit_id} part {p.position}（{p.title}）")
        parts_render.append((p.title, body_r, imgs_r, parts_conditions[i]))
    warnings = render.warning_texts(asset_refs, inputs.asset_consistency, captions)

    preamble_text = "\n\n".join(preamble_bodies)
    if render.image_marker_ids(preamble_text):
        preamble_render, preamble_images_render = _marked_or_default(
            preamble_text, preamble_images, f"unit {group.unit_id} 前置正文")
    else:
        preamble_render = preamble_text
        preamble_images_render = render.image_lines(preamble_images, captions)
    body_text = render.render_body(
        group.title, parts_render, warnings,
        preamble=preamble_render,
        preamble_images=preamble_images_render,
        unit_condition=unit_condition)

    primary = objects[group.member_ids[0]]
    return BundleUnit(
        unit_id=group.unit_id,
        title=group.title,
        object_refs=obj_refs,
        parts=parts,
        body_text=body_text,
        applicability=unit_applicability or {},
        access_labels=[x for x in primary.access_labels if x in labels],
        warnings=warnings,
        source_refs=source_refs,
        asset_refs=asset_refs,
    )


def _check_unit_sizes(units: list[BundleUnit], max_unit_chars: int | None) -> None:
    if max_unit_chars is None:
        return
    for u in units:
        n = len(u.body_text)
        if n > max_unit_chars:
            raise ContractError(
                f"unit {u.unit_id} 正文 {n} 字符超过 max_unit_chars="
                f"{max_unit_chars}：主题超长，需调整主题边界，不静默拆片")


def _approval_evidence(
    inputs: CompileInputs, objects: dict[str, ObjectVersion]
) -> list[ApprovalRef]:
    """批准证据快照：scope 内每个对象版本的 ApprovalRef（首个，去重）。"""
    by_key: dict[tuple[str, int], ApprovalRef] = {}
    for a in inputs.approvals:
        by_key.setdefault((a.object_id, a.version), a)
    out = []
    for oid, o in objects.items():
        rec = by_key.get((oid, o.version))
        if rec is not None:  # 缺记录已在 _check_approvals 拒绝
            out.append(rec.model_copy())
    return out


def _bundle_assets(
    units: list[BundleUnit], inputs: CompileInputs, assets_by_id: dict
) -> list[BundleAsset]:
    """bundle 资产清单 = 被 unit 引用的闭包，按首次引用顺序。

    rel_path 经 normalize_asset_rel_path 相对化（契约 v2 复核点5）：
    现有落库为绝对路径时必须落在 assets_root 内；越界一律拒绝。
    """
    out: list[BundleAsset] = []
    seen: set[str] = set()
    for u in units:
        for aid in u.asset_refs:
            if aid in seen:
                continue
            seen.add(aid)
            a = assets_by_id[aid]
            out.append(BundleAsset(
                asset_id=a.asset_id,
                rel_path=normalize_asset_rel_path(a.rel_path, inputs.assets_root),
                sha256=a.sha256,
                byte_size=a.byte_size,
                kind=a.kind or "image",
                source_caption=a.source_ref.get("caption"),
                consistency=inputs.asset_consistency.get(
                    aid, ConsistencyStatus.UNCHECKED),
                access_labels=list(a.access_labels),
            ))
    return out
