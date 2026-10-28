"""查询 Service（计划 Task 16）：preview/formal 双态、版本锁定与选版消歧、
流程展开与去重、完整性缺项、ACL 占位/拒绝。

语义（spec §10、AGENTS.md §4）：
- formal 只服务已发布且可见（P1 资源级过滤钩子，交付说明 §1.6）：无已发布版本
  （含对象不存在）→ 空集+原因，不区分存在性（formal 通道不可探测未发布内容）；
  已发布但不可见 → 空集+过滤计数；已发布且可见 → 单版本载荷；多个已发布版本
  → 请求澄清。流程展开（步骤/完整性）属 P2：flow formal 为流程对象级视图。
  当前无发布通道，库内无 PUBLISHED 行，formal 实际仍恒空集+原因；
- 只读已发布：P0 模拟下 approved 即可检索——选版候选 = approved 且 can_see；
- 版本锁定：流程展开按 flow_steps 关系快照锁定 (step_object_id, step_version)，
  不取最新（案例 H：步骤出 v2 后流程 v1 仍返回锁定的 v1 内容）；
- 选版：显式 version 直接校验批准+可见；否则恰一合格版本取之，0 →
  VersionNotApprovedError，>1 → AmbiguousVersionError（候选已过 ACL）；
  in_flow 给定时先校验流程版本（显式 flow_version 不免检）再用其关系锁定
  步骤版本；
- ACL：直接目标不可见 → PermissionDeniedError；展开中不可见步骤 → 占位
  {"placeholder": True, "note": "无权限（已过滤）"}（不泄漏 ID/标题/来源/图片路径，
  与 T14 报告同一措辞；计划测试断言占位不含 object_id 键，故不采用报告的
  "object_id": None 形状）；配图按资产标签二次过滤；
- 角色门禁（R6 修复）：query_flow/query_step 入口统一要求 viewer/reviewer/admin
  （roles=[] 的已配置身份一律拒），先于任何模式/任何对象读取——双条件判定（角色
  允许动作 且 资源可见）不依赖身份配置恰好总是有角色；
- 完整性：check_flow_completeness 生成缺项（no_permission 不泄漏步骤 ID）；
  complete=False 时附中文提示——命中部分步骤不代表流程完整（AGENTS.md §4，
  计划输出结构未含该提示字段，实现者补充 note，已在实现记录注明）；
- 单步问题只返回目标对象 + 前置条件 + 被引关系，不无条件展开全流程；
- 对象集合按 (object_id, version) 去重（共享步骤合并视图载体）；
- related_flows 只列已批准且可见的流程（关系展开不绕过权限、不含未发布内容）；
- 查询为只读操作：不写库、不改状态（计划未要求查询审计事件，未添加）。
"""
from ..auth.service import can_see, ensure_visible, require_role
from ..errors import (AmbiguousVersionError, BrflowError,
                      PermissionDeniedError, VersionNotApprovedError)
from ..models.enums import ReviewState, Role
from ..models.objects import ObjectVersion
from ..pipeline.checkers import check_flow_completeness

_FORMAL_REASON = "P0 无发布能力：formal 模式只返回已发布内容，当前为空集"


def _require_read_role(actor) -> None:
    """查询入口统一角色门禁（R6 修复）：viewer/reviewer/admin 皆可读，roles=[] 拒。

    必须先于 formal/preview 的任何对象读取：'角色允许动作 且 资源可见'的双条件
    判定不因查询模式绕过——无任何角色的已配置身份不得读取知识内容，包括空集
    形态的 formal 通道（契约入口共用本服务，自动获得同一门禁）。
    """
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)


_FORMAL_REASON = "P0 无发布能力：formal 模式只返回已发布内容，当前为空集"
_FORMAL_FILTERED_REASON = "目标存在已发布内容，但当前身份不可见，已按权限过滤"


def _formal_empty() -> dict:
    """formal 空集形态：CLI 渲染与契约均按 results==[]+reason 识别（保持兼容）。"""
    return {"complete": False, "results": [], "reason": _FORMAL_REASON}


def _formal_filtered(count: int) -> dict:
    """formal 过滤形态：计数透明、证据过滤（与 findings ACL 同一语义）。

    不回显目标 ID/标题：调用方之外的任何信息都不出现，filtered_count 只说明
    被权限挡下的已发布版本数。
    """
    return {"complete": False, "results": [],
            "reason": _FORMAL_FILTERED_REASON, "filtered_count": count}


def _formal_object_view(store, actor, obj_id: str, version: int | None = None) -> dict:
    """formal 单对象视图（P1 资源级过滤钩子，交付说明 §1.6）：只服务已发布且可见。

    - 无已发布版本（含对象不存在/显式版本未发布）→ 空集+原因：不区分这些情形，
      formal 不可探测未发布内容的存在性（与恒空集时代同一零探测防线）；
    - 已发布但当前身份不可见 → 空集+filtered_count；
    - 恰一已发布且可见 → 单版本载荷（复用 preview 对象载荷与配图二次过滤）；
    - 多个已发布且可见 → AmbiguousVersionError（候选已过 ACL，请求澄清，
      AGENTS.md §4）；显式 version 指定时按该版本服务，不消歧。

    候选取 PUBLISHED 而非 APPROVED：approved ≠ published（spec D8），preview 与
    formal 是两套内容通道。流程展开（步骤/完整性）属 P2：query_flow 的 formal
    为流程对象级视图，不含 order/objects。
    """
    if version is not None:
        v = store.get_object(obj_id, version)
        if v is None or v.review_state != ReviewState.PUBLISHED:
            return _formal_empty()
        if not can_see(actor, v.access_labels):
            return _formal_filtered(1)
        return {"complete": True, "results": [_object_payload(store, actor, v)]}
    versions = store.list_versions(obj_id)
    published = [v for v in versions if v.review_state == ReviewState.PUBLISHED]
    if not published:
        return _formal_empty()
    visible = [v for v in published if can_see(actor, v.access_labels)]
    if not visible:
        return _formal_filtered(len(published))
    if len(visible) > 1:
        raise AmbiguousVersionError(
            f"对象 {obj_id} 存在多个已发布版本，请指定版本后重试",
            candidates=[{"version": v.version, "title": v.title} for v in visible])
    return {"complete": True, "results": [_object_payload(store, actor, visible[0])]}


def _select_version(store, actor, obj_id: str, version: int | None = None,
                    in_flow: str | None = None,
                    flow_version: int | None = None) -> ObjectVersion:
    """选版助手：候选 = 全部版本中 review_state=approved 且 can_see。

    显式 version 直接校验存在+可见+批准；in_flow 给定（且未显式指定版本）时用该
    流程关系锁定的 step_version；否则恰一合格版本取之，多 → AmbiguousVersionError
    （候选已过 ACL），0 → VersionNotApprovedError。
    """
    if in_flow is not None and version is None:
        # 流程版本（含显式 flow_version）先过批准+可见校验，再据其关系锁定步骤版本
        fv = _select_version(store, actor, in_flow, version=flow_version).version
        locked = [r for r in store.get_flow_relations(in_flow, fv)
                  if r.step_object_id == obj_id]
        if not locked:
            raise VersionNotApprovedError(
                f"流程 {in_flow} v{fv} 未引用步骤 {obj_id}，无法按流程锁定版本")
        version = locked[0].step_version
    if version is not None:
        v = store.get_object(obj_id, version)
        if v is None:
            raise VersionNotApprovedError(f"对象版本不存在：{obj_id} v{version}")
        ensure_visible(actor, v.access_labels, f"对象 {obj_id} v{version}")
        if v.review_state != ReviewState.APPROVED:
            raise VersionNotApprovedError(
                f"对象 {obj_id} v{version} 未批准（当前 {v.review_state.value}），不可检索")
        return v
    versions = store.list_versions(obj_id)
    if not versions:
        raise VersionNotApprovedError(f"对象不存在：{obj_id}")
    if not any(can_see(actor, v.access_labels) for v in versions):
        raise PermissionDeniedError(f"无权限访问：对象 {obj_id}")
    candidates = [v for v in versions
                  if v.review_state == ReviewState.APPROVED and can_see(actor, v.access_labels)]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise AmbiguousVersionError(
            f"对象 {obj_id} 存在多个已批准且可见的版本，请指定版本后重试",
            candidates=[{"version": v.version, "title": v.title} for v in candidates])
    raise VersionNotApprovedError(
        f"对象 {obj_id} 没有已批准且对当前身份可见的版本，不可检索")


def _object_payload(store, actor, v: ObjectVersion) -> dict:
    """对象载荷：配图按资产标签二次过滤，不可见资产不泄漏 ID/路径/哈希。"""
    images: list[dict] = []
    filtered = 0
    for aid in v.image_refs:
        a = store.get_asset(aid)
        if a is not None and can_see(actor, a.access_labels):
            images.append({"asset_id": a.asset_id, "origin": a.origin.value})
        else:
            filtered += 1
    payload = {
        "object_id": v.object_id, "version": v.version, "otype": v.otype.value,
        "title": v.title, "body": v.body, "applicability": v.applicability,
        "images": images,
    }
    if filtered:
        payload["images_note"] = f"部分配图因权限已过滤（共 {filtered} 张）"
    return payload


def _check_mode(mode: str) -> None:
    """mode 兜底校验（service 层不信任调用方，HTTP/CLI 入口前仍应各自约束）。"""
    if mode not in ("preview", "formal"):
        raise BrflowError(f"未知查询模式：{mode}（仅支持 preview|formal）")


def query_flow(store, actor, flow_id: str, version: int | None = None,
               mode: str = "preview") -> dict:
    """流程查询：按 flow_steps 关系快照展开步骤（position 有序）。

    formal → 流程对象级视图（_formal_object_view：已发布且可见才返回载荷，
    不展开步骤——流程展开属 P2）；preview → 流程对象选版（显式 version 校验
    批准+可见，否则恰一合格版本）→ 逐步骤批准+可见判定（不可见 → 占位）→
    完整性缺项清单。
    返回 {mode, flow, objects: {obj_id@ver: payload}（去重集合）, order: [refs],
    complete, missing[, note]}（formal 为 _formal_object_view 形态）。
    R6：入口统一角色门禁（viewer+，先于任何对象读取）。
    """
    _check_mode(mode)
    _require_read_role(actor)
    if mode == "formal":
        return _formal_object_view(store, actor, flow_id, version)
    flow = _select_version(store, actor, flow_id, version)
    rels = store.get_flow_relations(flow_id, flow.version)  # 关系快照锁定，不取最新

    locked: dict[str, int] = {}
    visible_keys: set[tuple[str, int]] = set()
    approved_keys: set[tuple[str, int]] = set()
    payloads: dict[str, dict] = {}
    order: list[dict] = []
    for r in rels:
        key = (r.step_object_id, r.step_version)
        locked[r.step_object_id] = r.step_version
        v = store.get_object(r.step_object_id, r.step_version)
        if v is not None and can_see(actor, v.access_labels):
            visible_keys.add(key)
            if v.review_state == ReviewState.APPROVED:
                approved_keys.add(key)
                payloads[f"{v.object_id}@{v.version}"] = _object_payload(store, actor, v)
            order.append({"step_object_id": r.step_object_id,
                          "step_version": r.step_version,
                          "position": r.position, "conditions": r.conditions})
        else:
            # 不可见（或引用缺失）：占位，不泄漏 ID/标题/来源/图片路径
            order.append({"placeholder": True, "note": "无权限（已过滤）"})

    missing = check_flow_completeness(flow_id, flow.version, locked,
                                      approved_keys, visible_keys)
    if not rels:
        # 0 步流程不得判完整（R2 加固）：关系快照为空/缺失时显式标不完整，
        # 防止空流程被完整性判定误报为可用全流程
        missing.append({"step_object_id": None, "reason": "no_steps"})
    result = {
        "mode": mode,
        "flow": {"object_id": flow.object_id, "version": flow.version,
                 "otype": flow.otype.value, "title": flow.title, "body": flow.body},
        "objects": payloads,
        "order": order,
        "complete": not missing,
        "missing": missing,
    }
    if missing:
        result["note"] = ("流程可能不完整：以上为按已审核且可见数据展开的部分视图，"
                          "命中部分步骤不代表流程完整")
        if not rels:
            result["note"] += "；该流程版本没有任何步骤关系（空流程）"
    return result


def query_step(store, actor, step_id: str, version: int | None = None,
               in_flow: str | None = None, flow_version: int | None = None,
               mode: str = "preview") -> dict:
    """单步查询：目标步骤 + 配图 + 前置条件 + related_flows（不展开全流程）。

    in_flow 给定 → 先按与自动选版相同的规则校验该流程版本（存在+可见+已批准，
    显式 flow_version 不免检），再取该流程关系上的 position/conditions 作为前置
    （版本按关系锁定，可消歧）；related_flows = 该步骤版本被哪些已批准且可见的
    流程引用（含各自 position/conditions），是共享步骤合并视图去重的载体。
    formal → 对象级视图（_formal_object_view）；in_flow/flow_version 仅 preview
    消费（formal 流程上下文与展开属 P2）。
    R6：入口统一角色门禁（viewer+，先于任何对象读取）。
    """
    _check_mode(mode)
    _require_read_role(actor)
    if mode == "formal":
        return _formal_object_view(store, actor, step_id, version)
    step = _select_version(store, actor, step_id, version, in_flow, flow_version)
    result: dict = {
        "mode": mode,
        "object": _object_payload(store, actor, step),
        "in_flow": None,
        "related_flows": [],
    }
    if in_flow is not None:
        # 显式 flow_version 走同一校验路径：未批准/不可见/不存在的流程版本一律拒绝
        fv_obj = _select_version(store, actor, in_flow, version=flow_version)
        fv = fv_obj.version
        refs = [r for r in store.get_flow_relations(in_flow, fv)
                if r.step_object_id == step_id and r.step_version == step.version]
        if not refs:
            raise VersionNotApprovedError(
                f"流程 {in_flow} v{fv} 未以版本 {step.version} 引用步骤 {step_id}")
        result["in_flow"] = [{"flow_id": in_flow, "flow_version": fv,
                              "position": r.position, "conditions": r.conditions}
                             for r in refs]

    # related_flows：只列已批准且可见的流程（关系展开不绕过权限、不含未发布内容）
    for r in store.flows_referencing(step.object_id, step.version):
        fv_obj = store.get_object(r.flow_object_id, r.flow_version)
        if (fv_obj is None or fv_obj.review_state != ReviewState.APPROVED
                or not can_see(actor, fv_obj.access_labels)):
            continue
        result["related_flows"].append({"flow_id": r.flow_object_id,
                                        "flow_version": r.flow_version,
                                        "position": r.position,
                                        "conditions": r.conditions})
    result["related_flows"].sort(key=lambda f: (f["flow_id"], f["position"]))
    return result
