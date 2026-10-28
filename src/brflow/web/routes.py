"""工作台 API 路由（W4）：全部走 service 层，sync def（线程池执行，SQLite 阻塞友好）。

身份边界：写操作与可见性判定恒以受控配置操作者（settings.web_actor）执行；
请求不携带身份，客户端身份头一律忽略（默认拒绝的落点是服务端配置，不是请求声明）。
"""
from pathlib import Path

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from ..auth.service import can_see, require_role, ensure_visible
from ..errors import (ArtifactError, BrflowError,
                      ExportInconsistentError, PermissionDeniedError)
from ..export.docx import export_organized_docx
from ..hashing import sha256_hex
from ..models.enums import ObjectType, Role, TaskStatus
from ..models.tasks import BuildTask
from ..pipeline.ingest import register_document
from ..pipeline.runner import run_task
from ..review.workbench import (apply_object_edit, merge_objects,
                                reorder_flow_steps, split_object)
from ..storage import ids
from .schemas import (CreateTaskRequest, EditRequest, MergeRequest,
                      ReorderRequest, SplitRequest)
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
    return {
        "task_id": task.task_id, "status": task.status.value,
        "created_by": task.created_by, "document_ids": task.document_ids,
        "stage": cp.stage if cp else None,
        "checkpoint_items": [{"key": i.key, "status": i.status}
                             for i in (cp.items if cp else [])],
        "failure_reason": _failure_reason(store, task),
        "running": running, "interrupted": interrupted,
        "status_note": ("中断（服务上次运行未完成），可点击继续" if interrupted else ""),
        "simulated": _task_simulated(store, task),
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
            "vision": "模拟（无真实视觉模型调用，描述为占位）",
            "text": "确定性规则划分（无模型调用）",
        },
        "operator": settings.web_actor,
        "fictional_declaration_required": True,
        "unsupported_note": "PDF/扫描件暂不支持（将在实测能力确认后提供）",
        "demo": {"enabled": True,
                 "note": "演示模式使用内置模拟载荷，独立入口并显著标记，不冒充真实处理"},
    }


# ---- 上传 / 文档 --------------------------------------------------------


@router.post("/api/uploads")
def upload(request: Request, file: UploadFile, fictional: str = Form("false")):
    store, _, settings, _ = _ctx(request)
    if fictional.strip().lower() not in ("true", "1", "yes"):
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
    digest = sha256_hex(data)
    saved = uploads_dir / f"upload_{digest[:12]}_{filename}"
    saved.write_bytes(data)
    try:
        doc_id = register_document(store, settings, saved, fictional=True)
    except (BrflowError, ArtifactError):
        saved.unlink(missing_ok=True)  # 拒绝的文件不留在 uploads（登记失败无半批产物）
        raise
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


@router.get("/api/tasks/{task_id}/result")
def task_result(request: Request, task_id: str):
    store, _, _, _ = _ctx(request)
    actor = _actor(request)
    task = _task_or_404(store, task_id)
    scope = task.scope or {}
    if not scope.get("object_versions"):
        raise BrflowError("任务尚无处理结果：请先运行任务，再打开对照检查。")

    assets_by_name = {Path(a.rel_path).name: a for a in store.list_assets()}
    documents = []
    any_simulated = False
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is None:
            continue
        any_simulated = any_simulated or bool(d.simulated)
        payload = d.parse_payload or {}
        sections = [{"id": s.get("id"), "heading": s.get("heading", ""),
                     "level": s.get("level", 0), "text": s.get("text", "")}
                    for s in payload.get("sections", [])]
        images = []
        for img in payload.get("images", []):
            asset = assets_by_name.get(Path(img.get("asset_ref", "")).name)
            if asset is None or not can_see(actor, asset.access_labels):
                continue  # 默认拒绝：不可见资产不出现内容与 URL
            images.append({"asset_id": asset.asset_id,
                           "asset_ref": img.get("asset_ref"),
                           "section_id": img.get("section_id"),
                           "url": f"/api/assets/{asset.asset_id}"})
        documents.append({"doc_id": d.doc_id, "filename": d.filename,
                          "simulated": bool(d.simulated),
                          "sections": sections, "images": images})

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

    flows = {}
    for fid, fv in (scope.get("relations") or {}).items():
        rels = sorted(store.get_flow_relations(fid, fv), key=lambda r: r.position)
        flows[fid] = {"version": fv, "steps": [
            {"step_object_id": r.step_object_id, "step_version": r.step_version,
             "position": r.position, "conditions": r.conditions} for r in rels]}

    findings = [{"id": f.finding_id, "kind": f.kind.value,
                 "severity": f.severity.value, "subject_id": f.subject_id,
                 "subject_version": f.subject_version,
                 "evidence": f.evidence, "resolution": f.resolution}
                for f in store.findings_for_task(task_id)]
    return {"task_id": task_id, "status": task.status.value,
            "simulated": any_simulated, "documents": documents,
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
    run_task(store, store.engine, task_id, actor)  # 模拟链路同步执行（快，且可确定性断言）
    return {"task_id": task_id, "simulated": True,
            "notice": ("演示模式：内置模拟载荷与模拟视觉理解（SIMULATED），"
                       "仅用于界面功能演示，不代表真实处理能力")}
