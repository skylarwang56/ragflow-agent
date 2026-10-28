"""导入服务（P0 spec §4.4 import-docs；W1 起支持真实 DOCX，P1 决策 D1/D2）。

边界（AGENTS.md §2/§6、用户启动 Prompt §五）：
- 来源虚构性由调用方显式声明（CLI --fictional / 上传虚构声明勾选），缺失即拒绝
  ——授权边界由程序强制，不由操作者记忆保证（P1 决策 D2）；
- .json 走 P0 演示载荷路径（载荷内 simulated=true 门禁，登记 simulated=True）；
- .docx 走真实解析（adapters/localparse，确定性库操作，无模型），登记
  simulated=False，图片登记为 REAL 资产，源文件本体保留为 kind=docx 资产
  （AGENTS.md §6：保留原图/来源）；损坏文件拒绝且无半批写入；
- 资产复制进 settings.assets_dir 后登记（内容哈希派生 asset_id：同内容重复导入
  幂等跳过，同名不同内容显式报错，不静默覆盖）；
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
    dst = settings.assets_dir / rel_name
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    if dst.exists() and sha256_hex(dst.read_bytes()) != digest:
        raise ArtifactError(f"资产同名但内容不同，拒绝覆盖：{dst}")
    if not dst.exists():
        dst.write_bytes(data)
    asset_id = "ast_" + digest[:12]
    existing = store.get_asset(asset_id)
    if existing is not None:
        if existing.sha256 != digest:
            raise ArtifactError(f"资产 ID 冲突且内容不一致：{asset_id}")
        return asset_id  # 同内容已登记：幂等跳过
    store.insert_asset(Asset(
        asset_id=asset_id, kind=kind, rel_path=str(dst), sha256=digest,
        byte_size=len(data), origin=origin,
        access_labels=access_labels if access_labels is not None else ["general"],
        source_ref=source_ref))
    return asset_id


def register_document(store, settings, payload_path: Path, *,
                      fictional: bool = False) -> str:
    """注册一份资料：按扩展名分派（.json 演示载荷 / .docx 真实解析）。

    返回 doc_id。载荷引用校验（image_refs 必须指向已登记资产）由任务执行链的
    validate_references 负责；本函数只保证被引用资产在导入时即已存在且登记。
    """
    suffix = payload_path.suffix.lower()
    if suffix == _JSON_SUFFIX:
        return _register_json_payload(store, settings, payload_path)
    if suffix == _DOCX_SUFFIX:
        if not fictional:
            raise BrflowError(
                f"导入真实文件需要显式虚构声明：{payload_path.name}。"
                "请在命令行附加 --fictional（或在网页上传时勾选虚构声明）——"
                "系统只接收虚构/测试资料，真实业务资料在授权确认前不得入库。")
        return _register_docx(store, settings, payload_path)
    supported = "、".join([_JSON_SUFFIX, _DOCX_SUFFIX])
    raise BrflowError(
        f"不支持的资料格式：{payload_path.name}（当前支持：{supported}；"
        "PDF/扫描件尚未开放，将在实测能力确认后提供）")


def _register_json_payload(store, settings, payload_path: Path) -> str:
    """P0 演示载荷路径（行为不变）：simulated=true 门禁 + 资产复制登记。"""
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
    for img in payload.get("images", []):
        ref = img.get("asset_ref") if isinstance(img, dict) else None
        if not ref:
            raise ArtifactError(f"图片条目缺少 asset_ref：{img}")
        data = _asset_source(payload_path, ref).read_bytes()
        _register_asset_file(
            store, settings, data, rel_name=ref, kind="image",
            origin=AssetOrigin.SIMULATED,
            source_ref={"imported_from": str(payload_path)},
            access_labels=img.get("access_labels", ["general"]))
    raw = payload_path.read_bytes()
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename=doc.get("filename", payload_path.name),
        format=doc.get("format", "json"), parse_payload=payload,
        payload_sha256=sha256_hex(raw), simulated=True,
        source_label=str(payload_path)))
    return doc_id


def _register_docx(store, settings, source: Path) -> str:
    """真实 DOCX 导入：导入期确定性解析（P1 决策 D1）+ REAL 资产 + 源文件保留。"""
    payload, blobs = parse_docx(source)
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    # 先登记全部图片资产（任一失败即整体拒绝，无半批文档写入）
    for img in payload["images"]:
        ref = img["asset_ref"]
        _register_asset_file(
            store, settings, blobs[ref], rel_name=ref, kind="image",
            origin=AssetOrigin.REAL,
            source_ref={"imported_from": str(source),
                        "source_locator": img["source_locator"]},
            access_labels=img["access_labels"])
    # 源文件本体保留（AGENTS.md §6：保留原图/来源；导出与追溯消费）
    _register_asset_file(
        store, settings, source.read_bytes(), rel_name=f"src_{source.name}", kind="docx",
        origin=AssetOrigin.REAL, source_ref={"imported_from": str(source)})
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename=source.name, format="docx", parse_payload=payload,
        payload_sha256=sha256_hex(source.read_bytes()), simulated=False,
        source_label=str(source)))
    return doc_id
