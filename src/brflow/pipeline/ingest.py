"""导入服务（计划 Task 17 CLI 支撑；spec §4.4 import-docs）。

边界（AGENTS.md §2/§6）：
- P0 仅接受 simulated=true 的虚构演示载荷——真实业务资料的使用授权与处理边界
  确认前不得入库，本检查在注册前强制执行；
- 资产复制进 settings.assets_dir 后登记（清单与哈希入库，原图为文件系统产物，
  与单元测试"复制进 assets_dir"约定一致，缺资产用例可安全删除副本）；
- asset_id 由内容哈希派生：同一文件重复导入不产生重复资产（重复执行保护），
  同名不同内容显式报错（不静默覆盖）；
- 文档级不判重：每次导入产生新文档行，重复导入的防护由任务输入指纹负责。
"""
import json
from pathlib import Path

from ..errors import ArtifactError, BrflowError
from ..hashing import sha256_hex
from ..models.assets import Asset
from ..models.documents import ImportedDocument
from ..models.enums import AssetOrigin
from ..storage import ids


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


def register_document(store, settings, payload_path: Path) -> str:
    """注册一个解析载荷（一 JSON 一文档）：复制资产入 assets_dir + 登记资产/文档。

    返回 doc_id。载荷引用校验（image_refs 必须指向已登记资产）由任务执行链的
    validate_references 负责；本函数只保证被引用资产在导入时即已存在且登记。
    """
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrflowError(f"解析载荷无法读取：{payload_path}（{exc}）") from exc
    if payload.get("simulated") is not True:
        raise BrflowError(
            f"P0 仅接受 simulated=true 的虚构演示载荷：{payload_path}。"
            "真实资料在授权与处理边界确认前不得入库。")
    doc = payload.get("document") or {}
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    for img in payload.get("images", []):
        ref = img.get("asset_ref") if isinstance(img, dict) else None
        if not ref:
            raise ArtifactError(f"图片条目缺少 asset_ref：{img}")
        data = _asset_source(payload_path, ref).read_bytes()
        digest = sha256_hex(data)
        dst = settings.assets_dir / ref
        if dst.exists() and sha256_hex(dst.read_bytes()) != digest:
            raise ArtifactError(f"资产同名但内容不同，拒绝覆盖：{dst}")
        if not dst.exists():
            dst.write_bytes(data)
        asset_id = "ast_" + digest[:12]
        existing = store.get_asset(asset_id)
        if existing is not None:
            if existing.sha256 != digest:
                raise ArtifactError(f"资产 ID 冲突且内容不一致：{asset_id}")
            continue  # 同内容已登记：幂等跳过
        store.insert_asset(Asset(
            asset_id=asset_id, rel_path=str(dst), sha256=digest, byte_size=len(data),
            origin=AssetOrigin.SIMULATED, access_labels=img.get("access_labels", ["general"]),
            source_ref={"imported_from": str(payload_path)}))
    raw = payload_path.read_bytes()
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename=doc.get("filename", payload_path.name),
        format=doc.get("format", "json"), parse_payload=payload,
        payload_sha256=sha256_hex(raw), simulated=True,
        source_label=str(payload_path)))
    return doc_id
