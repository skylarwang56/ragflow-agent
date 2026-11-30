"""远端命名的确定性约定（会话C所有）。

远端名称必须可由 (bundle, asset) 确定性重建，是跨批次重复保护的依据之一
（同版本同目标重试先按名称+字节对账，不能只按文件名判重——执行单 §9）。
名称一律 ``BRFLOW_`` 前缀命名空间； sanitization 保证文件名安全。
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from brflow.knowledge.contracts import BundleAsset, KnowledgeBundle

_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

CONTAINER_PLACEHOLDER = (
    "（BR flow 受控容器文档：仅承载程序写入的完整主题 chunk；"
    "本文件正文不参与检索边界；禁止对本文档触发解析。）"
)


def sanitize_name_part(value: str, limit: int = 48) -> str:
    cleaned = _SAFE_RE.sub("_", value)[:limit]
    return cleaned or "x"


def carrier_document_name(asset: BundleAsset, *, bundle: KnowledgeBundle) -> str:
    """绑定完整业务哈希（含版本/权限），避免同图跨上下文覆盖旧主题。"""
    suffix = PurePosixPath(asset.rel_path).suffix.lower()
    if not suffix:
        suffix = ".png" if asset.kind == "image" else ".bin"
    return (f"BRFLOW_ASSET_{sanitize_name_part(asset.asset_id)}_{asset.sha256[:12]}"
            f"_{bundle.business_sha256}{suffix}")


def container_document_name(bundle: KnowledgeBundle) -> str:
    """受控文本容器文档名：BRFLOW_KB_{task}_{业务哈希12}.md。

    名称绑定任务与业务内容哈希：同内容重试自然复用；内容一变即新容器，
    不会把不同业务内容写进同一容器。
    """
    return f"BRFLOW_KB_{sanitize_name_part(bundle.task_id)}_{bundle.business_sha256[:12]}.md"


def mime_for_filename(filename: str) -> str:
    lowered = filename.lower()
    if lowered.endswith(".png"):
        return "image/png"
    if lowered.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lowered.endswith(".md"):
        return "text/markdown"
    if lowered.endswith(".txt"):
        return "text/plain"
    return "application/octet-stream"
