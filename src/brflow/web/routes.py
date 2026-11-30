"""工作台 API 路由（W4）：全部走 service 层，sync def（线程池执行，SQLite 阻塞友好）。

身份边界：写操作与可见性判定恒以受控配置操作者（settings.web_actor）执行；
请求不携带身份，客户端身份头一律忽略（默认拒绝的落点是服务端配置，不是请求声明）。
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError

from ..auth.service import can_see, require_role, ensure_visible
from ..errors import (ArtifactError, BrflowError,
                      ExportInconsistentError, PermissionDeniedError)
from ..review.findings_acl import participant_labels
from ..export.docx import export_organized_docx
from ..export.knowledge_markdown import (markdown_export_payload,
                                         write_knowledge_markdown)
from ..hashing import sha256_hex
from ..integration.publish_entry import assemble_compile_inputs
from ..knowledge.contracts import compile_bundle
from ..models.enums import ObjectType, Role, TaskStatus
from ..models.tasks import BuildTask
from ..pipeline.ingest import (WORKBENCH_IMAGE_MAX_PER_BYTES, document_asset_bindings,
                               register_document)
from ..pipeline.runner import DEFAULT_ADAPTERS, run_task
from ..review.workbench import (apply_object_edit, apply_object_edit_with_images,
                                merge_objects, reorder_flow_steps, split_object)
from ..storage import ids
from .schemas import (CreateTaskRequest, EditRequest, EditWithImagesRequest,
                      MergeRequest, ReorderRequest, SplitRequest)
from .tasks import TaskManager

router = APIRouter()

_DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_ALLOWED_SUFFIXES = {".docx", ".json"}


def _ctx(request: Request):
    return (request.app.state.store, request.app.state.registry,
            request.app.state.settings, request.app.state.manager)


def _actor(request: Request):
    _, registry, settings, _ = _ctx(request)
    return registry.actor(settings.web_actor)  # UnknownIdentityError → 403


def _task_or_404(store, task_id: str) -> BuildTask:
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    return task


def _failure_reason(store, task: BuildTask) -> str | None:
    if task.status != TaskStatus.FAILED:
        return None
    for ev in store.events_for_task(task.task_id, action="task_transition", limit=10):
        details = ev.get("details") or {}
        if details.get("to") == "failed" and details.get("note"):
            return str(details["note"])
    return None


def _enrich(store, manager: TaskManager, task: BuildTask) -> dict:
    running = manager.running(task.task_id)
    interrupted = task.status == TaskStatus.PROCESSING and not running
    cp = task.checkpoint
    stage = cp.stage if cp else None
    if task.status == TaskStatus.FAILED:
        calls = store.list_adapter_calls(task.task_id)
        if calls:
            stage = calls[-1].stage
    files = [d.filename for d in (store.get_document(did) for did in task.document_ids) if d]
    return {
        "task_id": task.task_id, "status": task.status.value,
        "created_by": task.created_by, "document_ids": task.document_ids,
        "stage": stage,
        "checkpoint_items": [{"key": i.key, "status": i.status}
                             for i in (cp.items if cp else [])],
        "failure_reason": _failure_reason(store, task),
        "running": running, "interrupted": interrupted,
        "status_note": ("中断（服务上次运行未完成），可点击继续" if interrupted else ""),
        "simulated": _task_simulated(store, task),
        "source_filenames": files,
    }


def _task_simulated(store, task: BuildTask) -> bool:
    flags = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is not None:
            flags.append(bool(d.simulated))
    return all(flags) if flags else False


# ---- 能力说明与健康检查 -------------------------------------------------


@router.get("/api/health")
def health():
    return {"status": "ok"}


@router.get("/api/capabilities")
def capabilities(request: Request):
    _, _, settings, _ = _ctx(request)
    return {
        "formats": [
            {"suffix": ".docx", "label": "Word 文档（真实解析：本地确定性库解析）"},
            {"suffix": ".json", "label": "演示载荷 JSON（模拟数据）"},
        ],
        "max_upload_mb": settings.upload_max_mb,
        "processing": {
            "parse": "真实（本地确定性解析，无模型调用）",
            "vision": (f"真实模型调用：{settings.qwen_vision_model}" if settings.model_mode == "qwen"
                       else "模拟（无真实视觉模型调用，描述为占位）"),
            "text": (f"真实模型整理：{settings.qwen_text_model}" if settings.model_mode == "qwen"
                     else "确定性规则划分（无模型调用）"),
        },
        "operator": settings.web_actor,
        "fictional_declaration_required": not settings.allow_real_local_test,
        "data_declaration_required": True,
        "real_local_test_enabled": settings.allow_real_local_test,
        "model_mode": settings.model_mode,
        "model_endpoint": settings.qwen_base_url if settings.model_mode == "qwen" else None,
        "storage": {"retention": "保留原始 Word 与已提取图片，暂无自动到期清理",
                    "upload_copy": "导入结束后清理上传临时副本"},
        "unsupported_note": "PDF/扫描件暂不支持（将在实测能力确认后提供）",
        "demo": {"enabled": True,
                 "note": "演示模式使用内置模拟载荷，独立入口并显著标记，不冒充真实处理"},
    }


# ---- 上传 / 文档 --------------------------------------------------------


@router.post("/api/uploads")
def upload(request: Request, file: UploadFile, fictional: str = Form("false"),
           authorized_real: str = Form("false")):
    store, _, settings, _ = _ctx(request)
    is_fictional = fictional.strip().lower() in ("true", "1", "yes")
    is_real = authorized_real.strip().lower() in ("true", "1", "yes")
    if is_fictional and is_real:
        raise BrflowError("不能同时声明虚构资料和已授权真实资料。")
    if is_real:
        if not settings.allow_real_local_test:
            raise BrflowError("服务端尚未开启真实资料本机测试模式。")
        actor = _actor(request)
        require_role(actor, Role.ADMIN, Role.REVIEWER)
        ensure_visible(actor, ["general"], "真实资料测试库")
    if not is_fictional and not is_real:
        raise BrflowError(
            "上传需要勾选虚构声明：本系统只接收虚构/测试资料，"
            "真实业务资料在授权确认前不得入库。")
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        raise BrflowError("PDF/扫描件暂不支持：当前仅支持 .docx 与演示载荷 .json"
                          "（PDF 支持将在实测能力确认后提供）")
    if suffix not in _ALLOWED_SUFFIXES:
        raise BrflowError(
            f"不支持的资料格式：{filename}（当前支持 .docx 与 .json；"
            "PDF/扫描件暂不支持）")
    if is_real and suffix != ".docx":
        raise BrflowError("真实资料本机测试仅支持 .docx；JSON 属虚构演示入口。")
    max_bytes = settings.upload_max_mb * 1024 * 1024
    data = file.file.read(max_bytes + 1)
    if len(data) > max_bytes:
        from fastapi import HTTPException

        raise HTTPException(status_code=413, detail=(
            f"上传文件超过大小限制（{settings.upload_max_mb} MB）：{filename}"))
    if not data:
        raise BrflowError(f"上传文件为空：{filename}")
    uploads_dir = settings.data_root / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    # 每次上传独立临时目录，避免并发覆盖；成功/失败均清理暂存原件。
    # 长期原件由 ingest 登记到 assets，source_label 指向该持久副本。
    with TemporaryDirectory(prefix="upload_", dir=uploads_dir) as temp_dir:
        saved = Path(temp_dir) / filename
        saved.write_bytes(data)
        doc_id = register_document(store, settings, saved, fictional=is_fictional,
                                   authorized_real=is_real)
    doc = store.get_document(doc_id)
    return {"doc_id": doc_id, "filename": filename, "format": doc.format,
            "simulated": bool(doc.simulated)}


@router.get("/api/documents")
def list_documents(request: Request):
    store, _, _, _ = _ctx(request)
    return {"documents": [{"doc_id": d.doc_id, "filename": d.filename,
                           "format": d.format, "simulated": bool(d.simulated)}
                          for d in store.list_documents()]}


# ---- 任务 --------------------------------------------------------------


@router.post("/api/tasks")
def create_task(request: Request, body: CreateTaskRequest):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    for doc_id in body.doc_ids:
        if store.get_document(doc_id) is None:
            raise BrflowError(f"资料不存在：{doc_id}")
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by=actor.user_id,
                                document_ids=list(body.doc_ids)))
    return {"task_id": task_id, "status": TaskStatus.NEW.value}


@router.get("/api/tasks")
def list_tasks(request: Request):
    store, _, _, manager = _ctx(request)
    return {"tasks": [_enrich(store, manager, t) for t in store.list_tasks()]}


@router.get("/api/tasks/{task_id}")
def task_detail(request: Request, task_id: str):
    store, _, _, manager = _ctx(request)
    return _enrich(store, manager, _task_or_404(store, task_id))


def _run_or_continue(request: Request, task_id: str) -> JSONResponse:
    store, _, settings, manager = _ctx(request)
    registry_actor = _actor(request)  # 操作者未配置 → 403（不启动线程）
    task = _task_or_404(store, task_id)
    if task.status not in (TaskStatus.NEW, TaskStatus.FAILED, TaskStatus.PROCESSING):
        raise BrflowError(
            f"任务当前状态为 {task.status.value}，不允许启动/继续"
            "（已完成处理的任务请重建任务以重新处理）")
    _ = registry_actor
    manager.start(task_id)
    return JSONResponse({"task_id": task_id, "status": "running"}, status_code=202)


@router.post("/api/tasks/{task_id}/run")
def run_task_api(request: Request, task_id: str):
    return _run_or_continue(request, task_id)


@router.post("/api/tasks/{task_id}/continue")
def continue_task_api(request: Request, task_id: str):
    """显式续跑：中断遗留任务由用户点击继续（服务不自动接管）。"""
    return _run_or_continue(request, task_id)


# ---- 对照检查（结果视图 + 整理编辑） -------------------------------------


def _collect_object_hints(store, task_id: str, actor) -> dict:
    """A 交付的 object_hints 映射（防御式接线，冻结契约 §1）：模块缺失、签名
    异常或运行异常一律返回 {}（各对象 hints=[]）——信号缺失不冒充、异常不
    阻断结果读取。函数内延迟导入：A 的交付文件就位后即时生效，无需重启。"""
    try:
        from .object_hints import collect_object_hints
    except Exception:
        return {}
    try:
        result = collect_object_hints(store, task_id, actor)
    except Exception:
        return {}
    return result if isinstance(result, dict) else {}


def _sanitize_hints(raw) -> list[dict]:
    """hints 条目形状守卫：非列表/非对象/缺 code 或 message 的条目丢弃，
    合法条目原样透传（B 按 message 原文渲染，code 词表开放扩展）。"""
    if not isinstance(raw, list):
        return []
    return [h for h in raw if isinstance(h, dict)
            and isinstance(h.get("code"), str)
            and isinstance(h.get("message"), str)]


@router.get("/api/tasks/{task_id}/result")
def task_result(request: Request, task_id: str):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    task = _task_or_404(store, task_id)
    scope = task.scope or {}
    if not scope.get("object_versions"):
        raise BrflowError("任务尚无处理结果：请先运行任务，再打开对照检查。")

    documents = []
    understandings = store.understandings_for_task(task_id)
    any_simulated = False
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is None:
            continue
        any_simulated = any_simulated or bool(d.simulated)
        payload = d.parse_payload or {}
        bindings = document_asset_bindings(store, d)
        # 原文区域按实际来源权限映射过滤（OBS-M-012 补充）：section 的可见性
        # 由引用它的对象（source.section_id → parse 期权限标签）决定——任一
        # 引用对象不可见或标签缺失/畸形 → 整节保守隐藏（默认拒绝：无法可靠
        # 分离的来源区域不对部分权限者放行，不从模型输出猜原文授权）。
        sec_refs: dict[str, list] = {}
        for obj_meta in payload.get("proposed_objects") or []:
            sid = (obj_meta.get("source") or {}).get("section_id")
            if sid:
                sec_refs.setdefault(sid, []).append(obj_meta.get("access_labels"))

        def _section_visible(sid) -> bool:
            # OBS-M-012（含补充②）：来源章节可见性判据——由引用它的对象决定，
            # 任一引用对象不可见或标签缺失/畸形 → 整节保守隐藏（默认拒绝）。
            # sections 与 boundary_warnings 共用本判据（补充②：警告携带步骤
            # 标题、标题路径与嵌入章节标题的说明，受限文字不得从警告通道返回）。
            ref_labels = sec_refs.get(sid)
            return bool(ref_labels) and all(
                isinstance(lbls, list) and lbls
                and can_see(actor, list(lbls)) for lbls in ref_labels)

        sections = [s for s in payload.get("sections", [])
                    if isinstance(s, dict) and _section_visible(s.get("id"))]
        sections = [{"id": s.get("id"), "heading": s.get("heading", ""),
                     "level": s.get("level", 0), "text": s.get("text", "")}
                    for s in sections]
        images = []
        for img in payload.get("images", []):
            asset = store.get_asset(bindings.get(img.get("asset_ref", ""), ""))
            if asset is None or not can_see(actor, asset.access_labels):
                continue  # 默认拒绝：不可见资产不出现内容与 URL
            understanding = next((u for u in reversed(understandings) if u.asset_id == asset.asset_id
                and u.context_ref.get("document_id", d.doc_id) == d.doc_id), None)
            images.append({"asset_id": asset.asset_id,
                           "asset_ref": img.get("asset_ref"),
                           "section_id": img.get("section_id"),
                           "url": f"/api/assets/{asset.asset_id}",
                           "description": understanding.description if understanding else "",
                           "ocr_text": understanding.ocr_text if understanding else None,
                           "uncertainties": understanding.context_ref.get("uncertainties", []) if understanding else []})
        documents.append({"doc_id": d.doc_id, "filename": d.filename,
                          "data_mode": (payload.get("provenance") or {}).get("data_mode", "legacy"),
                          "simulated": bool(d.simulated),
                          "sections": sections, "images": images,
                          # A 交付的确定性主题边界警告（标题/编号元数据，随任务可见）：
                          # M 接线项（A.md §6.1），检查阶段直接可见，人工拆分仍是最终关口。
                          # OBS-M-012 补充②：警告含步骤标题、标题路径与嵌入章节标题的
                          # 说明，按与 sections 同一来源权限判据过滤；来源无法解析
                          # （无引用对象）或条目畸形 → 保守隐藏，公开警告保留。
                          "boundary_warnings": [
                              w for w in (payload.get("boundary_warnings") or [])
                              if isinstance(w, dict)
                              and _section_visible(w.get("section_id"))]})

    objects, hidden, missing = [], [], []
    for oid, ver in scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj is None:
            missing.append(f"{oid} v{ver}")
            continue
        if not can_see(actor, obj.access_labels):
            hidden.append(oid)  # 仅记录存在，不呈现内容（默认拒绝）
            continue
        image_refs = []
        for aid in obj.image_refs:
            asset = store.get_asset(aid)
            if asset is not None and can_see(actor, asset.access_labels):
                image_refs.append({"asset_id": aid,
                                   "url": f"/api/assets/{aid}"})
        objects.append({
            "object_id": oid, "version": ver, "otype": obj.otype.value,
            "title": obj.title, "body": obj.body,
            "applicability": obj.applicability,
            "review_state": obj.review_state.value,
            "image_refs": image_refs,
            "source_refs": [{"document_id": s.document_id,
                             "locator": s.locator} for s in obj.source_refs]})

    # 冻结契约 §1：objects[].hints（A 的疑点映射；防御式，无信号/旧任务 → []）
    hints_map = _collect_object_hints(store, task_id, actor)
    for obj in objects:
        obj["hints"] = _sanitize_hints(hints_map.get(obj["object_id"], []))

    # 冻结契约 §1：任务级图片候选——文档图片（按载荷序）→ scope 对象引用 →
    # 上传台账；按 asset_id 去重，逐项 can_see（默认拒绝），有理解时带 description。
    und_desc: dict[str, str] = {}
    for u in reversed(understandings):
        if u.description:
            und_desc.setdefault(u.asset_id, u.description)
    available: dict[str, dict] = {}
    for doc in documents:
        for img in doc["images"]:
            available.setdefault(img["asset_id"],
                                 {"asset_id": img["asset_id"], "url": img["url"],
                                  **({"description": img["description"]}
                                     if img.get("description") else {})})
    for obj in objects:
        for ref in obj["image_refs"]:
            available.setdefault(ref["asset_id"], {"asset_id": ref["asset_id"],
                                                   "url": ref["url"]})
    for aid in (scope.get("task_assets") or []):
        if not isinstance(aid, str) or aid in available:
            continue
        asset = store.get_asset(aid)
        if asset is None or not can_see(actor, asset.access_labels):
            continue  # 默认拒绝：台账内不可见资产不进候选
        item = {"asset_id": aid, "url": f"/api/assets/{aid}"}
        if aid in und_desc:
            item["description"] = und_desc[aid]
        available[aid] = item
    available_images = list(available.values())

    # 流程关系按可见性过滤（OBS-M-012）：流程对象不可见 → 占位（存在透明、
    # 关系与条件不出现，与 hidden_object_ids 同口径）；受限步骤 → 该条关系
    # 整体不出现（step_object_id 属受限关联标识，条件随关系一并隐藏）。
    # 逐对象复用 can_see 单资源校验，不另建权限体系。
    flows = {}
    for fid, fv in (scope.get("relations") or {}).items():
        flow_obj = store.get_object(fid, fv)
        if flow_obj is None or not can_see(actor, flow_obj.access_labels):
            flows[fid] = {"version": fv, "hidden": True, "steps": []}
            continue
        rels = sorted(store.get_flow_relations(fid, fv), key=lambda r: r.position)
        steps = []
        for r in rels:
            step = store.get_object(r.step_object_id, r.step_version)
            if step is None or not can_see(actor, step.access_labels):
                continue  # 默认拒绝：受限步骤的关系与条件整体缺席
            steps.append({"step_object_id": r.step_object_id,
                          "step_version": r.step_version,
                          "position": r.position, "conditions": r.conditions})
        flows[fid] = {"version": fv, "steps": steps}

    # Findings 按参与资源 ACL 过滤（OBS-M-012）：与 export.report 同口径
    # （P1 PR-2，2026-10-28 用户确认）——计数与类型透明，主体标识与证据按
    # participant_labels 逐参与资源校验，不可见 → 占位（默认拒绝纪律）。
    findings = []
    for f in store.findings_for_task(task_id):
        base = {"id": f.finding_id, "kind": f.kind.value,
                "severity": f.severity.value, "subject_type": f.subject_type,
                "resolution": f.resolution}
        labels = participant_labels(store, f)
        if labels is not None and all(can_see(actor, list(ls)) for ls in labels):
            findings.append({**base, "subject_id": f.subject_id,
                             "subject_version": f.subject_version,
                             "evidence": f.evidence})
        else:
            findings.append({**base, "subject_id": None, "subject_version": None,
                             "subject_note": "涉及不可见资源，已过滤",
                             "evidence": {"note": "证据已按权限过滤"}})
    return {"task_id": task_id, "status": task.status.value,
            "processing_snapshot": (task.config_snapshot or {}).get("adapters", {}),
            "simulated": any_simulated, "documents": documents,
            "available_images": available_images,
            "objects": objects, "flows": flows, "findings": findings,
            "hidden_object_ids": hidden, "missing_object_refs": missing}


@router.get("/api/assets/{asset_id}")
def get_asset(request: Request, asset_id: str):
    store, _, settings, _ = _ctx(request)
    actor = _actor(request)
    asset = store.get_asset(asset_id)
    if asset is None:
        raise BrflowError(f"资产不存在：{asset_id}")
    path = Path(asset.rel_path)
    if not path.resolve().is_relative_to(Path(settings.assets_dir).resolve()):
        raise BrflowError(f"资产 {asset_id} 登记路径越界，拒绝读取")
    ensure_visible(actor, asset.access_labels, f"资产 {asset_id}")
    return FileResponse(path, filename=path.name)


@router.patch("/api/tasks/{task_id}/objects/{obj_id}")
def edit_object(request: Request, task_id: str, obj_id: str, body: EditRequest):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    kwargs = {}
    for name in ("title", "body", "image_refs", "applicability"):
        value = getattr(body, name)
        if value is not None:
            kwargs[name] = value
    version = apply_object_edit(store, store.engine, actor, task_id, obj_id,
                                body.base_version, reason=body.reason, **kwargs)
    return {"object_id": obj_id, "version": version.version,
            "title": version.title, "review_state": version.review_state.value}


@router.post("/api/tasks/{task_id}/objects/{obj_id}/edit-with-images")
def edit_object_with_images(request: Request, task_id: str, obj_id: str,
                            edit: str | None = Form(default=None),
                            files: list[UploadFile] = File(default=None)):
    """保存含新上传图片的 Object（冻结契约 §3）：multipart ``edit``=JSON +
    ``files``=图片数组（顺序即 upload_index）。文字、新图、顺序一次原子保存；
    任一校验失败整体不生效。响应与 PATCH 完全一致。上传硬上限：仅 PNG/JPEG
    （魔数）、单张 ≤10MB、单请求合计 ≤20MB。"""
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    if edit is None:
        raise BrflowError("缺少 edit 表单字段（JSON 字符串：base_version 与变更维度）。")
    try:
        body = EditWithImagesRequest.model_validate_json(edit)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise BrflowError(f"edit 载荷不合法（{loc}: {first.get('msg')}）") from exc
    uploads = []
    for f in (files or []):
        # 读侧按单张上限截断：超限文件不必完整读入（魔数/大小校验在 prepare）
        uploads.append((f.filename or "",
                        f.file.read(WORKBENCH_IMAGE_MAX_PER_BYTES + 1)))
    version = apply_object_edit_with_images(
        store, store.engine, actor, task_id, obj_id, body.base_version,
        title=body.title, body=body.body,
        applicability=body.applicability,
        images=[s.model_dump() for s in body.images] if body.images is not None else None,
        reason=body.reason, uploads=uploads)
    return {"object_id": obj_id, "version": version.version,
            "title": version.title, "review_state": version.review_state.value}


@router.post("/api/tasks/{task_id}/objects/{obj_id}/split")
def split_object_api(request: Request, task_id: str, obj_id: str,
                     body: SplitRequest):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    head, tail = split_object(store, store.engine, actor, task_id, obj_id,
                              body.base_version, head_title=body.head_title,
                              tail_title=body.tail_title,
                              body_head=body.body_head, body_tail=body.body_tail,
                              head_image_refs=body.head_image_refs)
    return {"head": {"object_id": head.object_id, "version": head.version,
                     "title": head.title},
            "tail": {"object_id": tail.object_id, "version": tail.version,
                     "title": tail.title}}


@router.post("/api/tasks/{task_id}/objects/merge")
def merge_objects_api(request: Request, task_id: str, body: MergeRequest):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    version = merge_objects(store, store.engine, actor, task_id,
                            (body.first.object_id, body.first.version),
                            (body.second.object_id, body.second.version),
                            title=body.title)
    return {"object_id": version.object_id, "version": version.version,
            "title": version.title}


@router.post("/api/tasks/{task_id}/flows/{flow_id}/reorder")
def reorder_flow_api(request: Request, task_id: str, flow_id: str,
                     body: ReorderRequest):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    version = reorder_flow_steps(store, store.engine, actor, task_id, flow_id,
                                 body.base_version, body.step_object_ids)
    return {"flow_id": flow_id, "version": version.version,
            "review_state": version.review_state.value}


# ---- 整理文档导出 / 下载 ------------------------------------------------


@router.post("/api/tasks/{task_id}/export-docx")
def export_docx_api(request: Request, task_id: str):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    snap = export_organized_docx(store, store.engine, actor, task_id)
    manifest = snap.get("manifest") or {}
    return {"snapshot_id": snap["id"], "filename": manifest.get("filename", "整理文档.docx"),
            "status": snap["artifact_status"], "ts": snap["ts"],
            "download_url": f"/api/exports/{snap['id']}/download"}


@router.get("/api/tasks/{task_id}/exports")
def exports_list(request: Request, task_id: str):
    store, _, _, _ = _ctx(request)
    _task_or_404(store, task_id)
    out = []
    for s in store.snapshots_for_task(task_id, "docx"):
        manifest = s.get("manifest") or {}
        out.append({"snapshot_id": s["id"], "ts": s["ts"],
                    "status": s["artifact_status"],
                    "filename": manifest.get("filename", "整理文档.docx"),
                    "business_hash": s["business_hash"]})
    return {"exports": out}


@router.get("/api/exports/{snapshot_id}/download")
def download_export(request: Request, snapshot_id: str):
    store, _, settings, _ = _ctx(request)
    actor = _actor(request)
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    snap = store.get_snapshot(snapshot_id)
    if snap is None or snap["kind"] != "docx":
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"整理文档导出记录不存在：{snapshot_id}")
    if snap["artifact_status"] != "ready":
        raise ExportInconsistentError(
            f"导出尚未完成（当前状态：{snap['artifact_status']}），文件不可下载")
    # 快照内容可见性（OBS-M-016）：按 manifest.scope 绑定的**历史**对象版本
    # 及其图片核验当前操作者可见性——不能以任务当前 scope 替代历史文件内容，
    # 也不能只检查生成者身份；scope 缺失/畸形/对象缺失 → 默认拒绝。
    scope_snap = (snap.get("manifest") or {}).get("scope") or {}
    obj_versions = scope_snap.get("object_versions")
    if not isinstance(obj_versions, dict) or not obj_versions:
        raise BrflowError(f"导出快照 scope 缺失或畸形，拒绝下载：{snapshot_id}")
    for oid, ver in obj_versions.items():
        obj = store.get_object(oid, ver)
        if obj is None or not can_see(actor, obj.access_labels):
            raise PermissionDeniedError(
                f"导出内容包含当前操作者不可见的对象（{oid} v{ver}），拒绝下载")
        for aid in obj.image_refs:
            asset = store.get_asset(aid)
            if asset is None or not can_see(actor, asset.access_labels):
                raise PermissionDeniedError(
                    f"导出内容包含当前操作者不可见的图片（{aid}），拒绝下载")
    root = snap["artifact_root"] or ""
    if (not root or Path(root).name != root or root in (".", "..")):
        raise BrflowError(f"导出目录标识非法（拒绝路径穿越）：{root!r}")
    exports_dir = Path(settings.exports_dir).resolve()
    manifest = snap.get("manifest") or {}
    filename = manifest.get("filename") or "整理文档.docx"
    final = exports_dir / root / filename
    if not final.resolve().is_relative_to(exports_dir) or not final.is_file():
        raise BrflowError(f"导出文件缺失：{snapshot_id}（请重新导出）")
    return FileResponse(final, filename=filename, media_type=_DOCX_MEDIA)


# ---- 统一知识 MD 下载（免批准交付通道；非发布、非正式审核） --------------


def _ensure_scope_visible(store, actor, task_id: str,
                          scope_versions: dict) -> None:
    """任务 scope 对象+图片逐项可见性（与导出快照下载同一 OBS-M-016 口径：
    can_see 单资源校验）。默认拒绝：对象/图片缺失或不可见一律拒绝，不存在
    放行分支；错误指名资源，不泄露本机路径。"""
    for oid, ver in scope_versions.items():
        obj = store.get_object(oid, ver)
        if obj is None:
            raise BrflowError(
                f"任务 {task_id} 的 scope 引用缺失对象（{oid} v{ver}），"
                "拒绝生成统一知识 MD")
        if not can_see(actor, obj.access_labels):
            raise PermissionDeniedError(
                f"知识内容包含当前操作者不可见的对象（{oid} v{ver}），拒绝下载")
        for aid in obj.image_refs:
            asset = store.get_asset(aid)
            if asset is None:
                raise BrflowError(
                    f"任务 {task_id} 的对象 {oid} v{ver} 引用缺失图片（{aid}），"
                    "拒绝生成统一知识 MD")
            if not can_see(actor, asset.access_labels):
                raise PermissionDeniedError(
                    f"知识内容包含当前操作者不可见的图片（{aid}），拒绝下载")


@router.get("/api/tasks/{task_id}/knowledge.md")
def download_knowledge_md(request: Request, task_id: str):
    """统一知识 MD 下载（免批准交付通道）：可读正文 + 唯一规范 JSON 块，
    同快照派生；pending_review 与 approved 任务均可下载。

    边界：恒走交付路径（require_approvals=False → approval_coverage 恒为
    "partial"，即使任务已批准——交付物不作发布输入，verify_apply_inputs 在
    契约层显式拒绝）；不产生批准记录、不推进审核状态、不改写历史对象；经
    write_knowledge_markdown 落导出快照（publish=False 审计）后返回字节。

    冻结契约 §4（2026-11-10）：新下载**不附带**旧人工处置注记（与对照检查
    通道解耦；一致性状态警示仍由 bundle 如实携带）；历史导出快照保留不动；
    内容恒为任务**当前已保存** scope 版本（保存成功立即下载=刚保存版本）。
    """
    store, _registry, settings, _manager = _ctx(request)
    actor = _actor(request)
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    task = _task_or_404(store, task_id)
    scope_versions = (task.scope or {}).get("object_versions") or {}
    if not scope_versions:
        raise BrflowError(f"任务 {task_id} 尚无处理结果，无可下载的知识内容。")
    _ensure_scope_visible(store, actor, task_id, scope_versions)
    bundle = compile_bundle(assemble_compile_inputs(
        store, settings, task_id, actor=actor.user_id, require_approvals=False))
    write_knowledge_markdown(store, store.engine, bundle, actor.user_id,
                             task_id=task_id)
    payload, _manifest = markdown_export_payload(bundle)
    return Response(
        content=payload,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="knowledge-{task_id}.md"'},
    )


# ---- 演示模式 -----------------------------------------------------------


@router.post("/api/demo/task")
def demo_task(request: Request):
    store, _, settings, _ = _ctx(request)
    actor = _actor(request)
    payload = Path(__file__).resolve().parent / "demo" / "parse_result_manual.json"
    if not payload.is_file():
        raise BrflowError("演示载荷缺失：安装包数据不完整，请重新安装 brflow")
    doc_id = register_document(store, settings, payload)  # simulated=true 门禁在载荷内
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by=actor.user_id, document_ids=[doc_id]))
    run_task(store, store.engine, task_id, actor, adapters=DEFAULT_ADAPTERS)  # 演示永远不发模型请求
    return {"task_id": task_id, "simulated": True,
            "notice": ("演示模式：内置模拟载荷与模拟视觉理解（SIMULATED），"
                       "仅用于界面功能演示，不代表真实处理能力")}
