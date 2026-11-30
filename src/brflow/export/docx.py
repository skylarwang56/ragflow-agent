"""整理文档 DOCX 导出（W3；用户启动 Prompt §三3/§四——新文档通道）。

与旧通道的边界（§四）：
- 本通道面向最终用户"下载整理文档"：**不要求批准记录**，不推进任务状态机，
  不伪造批准/审核记录；旧 package 通道（批准门槛、exported 推进）语义不变；
- 校验：对象/版本存在性、资源可见性（默认拒绝）、图片资产登记+落盘+哈希一致、
  流程闭包（流程锁定引用必须在结果范围内）——任一不满足聚合拒绝（指名道姓），
  不产出部分有效的文档；
- 绑定：快照 manifest 记录导出时点的 scope（对象版本 + 流程关系版本）与来源
  文档清单，business_hash 剔除时间戳/操作者（同内容幂等比较语义）；
- 不覆盖历史：每次导出独立快照子目录（文件完成协议 preparing→ready，可恢复）。

文档结构（§三3）：文档标题（来源文件名·整理文档）→ 顶层对象按原文来源位置
交错成章（流程章含按关系 position 排序的步骤：正文、条件、表格还原、嵌入图片+
图注、来源简注；普通章节同为一级章，不集中挪到末尾）。共享步骤在每个引用流程中
完整呈现（同版本数据源，不因去重删上下文）；不同版本/冲突内容按 scope 各自呈现，
不合并。
不宣称 Word 中的对象边界会成为 RAGFlow 的 chunk 边界；文档内不堆内部 ID 与
审批状态（详细追溯在快照 manifest 与审计链）。
"""
import io
from pathlib import Path

from docx import Document as new_document
from docx.shared import Inches

from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import (BrflowError, ExportInconsistentError,
                      PermissionDeniedError)
from ..hashing import canonical_hash, sha256_hex
from ..models.enums import ObjectType, Role
from ..review.workbench import image_marker_ids, is_image_marker_line
from ..storage import ids
from ..util import utc_now_iso
from .files import write_artifact
from .source_order import order_objects

# python-docx 可直接嵌入的位图格式（SVG 等矢量格式不假装嵌入，图注占位说明）
_EMBEDDABLE = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif"}
_DOCX_FILENAME = "整理文档.docx"


def _validate_and_collect(store, actor, task_id: str):
    """角色/任务/范围/权限/引用一致性校验；返回 (task, objects, relations, assets, docs)。"""
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    scope = task.scope or {}
    obj_versions = dict(scope.get("object_versions") or {})
    relations = dict(scope.get("relations") or {})
    if not obj_versions:
        raise ExportInconsistentError(
            f"任务 {task_id} 尚无处理结果，无法导出整理文档（请先完成处理）")
    missing: list[str] = []
    denied: list[str] = []
    objects = []
    for oid in sorted(obj_versions):
        ver = obj_versions[oid]
        obj = store.get_object(oid, ver)
        if obj is None:
            missing.append(f"{oid} v{ver}")
            continue
        try:
            ensure_visible(actor, obj.access_labels, f"对象 {oid} v{ver}")
        except PermissionDeniedError:
            denied.append(oid)
            continue
        objects.append(obj)
    if denied:
        raise PermissionDeniedError(
            f"结果范围含不可见对象，已阻断导出（默认拒绝，不静默剔除）：{denied}")
    if missing:
        raise ExportInconsistentError(
            f"结果范围引用的对象版本不存在（引用一致性校验失败）：{missing}")
    # 图片资产：进入导出集合前先做资源可见性检查（OBS-M-015；默认拒绝），
    # 再校验登记 + 落盘 + 哈希一致（文件完整性）
    assets: dict = {}
    asset_errors: list[str] = []
    asset_denied: list[str] = []
    assets_dir = Path(store.settings.assets_dir).resolve()
    for obj in objects:
        for aid in obj.image_refs:
            if aid in assets:
                continue
            asset = store.get_asset(aid)
            if asset is None:
                asset_errors.append(f"对象 {obj.object_id} 引用的资产未登记：{aid}")
                continue
            try:
                ensure_visible(actor, asset.access_labels, f"资产 {aid}")
            except PermissionDeniedError:
                asset_denied.append(f"{aid}（对象 {obj.object_id} 引用）")
                continue
            path = Path(asset.rel_path)
            if not path.resolve().is_relative_to(assets_dir):
                asset_errors.append(f"资产 {aid} 登记路径越界：{path}")
                continue
            if not path.is_file():
                asset_errors.append(f"资产文件缺失：{aid}（{path.name}）")
                continue
            if sha256_hex(path.read_bytes()) != asset.sha256:
                asset_errors.append(f"资产文件与登记哈希不一致：{aid}")
                continue
            assets[aid] = asset
    if asset_denied:
        raise PermissionDeniedError(
            "结果范围引用的图片对当前操作者不可见，已阻断导出"
            "（默认拒绝，不静默剔除）：" + "；".join(asset_denied))
    if asset_errors:
        raise ExportInconsistentError(
            "图片引用一致性校验失败：" + "；".join(asset_errors))
    # 流程闭包：每个流程锁定引用的 (步骤, 版本) 都必须在结果范围内
    closure_errors: list[str] = []
    for flow_id, flow_ver in relations.items():
        for r in store.get_flow_relations(flow_id, flow_ver):
            if obj_versions.get(r.step_object_id) != r.step_version:
                closure_errors.append(
                    f"流程 {flow_id} v{flow_ver} 引用的步骤 "
                    f"{r.step_object_id} v{r.step_version} 不在结果范围内")
    if closure_errors:
        raise ExportInconsistentError("流程闭包校验失败：" + "；".join(closure_errors))
    docs = {}
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is not None:
            docs[d.doc_id] = d
    return task, objects, relations, assets, docs


def _write_body(doc, body: str) -> None:
    """正文写入：竖线表格行（"|c1|c2|"）还原为真实表格，其余为段落。"""
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("|") and line.endswith("|") and line.count("|") >= 2:
            rows = []
            while i < len(lines):
                l2 = lines[i].strip()
                if l2.startswith("|") and l2.endswith("|") and l2.count("|") >= 2:
                    rows.append([c.strip() for c in l2.strip("|").split("|")])
                    i += 1
                else:
                    break
            width = max(len(r) for r in rows)
            table = doc.add_table(rows=len(rows), cols=width)
            table.style = "Table Grid"
            for r, row in enumerate(rows):
                for c, text in enumerate(row):
                    table.rows[r].cells[c].text = text
            continue
        if line:
            doc.add_paragraph(line)
        i += 1


def _add_single_image(doc, asset, n: int, understandings: dict) -> None:
    """嵌入单张配图 + 图注；不可嵌入格式以图注占位（不假装嵌入）。"""
    path = Path(asset.rel_path)
    desc = understandings.get(asset.asset_id, "")
    caption = f"图{n}：{desc}" if desc else f"图{n}"
    if path.suffix.lower() in _EMBEDDABLE:
        try:
            doc.add_picture(str(path), width=Inches(5))
            doc.add_paragraph(caption)
        except Exception as exc:  # 图片字节问题不静默——占位并注明
            doc.add_paragraph(f"{caption}（嵌入失败：{exc.__class__.__name__}；"
                              f"原始文件：{path.name}）")
    else:
        doc.add_paragraph(
            f"{caption}（未嵌入：{path.suffix.lower()} 格式暂不支持嵌入 DOCX，"
            f"原始文件：{path.name}）")


def _add_images(doc, obj, assets: dict, understandings: dict,
                skip_ids: frozenset = frozenset(), figure_start: int = 1) -> int:
    """正文后附图 + 图注（旧格式=全部 refs 按顺序；标记对象=未被标记引用的
    剩余 refs），图号从 figure_start 起按 refs 顺序（原图号规则）；返回下一
    可用图号。"""
    remaining = [aid for aid in obj.image_refs if aid not in skip_ids]
    for n, aid in enumerate(remaining, start=figure_start):
        asset = assets.get(aid)
        if asset is None:  # 校验阶段已拦截，防御分支
            continue
        _add_single_image(doc, asset, n, understandings)
    return figure_start + len(remaining)


def render_body_inline(doc, obj, assets: dict, understandings: dict,
                       figure_start: int = 1) -> int:
    """§2a 图文内嵌标记渲染（页面/DOCX/知识 Markdown 三处同序的 DOCX 侧）：
    标记行原位嵌入该图+图注（图号按文档内出现顺序连续编号），非标记行分段
    交给 _write_body（竖线表格还原不受影响）。

    - body 无任何标记 = 旧格式：整段正文一次写入，图号不消耗，后续由
      _add_images 按原图号规则附图，输出与现状一致；
    - 标记引用了 image_refs 之外的资产 → ExportInconsistentError（保存路径
      已保证 refs==标记集合，漂移即数据异常，不静默跳过、不外泄未校验内容）。
    返回下一可用图号。"""
    marker_ids = image_marker_ids(obj.body)
    unknown = sorted(set(marker_ids) - set(obj.image_refs))
    if unknown:
        raise ExportInconsistentError(
            f"图片引用一致性校验失败：对象 {obj.object_id} 正文内嵌标记引用了"
            f"配图清单之外的资产：{unknown}")
    n = figure_start
    buf: list[str] = []

    def _flush() -> None:
        nonlocal n
        if buf:
            _write_body(doc, "\n".join(buf))
            buf.clear()

    for line in obj.body.splitlines():
        aid = is_image_marker_line(line)
        if aid is None:
            buf.append(line)
            continue
        _flush()
        asset = assets.get(aid)
        if asset is not None:  # 校验阶段已拦截缺失，防御分支
            _add_single_image(doc, asset, n, understandings)
            n += 1
    _flush()
    return n


def _source_note(obj, docs: dict) -> str | None:
    """简明来源：原文件名 · 标题路径（不堆内部 ID）。"""
    notes = []
    for ref in obj.source_refs:
        d = docs.get(ref.document_id)
        name = d.filename if d else "来源文档"
        locator = ref.locator if isinstance(ref.locator, dict) else {}
        heading_path = locator.get("heading_path")
        if heading_path:
            notes.append(f"{name} · {' / '.join(heading_path)}")
        else:
            section = locator.get("section")
            notes.append(f"{name} · {section}" if section else name)
    if not notes:
        return None
    return "来源：" + "；".join(dict.fromkeys(notes))


def _write_source_note(doc, obj, docs: dict) -> None:
    note = _source_note(obj, docs)
    if not note:
        return
    p = doc.add_paragraph(note)
    for run in p.runs:
        run.italic = True


def _order_notice(ids: list[str], objects: list) -> str:
    """缺少来源定位时的可见提示（不静默冒充原文顺序）。"""
    titles = {o.object_id: o.title for o in objects}
    named = "、".join(f"{i}（{titles.get(i, '')}）" for i in ids)
    return ("注：以下对象缺少原文位置信息，无法按原文顺序排序，"
            f"相关章节顺序不代表原文顺序：{named}")


def _build_docx_bytes(store, objects, relations, assets: dict, docs: dict,
                      source_names: list[str],
                      understandings: dict[str, str]) -> bytes:
    doc = new_document()
    title = "、".join(dict.fromkeys(source_names))
    doc.add_heading(f"{title} · 整理文档", level=0)
    doc.add_paragraph(
        "本文件由 Better Rag flow 按任务处理结果生成；来源见各章节简注，"
        "详细追溯信息保留在系统内部记录中。")

    by_type: dict[ObjectType, list] = {}
    for obj in objects:
        by_type.setdefault(obj.otype, []).append(obj)
    processes = by_type.get(ObjectType.PROCESS, [])
    steps_by_id = {o.object_id: o for o in objects}

    # 流程关系预取（闭包校验已保证步骤在范围内）；步骤顺序属流程关系 position
    rels_by_flow: dict[str, list] = {}
    flow_step_ids: set[str] = set()
    for proc in processes:
        flow_ver = relations.get(proc.object_id, proc.version)
        rels = store.get_flow_relations(proc.object_id, flow_ver)
        rels_by_flow[proc.object_id] = rels
        flow_step_ids.update(r.step_object_id for r in rels)
    process_ids = {p.object_id for p in processes}
    others = [o for o in objects
              if o.object_id not in flow_step_ids and o.object_id not in process_ids]

    # 来源排序（交付A修复；独立复核缺口1）：顶层流程与普通对象统一按原文位置
    # 交错排序（执行单 §7"普通章节与流程交错按来源定位"），流程内部步骤按关系
    # position 展开；无定位的旧数据稳定兜底并以可见提示说明
    top_level, unordered_ids = order_objects(processes + others)
    if unordered_ids:
        p = doc.add_paragraph(_order_notice(unordered_ids, objects))
        for run in p.runs:
            run.italic = True

    def _render_object(obj, condition=None) -> None:
        if condition:
            cond_parts = [f"{k}：{v}" for k, v in condition.items()
                          if v not in (None, "", {}, [])]
            if cond_parts:
                doc.add_paragraph("条件：" + "；".join(str(p) for p in cond_parts))
        next_n = render_body_inline(doc, obj, assets, understandings)
        if obj.applicability:
            parts = [f"{k}：{v}" for k, v in obj.applicability.items()
                     if v not in (None, "", {}, [])]
            if parts:
                doc.add_paragraph("适用条件：" + "；".join(str(p) for p in parts))
        _add_images(doc, obj, assets, understandings,
                    skip_ids=frozenset(image_marker_ids(obj.body)),
                    figure_start=next_n)
        _write_source_note(doc, obj, docs)

    for obj in top_level:
        doc.add_heading(obj.title, level=1)
        if obj.object_id not in process_ids:
            _render_object(obj)
            continue
        _render_object(obj)
        for r in rels_by_flow[obj.object_id]:
            step = steps_by_id.get(r.step_object_id)
            if step is None:  # 闭包校验已拦截，防御分支
                continue
            doc.add_heading(step.title, level=2)
            _render_object(step, condition=r.conditions)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_organized_docx(store, engine, actor, task_id: str) -> dict:
    """导出整理文档（免批准新通道）：校验 → 生成 → 快照（文件完成协议）。

    返回快照行（dict，artifact_root 为相对 exports_dir 的子目录）；
    不推进任务状态、不写任何批准记录。
    """
    task, objects, relations, assets, docs = _validate_and_collect(store, actor, task_id)
    # 图片理解描述（若有）用于图注；无理解则仅"图N"，不编造
    understandings: dict[str, str] = {}
    for u in store.understandings_for_task(task_id):
        if u.description:
            understandings.setdefault(u.asset_id, u.description)
    source_names = [d.filename for d in docs.values()] or ["整理文档"]
    payload = _build_docx_bytes(store, objects, relations, assets, docs,
                                source_names, understandings)
    snapshot_id = ids.new_snapshot_id()
    now = utc_now_iso()
    scope_snapshot = {
        "object_versions": dict((task.scope or {}).get("object_versions") or {}),
        "relations": dict((task.scope or {}).get("relations") or {})}
    manifest = {
        "kind": "docx", "task_id": task_id, "generated_at": now,
        "scope": scope_snapshot,
        "source_documents": [{"doc_id": d.doc_id, "filename": d.filename,
                              "payload_sha256": d.payload_sha256}
                             for d in docs.values()],
        "objects_count": len(objects),
        "filename": _DOCX_FILENAME,
    }
    business = {k: manifest[k] for k in ("scope", "source_documents", "objects_count")}
    store.insert_snapshot({
        "id": snapshot_id, "kind": "docx", "ts": now,
        "operator": actor.user_id, "task_id": task_id,
        "manifest": manifest, "manifest_hash": canonical_hash(manifest),
        "business_hash": canonical_hash(business),
        "prev_snapshot_id": None,
    })
    write_artifact(
        store, engine, snapshot_id, store.settings.exports_dir, payload,
        filename=_DOCX_FILENAME,
        on_ready=lambda conn: append_event(
            conn, actor=actor.user_id, action="organized_docx_exported",
            entity_type="task", entity_id=task_id, task_id=task_id,
            details={"snapshot_id": snapshot_id, "channel": "workbench",
                     "approval_required": False, "scope": scope_snapshot}))
    store.insert_attempt(task_id, now, actor.user_id, "created", snapshot_id, None)
    snap = store.get_snapshot(snapshot_id)
    snap["artifact_root"] = str(Path(snap["artifact_root"]).as_posix())
    return snap
