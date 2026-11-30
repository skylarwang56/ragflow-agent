"""导入服务（P0 spec §4.4 import-docs；W1 起支持真实 DOCX，P1 决策 D1/D2）。

边界（AGENTS.md §2/§6、用户启动 Prompt §五）：
- 默认要求虚构声明；受控开启 allow_real_local_test 后，可用独立的
  authorized_real 声明导入已授权原始资料，仅供本机规则链路测试。
- .json 走 P0 演示载荷路径（载荷内 simulated=true 门禁，登记 simulated=True）；
- .docx 走真实解析（adapters/localparse，确定性库操作，无模型），登记
  simulated=False，图片登记为 REAL 资产，源文件本体保留为 kind=docx 资产
  （AGENTS.md §6：保留原图/来源）；解析损坏文件在资产登记前拒绝；
- 资产复制进 settings.assets_dir 后登记（内容哈希派生 asset_id：同内容重复导入
  幂等跳过；JSON/DOCX 图片路径按完整内容哈希命名，引用绑定在文档内）；
- 文档级不判重：每次导入产生新文档行，重复导入的防护由任务输入指纹负责。
"""
import json
from pathlib import Path

from ..adapters.localparse import parse_docx
from ..errors import ArtifactError, BrflowError
from ..hashing import sha256_hex
from ..models.assets import Asset
from ..models.documents import ImportedDocument
from ..models.enums import AssetOrigin
from ..storage import ids

_DOCX_SUFFIX = ".docx"
_JSON_SUFFIX = ".json"

# 工作台新图上传硬上限（2026-11-10 冻结契约 §3）：仅 PNG/JPEG（魔数校验，
# 不只看扩展名）；单张 ≤10MB；单请求合计 ≤20MB。
WORKBENCH_IMAGE_MAX_PER_BYTES = 10 * 1024 * 1024
WORKBENCH_IMAGE_MAX_TOTAL_BYTES = 20 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


def _detect_image_ext(data: bytes, index: int) -> str:
    """按魔数识别 PNG/JPEG，返回规范扩展名；其余格式明确拒绝。"""
    if data.startswith(_PNG_MAGIC):
        return ".png"
    if data.startswith(_JPEG_MAGIC):
        return ".jpg"
    raise ArtifactError(
        f"第 {index} 个上传文件不是 PNG/JPEG 图片（按文件头魔数校验，"
        "不信任扩展名与浏览器声明）")


def prepare_task_image_assets(store, settings, uploads, *, access_labels: list[str],
                              task_id: str) -> list[dict]:
    """工作台新图校验与准备（只读校验：不落盘、不落库——原子性由调用方保证）。

    uploads: [(client_filename, bytes)]，顺序即 upload_index。
    返回 entries：每项 {"asset": Asset, "data": bytes, "reuse": bool, "dst": Path}。
    - 新资产：内容哈希派生 asset_id；rel_name 纯内容寻址（img_<sha256><ext>），
      不携带用户输入（路径卫生）；origin=REAL（实体为真实文件字节；虚构声明
      属任务/资料上下文，记录在 source_ref，不冒充资产性质）；权限标签继承
      目标对象 access_labels（与对象同范围可见）。
    - 复用：同内容已登记（含跨保存重复上传/与导入图同内容）→ 校验登记完整
      （哈希一致、路径在 assets_dir 内、文件在盘且哈希吻合）后直接引用既有
      行；kind 与权限标签必须一致，origin 允许差异（不改写既有登记，仅引用；
      与 _register_asset_file 落库口径的刻意差异，引用不等于重登记）。
    校验失败（空文件/魔数/单张超限/合计超限/登记冲突）统一 ArtifactError，
    由调用方转为受控 400；任何失败不得产生文件或资产行。
    """
    entries: list[dict] = []
    total = 0
    for idx, (filename, data) in enumerate(uploads):
        if not data:
            raise ArtifactError(f"第 {idx} 个上传文件为空。")
        total += len(data)
        if total > WORKBENCH_IMAGE_MAX_TOTAL_BYTES:
            raise ArtifactError(
                f"单次请求上传合计超过 20 MB 上限（当前合计 {total} 字节）。")
        if len(data) > WORKBENCH_IMAGE_MAX_PER_BYTES:
            raise ArtifactError(
                f"第 {idx} 个上传文件超过单张 10 MB 上限（{len(data)} 字节）。")
        ext = _detect_image_ext(data, idx)
        digest = sha256_hex(data)
        asset_id = "ast_" + digest[:12]
        existing = store.get_asset(asset_id)
        if existing is not None:
            if existing.sha256 != digest:
                raise ArtifactError(f"资产 ID 冲突且内容不一致：{asset_id}")
            if existing.kind != "image" or (set(existing.access_labels)
                                            != set(access_labels)):
                raise ArtifactError(
                    f"同内容图片资产的类型或权限标签与目标对象不一致，不能自动复用："
                    f"{asset_id}（既有标签 {sorted(existing.access_labels)} vs "
                    f"目标标签 {sorted(access_labels)}）。")
            path = Path(existing.rel_path)
            if not path.resolve().is_relative_to(settings.assets_dir.resolve()):
                raise ArtifactError(f"已登记资产路径越界：{asset_id}")
            if not path.is_file() or sha256_hex(path.read_bytes()) != digest:
                raise ArtifactError(f"已登记资产缺失或内容损坏：{asset_id}")
            entries.append({"asset": existing, "data": data, "reuse": True,
                            "dst": path})
            continue
        rel_name = f"img_{digest}{ext}"
        asset = Asset(
            asset_id=asset_id, kind="image",
            rel_path=str(settings.assets_dir / rel_name), sha256=digest,
            byte_size=len(data), origin=AssetOrigin.REAL,
            access_labels=list(access_labels),
            source_ref={"uploaded_via": "workbench", "task_id": task_id,
                        "filename": Path(filename or "").name})
        entries.append({"asset": asset, "data": data, "reuse": False,
                        "dst": Path(asset.rel_path)})
    return entries




def _asset_source(payload_path: Path, ref: str) -> Path:
    """按载荷相对引用定位资产文件；引用规范化后必须仍在载荷根目录内（越界拒绝）。

    P1 路径边界（交付说明 §1.5 卫生项）：绝对路径、`..` 上跳、盘符相对引用
    一律 ArtifactError——即使目标文件真实存在也不读取。register_document 先读
    后写，读侧拒绝即传递性封死资产落盘的路径逃逸。
    """
    root = payload_path.parent.resolve()
    if Path(ref).is_absolute():
        raise ArtifactError(f"资产引用越界（拒绝绝对路径）：{ref}")
    for candidate in (payload_path.parent / "assets" / ref, payload_path.parent / ref):
        if not candidate.resolve().is_relative_to(root):
            raise ArtifactError(f"资产引用越界（拒绝相对路径上跳）：{ref}")
        if candidate.is_file():
            return candidate
    raise ArtifactError(
        f"资产文件缺失：{ref}（应与解析 JSON 同目录或其 assets/ 子目录下）")


def _register_asset_file(store, settings, data: bytes, *, rel_name: str, kind: str,
                         origin: AssetOrigin, source_ref: dict,
                         access_labels: list[str] | None = None) -> str:
    """资产落盘 + 登记（内容哈希派生 ID；同内容幂等，同名异内容显式拒绝）。"""
    digest = sha256_hex(data)
    asset_id = "ast_" + digest[:12]
    existing = store.get_asset(asset_id)
    if existing is not None:
        if existing.sha256 != digest:
            raise ArtifactError(f"资产 ID 冲突且内容不一致：{asset_id}")
        labels = access_labels if access_labels is not None else ["general"]
        if (existing.kind != kind or existing.origin != origin
                or set(existing.access_labels) != set(labels)):
            raise ArtifactError("同内容资产的类型、来源或权限标签不一致，不能自动复用。")
        path = Path(existing.rel_path)
        if not path.resolve().is_relative_to(settings.assets_dir.resolve()):
            raise ArtifactError(f"已登记资产路径越界：{asset_id}")
        if not path.is_file() or sha256_hex(path.read_bytes()) != digest:
            raise ArtifactError(f"已登记资产缺失或内容损坏：{asset_id}")
        return asset_id  # 先判重再落盘，避免同内容换名留下重复副本
    dst = settings.assets_dir / rel_name
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists() and sha256_hex(dst.read_bytes()) != digest:
        raise ArtifactError(f"资产同名但内容不同，拒绝覆盖：{dst}")
    if not dst.exists():
        dst.write_bytes(data)
    store.insert_asset(Asset(
        asset_id=asset_id, kind=kind, rel_path=str(dst), sha256=digest,
        byte_size=len(data), origin=origin,
        access_labels=access_labels if access_labels is not None else ["general"],
        source_ref=source_ref))
    return asset_id


def register_document(store, settings, payload_path: Path, *,
                      fictional: bool = False, authorized_real: bool = False) -> str:
    """注册一份资料：按扩展名分派（.json 演示载荷 / .docx 真实解析）。

    返回 doc_id。载荷引用校验（image_refs 必须指向已登记资产）由任务执行链的
    validate_references 负责；本函数只保证被引用资产在导入时即已存在且登记。
    """
    suffix = payload_path.suffix.lower()
    if fictional and authorized_real:
        raise BrflowError("不能同时声明虚构资料和已授权真实资料。")
    if authorized_real and (not settings.allow_real_local_test or suffix != _DOCX_SUFFIX):
        raise BrflowError("真实资料测试仅在服务端开启 allow_real_local_test 后接收已授权 DOCX。")
    if suffix == _JSON_SUFFIX:
        return _register_json_payload(store, settings, payload_path)
    if suffix == _DOCX_SUFFIX:
        if not fictional and not authorized_real:
            raise BrflowError(
                f"导入文件需要资料声明：{payload_path.name}。"
                "虚构资料使用 --fictional；已获准的真实资料须先开启本机测试模式，"
                "再使用 --authorized-real，不应将真实资料声明为虚构资料。")
        return _register_docx(store, settings, payload_path, authorized_real=authorized_real)
    supported = "、".join([_JSON_SUFFIX, _DOCX_SUFFIX])
    raise BrflowError(
        f"不支持的资料格式：{payload_path.name}（当前支持：{supported}；"
        "PDF/扫描件尚未开放，将在实测能力确认后提供）")


def _register_json_payload(store, settings, payload_path: Path) -> str:
    """演示载荷：simulated=true 门禁，按图片内容命名并保留文档内引用绑定。"""
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrflowError(f"解析载荷无法读取：{payload_path}（{exc}）") from exc
    if payload.get("simulated") is not True:
        raise BrflowError(
            f"演示载荷必须携带 simulated=true（虚构声明）：{payload_path}。"
            "真实资料在授权与处理边界确认前不得入库。")
    doc = payload.get("document") or {}
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    bindings = {}
    for img in payload.get("images", []):
        ref = img.get("asset_ref") if isinstance(img, dict) else None
        if not ref:
            raise ArtifactError(f"图片条目缺少 asset_ref：{img}")
        data = _asset_source(payload_path, ref).read_bytes()
        bindings[ref] = _register_asset_file(
            store, settings, data,
            rel_name=f"img_{sha256_hex(data)}{Path(ref).suffix}", kind="image",
            origin=AssetOrigin.SIMULATED,
            source_ref={"imported_from": str(payload_path)},
            access_labels=img.get("access_labels", ["general"]))
    payload["asset_bindings"] = bindings
    raw = payload_path.read_bytes()
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename=doc.get("filename", payload_path.name),
        format=doc.get("format", "json"), parse_payload=payload,
        payload_sha256=sha256_hex(raw), simulated=True,
        source_label=str(payload_path)))
    return doc_id


def _register_docx(store, settings, source: Path, *, authorized_real: bool = False) -> str:
    """真实 DOCX 导入：导入期确定性解析（P1 决策 D1）+ REAL 资产 + 源文件保留。"""
    payload, blobs = parse_docx(source)
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    # 解析后登记资产；文档最后写入。资产/文件与文档尚非跨资源原子提交，
    # 中途 I/O 或数据库失败可能留下未被文档引用的资产，不能宣称无半批产物。
    bindings = {}
    for img in payload["images"]:
        ref = img["asset_ref"]
        data = blobs[ref]
        bindings[ref] = _register_asset_file(
            store, settings, data,
            rel_name=f"img_{sha256_hex(data)}{Path(ref).suffix}", kind="image",
            origin=AssetOrigin.REAL,
            source_ref={"imported_from": str(source),
                        "source_locator": img["source_locator"]},
            access_labels=img["access_labels"])
    # 源文件本体保留（AGENTS.md §6：保留原图/来源；导出与追溯消费）
    raw = source.read_bytes()
    source_id = _register_asset_file(
        store, settings, raw, rel_name=f"src_{sha256_hex(raw)}.docx", kind="docx",
        origin=AssetOrigin.REAL, source_ref={"imported_from": str(source)})
    payload["asset_bindings"] = bindings
    payload["source_asset_id"] = source_id
    payload["provenance"].update({
        "data_mode": "authorized_real_local" if authorized_real else "fictional",
        "processing_boundary": "local_only",
        "authorization_declared": authorized_real,
    })
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename=source.name, format="docx", parse_payload=payload,
        payload_sha256=sha256_hex(raw), simulated=False,
        source_label=store.get_asset(source_id).rel_path))
    return doc_id


def document_asset_bindings(store, document) -> dict[str, str]:
    """优先读文档绑定；旧载荷仅按无歧义的已登记文件名回退，缺失或歧义拒绝。

    旧库无需改表或改写载荷；新导入同内容资产也可复用旧路径。
    """
    payload = document.parse_payload or {}
    refs = {img["asset_ref"] for img in payload.get("images", []) if img.get("asset_ref")}
    if "asset_bindings" in payload:
        bindings = payload["asset_bindings"]
        if not isinstance(bindings, dict):
            raise ArtifactError("文档资产绑定格式损坏。")
        result = {}
        for ref in refs:
            aid = bindings.get(ref)
            if not isinstance(aid, str) or store.get_asset(aid) is None:
                raise ArtifactError(f"文档资产绑定缺失：{ref}")
            result[ref] = aid
        return result
    by_name = {}
    for asset in store.list_assets():
        by_name.setdefault(Path(asset.rel_path).name, []).append(asset.asset_id)
    result = {}
    for ref in refs:
        matches = by_name.get(Path(ref).name, [])
        if len(matches) != 1:
            raise ArtifactError(f"旧文档资产缺失或引用有歧义：{ref}")
        result[ref] = matches[0]
    return result
