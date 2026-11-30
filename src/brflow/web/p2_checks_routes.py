"""P2 对照检查路由（会话 B；唯一写入者：B）。

由 M 以 ``app.include_router(p2_checks_router)`` 接线进工作台应用（与既有
routes.py 同一 sync def 风格，线程池执行；身份恒为服务端受控配置操作者，
请求不携带身份）。本文件不改 M 的 app.py/routes.py。

提供（P2 计划 §5 + 验收清单 §2）：
- ``GET  /api/tasks/{id}/checks``：图文核对视图——五态（含中文名）、可渲染
  证据（图 URL、原文/图注摘录、OCR/视觉描述、简明差异、来源定位、模型与
  提示词）、处置状态与依据键、程序逻辑疑点（悬空/顺序/条件差异/缺步骤）；
- ``POST /api/tasks/{id}/checks/{subject_type}/{subject_id}/disposition``：
  按状态记录人工处置（保留并备注/修订重查/留待人工/重查），绑定 basis
  哈希；处置与正式批准分开（不推进 approve 状态机）；
- ``GET  /api/tasks/{id}/review``、``POST /api/tasks/{id}/review/run``：
  可选轻量 review（默认关——app.state.p2_review_client 未注入即关闭，
  不发任何外部请求；客户端注入即显式启用）。

边界：
- 不可见资产（ACL 默认拒绝）不出现任何内容，仅计数；
- 资产可见 ≠ 其所在来源章节全文可见（OBS-M-022）：章节摘录按主 result
  同口径（OBS-M-012：引用对象全可见）过滤，受限/无法可靠分离章节的摘录
  保守隐藏并以 excerpt_hidden 如实标注；
- 程序疑点同样按默认拒绝过滤：主体（流程/步骤/finding 资源）不可解析或
  不可见 → 不出标识与证据，仅计数 hidden_logic_findings（OBS-B-005）；
  MISSING_STEP 的多项参与资源逐项 AND（任一项不可见即整条隐藏，
  OBS-M-022）；
- 复核外发受资料边界门禁：仅 data_mode=fictional 可外发，仅本机真实资料
  与未标明虚构性的旧资料在调用客户端前拒绝（OBS-B-003）；
- 检查失败/不确定不以任何形式显示为通过；无观察证据（视觉描述与 OCR 均空）
  不判机器一致（OBS-B-004）；
- 处置按 subject 逐条进行，不存在批量清零入口（验收 Q09）；
- 保存处置不改变任务审核状态、不产生批准记录。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel

from ..auth.service import can_see
from ..errors import BrflowError, PermissionDeniedError
from ..knowledge.contracts import (
    ALLOWED_DISPOSITIONS,
    CheckDisposition,
    ConsistencyStatus,
)
from ..models.enums import FindingKind
from ..pipeline.ingest import document_asset_bindings
from ..review.consistency import (
    STATUS_CN,
    JsonFileDispositionStore,
    AssetCheckEvidence,
    build_asset_check_evidence,
    build_basis_from_evidence,
    disposition_validity,
    latest_disposition_by_subject,
    record_check_disposition,
)
from ..review.findings_acl import participant_labels
from ..review.model_review import (
    JsonReviewReportStore,
    ReviewConfig,
    review_report_staleness,
    run_review,
)

router = APIRouter()

_DISPOSITIONS_DIR = "check_dispositions"
_REVIEWS_DIR = "review_reports"


class DispositionRequest(BaseModel):
    action: str
    note: str = ""


def _ctx(request: Request):
    return (request.app.state.store, request.app.state.registry,
            request.app.state.settings)


def _actor(request: Request):
    _, registry, settings = _ctx(request)
    return registry.actor(settings.web_actor)  # UnknownIdentityError → 403


def _task_with_scope(store, task_id: str):
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    if not (task.scope or {}).get("object_versions"):
        raise BrflowError("任务尚无处理结果：请先运行任务，再打开对照检查。")
    return task


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- 检查视图构建（GET 与处置共用） ----------------------------------------


def _collect_assets(store, actor, task, understandings, findings):
    """汇集本任务引用的资产，按 ACL 分流：可见资产进证据构建；不可见资产
    整体排除（默认拒绝，不出现内容，仅计数）；无资产记录的理解/发现保留
    （呈现为检查失败/仅存量疑点，不冒充一致）。"""
    referenced: list[str] = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is None:
            continue
        for aid in document_asset_bindings(store, d).values():
            referenced.append(aid)
    referenced += [u.asset_id for u in understandings]
    referenced += [f.subject_id for f in findings if f.subject_type == "asset"]
    for obj_ref in (task.scope or {}).get("object_versions", {}):
        obj = store.get_object(obj_ref, (task.scope["object_versions"])[obj_ref])
        if obj is not None:
            referenced += list(obj.image_refs)

    seen: set[str] = set()
    visible: list = []
    denied: set[str] = set()
    hidden_count = 0
    for aid in referenced:
        if aid in seen:
            continue
        seen.add(aid)
        asset = store.get_asset(aid)
        if asset is None:
            continue  # 无记录：保留给证据构建（呈现检查失败/存量疑点）
        if not can_see(actor, asset.access_labels):
            denied.add(aid)
            hidden_count += 1
            continue
        visible.append(asset)
    return visible, denied, hidden_count


def _section_refs_visible(sec_refs: dict, section_id, actor) -> bool:
    """OBS-M-022：章节可见性纯函数（与主 result OBS-M-012 同口径的镜像）。

    章节的可见性由引用它的对象决定：无任何引用对象（无法可靠分离）、任一
    引用对象标签缺失/畸形/对当前操作者不可见 → 整节保守不可见（默认拒绝，
    不以"资产可见"放大来源全文权限）。"""
    ref_labels = sec_refs.get(section_id)
    if not ref_labels:
        return False
    return all(isinstance(lbls, list) and lbls
               and can_see(actor, list(lbls)) for lbls in ref_labels)


def _source_map_for(store, actor, task, visible_ids: set[str]) -> tuple[dict, set]:
    """从解析载荷组装 asset → {excerpt, document_id, section_id}（对照文本）。

    OBS-M-022：资产可见 ≠ 其所在来源章节全文可见。摘录按
    _section_refs_visible（OBS-M-012 同口径）过滤；受限/无法可靠分离章节的
    摘录保守不出。返回 (source_map, 摘录被隐藏的资产集合)——后者供展示层
    如实标注"摘录因权限未显示"，不冒充文档无原文。

    OBS-M-022 补充回归（同字节图片跨章节复用）：同一资产（内容去重后同
    asset_id）可被多个引用指向不同章节。**先逐引用判定章节权限，再按
    asset 归并**——不做 first-wins/last-wins，避免先写入的公开引用跳过
    同资产后续受限引用（或反之）绕过过滤。

    OBS-M-022 补充②（跨文档归并缺口，2026-11-03 实测口径订正）：逐引用
    判定与归并均在**任务全部文档范围**进行（ref_visible/ref_info 跨文档
    累积，文档循环结束后统一归并一次）——"任一来源引用受限或无法判定 →
    整项保守隐藏"在任务级成立；同一资产跨文档被公开与受限文档分别引用时，
    不存在"公开摘录残留/已隐藏资产被后续公开文档重新填入"的顺序缺口，
    对照来源恒取任务内首个可见引用，与文档顺序中的角色排列无关。"""
    source_map: dict[str, dict] = {}
    hidden_excerpt_assets: set[str] = set()
    # 任务范围累积：同一 asset_id 的所有来源引用（跨文档）合并判定
    ref_visible: dict[str, list[bool]] = {}
    ref_info: dict[str, dict] = {}
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is None:
            continue
        payload = d.parse_payload or {}
        section_text = {s.get("id"): (s.get("text") or "")
                        for s in payload.get("sections", [])}
        sec_refs: dict[str, list] = {}
        for obj_meta in payload.get("proposed_objects") or []:
            if not isinstance(obj_meta, dict):
                continue  # 畸形条目不参与引用映射（其章节保守隐藏）
            sid = (obj_meta.get("source") or {}).get("section_id")
            if sid:
                sec_refs.setdefault(sid, []).append(obj_meta.get("access_labels"))
        bindings = document_asset_bindings(store, d)
        for img in payload.get("images", []):
            aid = bindings.get(img.get("asset_ref", ""), "")
            if not aid or aid not in visible_ids:
                continue
            sid = img.get("section_id")
            ok = _section_refs_visible(sec_refs, sid, actor)
            ref_visible.setdefault(aid, []).append(ok)
            if ok and aid not in ref_info:
                ref_info[aid] = {"excerpt": section_text.get(sid, ""),
                                 "document_id": d.doc_id,
                                 "section_id": sid}
    # 任务级统一归并（跨文档，仅一次）：全部来源引用均可见才出对照；
    # 任一引用受限/无法判定 → 整项保守隐藏（摘录+定位），展示层
    # excerpt_hidden 如实标注
    for aid, states in ref_visible.items():
        if states and all(states):
            source_map[aid] = ref_info[aid]
        else:
            hidden_excerpt_assets.add(aid)
    return source_map, hidden_excerpt_assets


def _scope_objects(store, actor, task) -> list:
    objects = []
    versions = (task.scope or {}).get("object_versions", {})
    for oid, ver in versions.items():
        obj = store.get_object(oid, ver)
        if obj is None:
            continue
        if not can_see(actor, obj.access_labels):
            continue  # 默认拒绝：不可见对象不进入证据与绑定
        objects.append(obj)
    return objects


def _logic_findings(store, actor, task) -> tuple[list[dict], int]:
    """确定性程序疑点：悬空引用 / 顺序异常 / 跨流程条件差异 / 缺步骤 finding。
    只报告，不自动补写、不自动合并（计划 §5）。

    OBS-B-005：疑点主体（流程/步骤对象、finding 引用资源）不可解析或对当前
    操作者不可见 → 默认拒绝呈现内容（不出标识与证据），仅计入
    hidden_logic_findings——与资产侧默认拒绝同一纪律，无放行分支。
    返回 (可见疑点, 隐藏计数)。
    """
    out: list[dict] = []
    hidden = 0
    versions = (task.scope or {}).get("object_versions", {})

    def _object_visible(object_id: str, version: int | None) -> bool:
        obj = (store.get_object(object_id, version) if version is not None
               else store.latest_versions([object_id]).get(object_id))
        return obj is not None and can_see(actor, obj.access_labels)

    step_conditions: dict[tuple[str, int], dict[str, dict]] = {}
    for flow_id, flow_ver in ((task.scope or {}).get("relations") or {}).items():
        if not _object_visible(flow_id, flow_ver):
            rels_n = len(store.get_flow_relations(flow_id, flow_ver))
            hidden += rels_n + 1  # 不可见流程：其步骤疑点与顺序疑点均不出内容
            continue
        rels = sorted(store.get_flow_relations(flow_id, flow_ver),
                      key=lambda r: r.position)
        for r in rels:
            if not _object_visible(r.step_object_id, r.step_version):
                hidden += 1  # 不可见步骤：不出步骤标识与悬空疑点
                continue
            if r.step_object_id not in versions:
                out.append({"kind": "dangling_step_ref", "kind_cn": "悬空引用",
                            "flow_object_id": flow_id,
                            "step_object_id": r.step_object_id,
                            "detail": f"流程 {flow_id} v{flow_ver} 引用的步骤 "
                                      f"{r.step_object_id} 不在任务对象范围内"
                                      "（悬空），需人工核查；不自动补写步骤。"})
            step_conditions.setdefault((r.step_object_id, r.step_version), {})[
                f"{flow_id}@{flow_ver}"] = r.conditions
        positions = sorted(r.position for r in rels)
        if positions != list(range(1, len(rels) + 1)):
            out.append({"kind": "order_suspicion", "kind_cn": "顺序疑点",
                        "flow_object_id": flow_id, "step_object_id": None,
                        "detail": f"流程 {flow_id} v{flow_ver} 的步骤位置为 "
                                  f"{positions}，非连续 1..n，需人工核查顺序；"
                                  "不按返回次序推断流程。"})
    for (sid, sver), by_flow in sorted(step_conditions.items()):
        distinct = {json_key(c): c for c in by_flow.values()}
        if len(distinct) > 1:
            out.append({"kind": "condition_divergence", "kind_cn": "条件差异疑点",
                        "flow_object_id": None, "step_object_id": sid,
                        "detail": f"步骤 {sid} v{sver} 在不同流程/位置携带不同"
                                  "适用条件（复用步骤须保留差异转人工确认），"
                                  "需人工确认各场景适用条件；不自动合并。"})
    for f in store.findings_for_task(task.task_id):
        if f.kind == FindingKind.MISSING_STEP:
            labels = participant_labels(store, f)
            # OBS-M-022：participant_labels 契约允许 source 主体返回多项（每项
            # = 一个参与资源的独立标签集合）——呈现要求每个参与资源均可见；
            # 任一项不可见或映射不可解析（None/空）→ 默认拒绝呈现，仅计数
            # （can_see 对空标签项返回 False，缺省拒绝无放行分支）。
            if labels is None or not labels or any(
                    not can_see(actor, list(item)) for item in labels):
                hidden += 1  # finding 主体不可解析/任一参与资源不可见 → 默认拒绝
                continue
            out.append({"kind": "missing_step", "kind_cn": "缺步骤",
                        "flow_object_id": f.subject_id
                        if f.subject_type == "flow" else None,
                        "step_object_id": None,
                        "detail": f"流程 {f.subject_id} 存在缺步骤提示"
                                  f"（{json_key(f.evidence)}）；缺项按来源核查，"
                                  "不由模型补写业务步骤。"})
    return out, hidden


def json_key(obj) -> str:
    import json as _json

    return _json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _item_json(record: AssetCheckEvidence,
               disposition: CheckDisposition | None,
               excerpt_hidden: bool = False) -> dict:
    disp_json = None
    if disposition is not None:
        valid, reason = disposition_validity(
            disposition, build_basis_from_evidence(record))
        disp_json = {"disposition_id": disposition.disposition_id,
                     "action": disposition.action, "note": disposition.note,
                     "decided_by": disposition.decided_by,
                     "decided_at": disposition.decided_at,
                     "status": disposition.status.value,
                     "basis_keys": sorted(disposition.basis_hashes),
                     "valid": valid, "invalid_reason": reason}
    if excerpt_hidden:
        # OBS-M-022 补强：受限项不出任何来源定位（document/section/locator）——
        # 证据构建会从理解记录回填 source_locator（consistency.py），仅省略
        # source_map 不足以屏蔽定位；这里在响应层明确清空，组件跳转按钮同步禁用。
        source_json = {"document_id": "", "section_id": "", "locator": {}}
    else:
        source_json = {"document_id": record.source_document_id,
                       "section_id": record.source_section_id,
                       "locator": record.source_locator}
    return {"asset_id": record.asset_id,
            "status": record.status.value,
            "status_cn": STATUS_CN[record.status],
            "image_url": (f"/api/assets/{record.asset_id}"
                          if record.asset_sha256 else ""),
            "caption_or_body_excerpt": record.caption_or_body_excerpt,
            # OBS-M-022：摘录因来源章节受限被保守隐藏时如实标注（区别于
            # "文档无原文"，也不泄露受限内容本身）
            "excerpt_hidden": excerpt_hidden,
            "ocr_text": record.ocr_text,
            "vision_description": record.vision_description,
            "uncertainties": record.uncertainties,
            "difference_summary": record.difference_summary,
            "consistency_note": record.consistency_note,
            "finding_ids": record.finding_ids,
            "check_error": record.check_error,
            "adapter": record.adapter,
            "adapter_version": record.adapter_version,
            "prompt_version": record.prompt_version,
            "model_identifier": record.model_identifier,
            "source": source_json,
            "object_refs": record.object_refs,
            "disposition": disp_json}


def _build_view(store, actor, task):
    """公共视图构建：证据记录 + 最新处置映射（GET 与 POST 处置共用）。"""
    understandings = store.understandings_for_task(task.task_id)
    findings = store.findings_for_task(task.task_id)
    visible, denied, hidden_assets = _collect_assets(
        store, actor, task, understandings, findings)
    understandings = [u for u in understandings if u.asset_id not in denied]
    findings = [f for f in findings
                if not (f.subject_type == "asset" and f.subject_id in denied)]
    objects = _scope_objects(store, actor, task)
    source_map, hidden_excerpt_ids = _source_map_for(
        store, actor, task, {a.asset_id for a in visible})
    records = build_asset_check_evidence(
        task.task_id, understandings, findings, visible, objects,
        source_map=source_map)
    latest = latest_disposition_by_subject(
        JsonFileDispositionStore(
            Path(store.settings.data_root) / _DISPOSITIONS_DIR).list(task.task_id))
    return records, latest, hidden_assets, objects, hidden_excerpt_ids


# ---- 路由 ------------------------------------------------------------------


@router.get("/api/tasks/{task_id}/checks")
def task_checks(request: Request, task_id: str):
    store, _, settings = _ctx(request)
    actor = _actor(request)
    task = _task_with_scope(store, task_id)
    records, latest, hidden_assets, _objects, hidden_src = _build_view(
        store, actor, task)
    summary = {s.value: 0 for s in ConsistencyStatus}
    items = []
    for r in records:
        summary[r.status.value] += 1
        items.append(_item_json(r, latest.get(("asset", r.asset_id)),
                                excerpt_hidden=r.asset_id in hidden_src))
    logic, hidden_logic = _logic_findings(store, actor, task)
    return {"task_id": task_id, "summary": summary,
            "hidden_assets": hidden_assets,
            "hidden_logic_findings": hidden_logic,
            "items": items, "logic_findings": logic,
            "note": "机器提示一致不等于人工确认；检查失败不作为通过依据；"
                    "处置与正式批准分开。"}


@router.post("/api/tasks/{task_id}/checks/{subject_type}/{subject_id}/disposition")
def record_asset_disposition(request: Request, task_id: str,
                             subject_type: str, subject_id: str,
                             body: DispositionRequest):
    store, _, settings = _ctx(request)
    actor = _actor(request)
    task = _task_with_scope(store, task_id)
    records, latest, _hidden, _objects, hidden_src = _build_view(store, actor, task)
    record = next((r for r in records
                   if r.subject_type == subject_type and r.asset_id == subject_id),
                  None)
    if record is None:
        raise BrflowError(f"未找到该检查对象：{subject_type}/{subject_id}")
    allowed = ALLOWED_DISPOSITIONS.get(record.status)
    if allowed is None:
        raise BrflowError(
            f"状态“{STATUS_CN[record.status]}”无处置入口"
            "（未检查无从处置；机器提示一致不等于人工确认，人工确认走审核批准）。")
    if body.action not in allowed:
        hint = ("检查失败不得以“保留原文并备注”了事；必须重查、修订后重查或"
                "留待人工确认。" if record.status == ConsistencyStatus.CHECK_FAILED
                else "")
        raise BrflowError(
            f"状态“{STATUS_CN[record.status]}”不允许处置动作 {body.action}。"
            f"{hint}允许：{sorted(allowed)}")
    disposition = record_check_disposition(
        subject_type=subject_type, subject_id=subject_id, status=record.status,
        finding_ids=record.finding_ids, action=body.action, note=body.note,
        decided_by=settings.web_actor, decided_at=_now_iso(),
        basis=build_basis_from_evidence(record))
    JsonFileDispositionStore(
        Path(settings.data_root) / _DISPOSITIONS_DIR).save(task_id, disposition)
    refreshed = next(r for r in records
                     if r.subject_type == subject_type and r.asset_id == subject_id)
    return _item_json(refreshed, disposition,
                      excerpt_hidden=refreshed.asset_id in hidden_src)


def _assert_review_materials_allowed(store, task) -> None:
    """OBS-B-003：复核外发前的资料边界（先于任何客户端调用，拒绝即零外发）。

    判定与 review/publish_gate.py 的本机边界同源，并按 AGENTS §13 收紧：
    - 任务无来源资料清单 / 来源资料不可解析 → 默认拒绝（无放行分支）；
    - 任一资料 data_mode == "authorized_real_local"（已授权本机真实资料，
      processing_boundary=local_only）→ 拒绝（AGENTS §12：仅限本机测试）；
    - 任一资料未标明虚构性（data_mode 为 legacy/无 provenance，含不带
      provenance 的演示载荷）→ 拒绝（AGENTS §13：真实模型模式拒绝未标明
      虚构性的旧资料；内置演示始终走模拟链路不调用模型）；
    - 仅 data_mode == "fictional" 的资料可外发给复核模型。
    """
    if not task.document_ids:
        raise PermissionDeniedError(
            f"任务 {task.task_id} 无来源资料清单，默认拒绝复核外发")
    for doc_id in task.document_ids:
        doc = store.get_document(doc_id)
        if doc is None:
            raise PermissionDeniedError(
                f"来源资料 {doc_id} 不可解析，默认拒绝复核外发")
        mode = ((doc.parse_payload or {}).get("provenance") or {}).get(
            "data_mode", "legacy")
        if mode == "authorized_real_local":
            raise PermissionDeniedError(
                f"资料 {doc.filename}（{doc_id}）为已授权本机真实资料"
                "（data_mode=authorized_real_local，仅限本机测试），"
                "拒绝外发给复核模型")
        if mode != "fictional":
            raise PermissionDeniedError(
                f"资料 {doc.filename}（{doc_id}）未标明虚构性"
                f"（data_mode={mode}），拒绝外发给复核模型；"
                "仅明确声明的虚构资料可外发")


# ---- 可选轻量 review（默认关；客户端未注入时不发任何请求） ------------------


def _review_client(request: Request):
    return getattr(request.app.state, "p2_review_client", None)


@router.get("/api/tasks/{task_id}/review")
def task_review(request: Request, task_id: str):
    store, _, settings = _ctx(request)
    client = _review_client(request)
    if client is None:
        return {"enabled": False, "status": "disabled",
                "note": "轻量 review 默认关闭；由服务端显式注入复核客户端并"
                        "声明模型标识后可用（默认关，不发任何外部请求）。"}
    task = _task_with_scope(store, task_id)
    report = JsonReviewReportStore(
        Path(settings.data_root) / _REVIEWS_DIR).load(task_id)
    if report is None:
        return {"enabled": True, "status": "not_run", "report": None,
                "stale": None, "stale_reason": None}
    stale, reason = review_report_staleness(
        report, _scope_objects(store, _actor(request), task))
    return {"enabled": True, "status": report.status,
            "report": report.model_dump(), "stale": stale,
            "stale_reason": reason}


@router.post("/api/tasks/{task_id}/review/run")
def run_task_review(request: Request, task_id: str):
    store, _, settings = _ctx(request)
    client = _review_client(request)
    if client is None:
        return {"enabled": False, "status": "disabled",
                "note": "轻量 review 默认关闭，未执行任何调用。"}
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    # OBS-B-003：资料边界先于 scope 检查与任何客户端调用（拒绝即零外发）
    _assert_review_materials_allowed(store, task)
    _task_with_scope(store, task_id)
    objects = _scope_objects(store, _actor(request), task)
    model_id = (getattr(request.app.state, "p2_review_model", None)
                or getattr(client, "model_identifier", None))
    # OBS-B-009：启用必须显式声明模型标识；未声明在调用客户端之前拒绝
    # （此处为唯一调用点，拒绝即外发次数为零），不使用占位字符串绕过校验。
    if not (isinstance(model_id, str) and model_id.strip()):
        raise BrflowError(
            "轻量 review 已注入复核客户端，但未显式声明模型标识"
            "（应配置 app.state.p2_review_model，或由客户端声明 "
            "model_identifier）；拒绝执行，未产生任何模型调用。")
    config = ReviewConfig(enabled=True, model_identifier=model_id.strip())
    report = run_review(task_id, objects, client, config, now=_now_iso())
    JsonReviewReportStore(
        Path(settings.data_root) / _REVIEWS_DIR).save(task_id, report)
    return {"enabled": True, **report.model_dump()}
