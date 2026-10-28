"""导入路径边界永久测试（P1 批次 1b PR-1，交付说明 §1.5 卫生项）。

资产引用（asset_ref）必须收在载荷根目录内：
- 绝对路径引用、`..` 上跳引用一律 ArtifactError（消息含"越界"）——即使目标文件
  真实存在也拒绝（当前实现对存在的越界文件会直接读取，属路径逃逸洞）；
- register_document 对越界引用整体拒绝且不产生任何资产/文档写入。

依据：docs/superpowers/plans/2026-10-28-brflow-p1-real-parsing.md 批次 1b Task 1。
"""
import json
from pathlib import Path

import pytest

from brflow.errors import ArtifactError
from brflow.pipeline.ingest import _asset_source, register_document
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


def test_reject_absolute_ref(tmp_path):
    outside = tmp_path.parent / "evil.png"
    outside.write_bytes(b"secret")
    with pytest.raises(ArtifactError, match="越界"):
        _asset_source(tmp_path / "payload.json", str(outside))


def test_reject_parent_traversal(tmp_path):
    outside = tmp_path.parent / "evil.png"
    outside.write_bytes(b"secret")  # 目标真实存在：修复前实现会直接读取它
    with pytest.raises(ArtifactError, match="越界"):
        _asset_source(tmp_path / "payload.json", "../evil.png")


def test_register_document_rejects_traversal_ref_and_writes_nothing(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'path_boundary.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)

    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / "evil.png").write_bytes(b"<svg xmlns='x'/>")  # `..` 可达、载荷根之外
    payload = {"simulated": True,
               "document": {"filename": "虚构.docx", "format": "docx"},
               "images": [{"asset_ref": "../evil.png"}],
               "sections": [], "proposed_objects": []}
    p = src / "payload.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ArtifactError, match="越界"):
        register_document(store, settings, p)
    # 无任何资产落盘（assets_dir 允许已建目录但必须为空），越界文件未被复制
    assert list(settings.assets_dir.iterdir()) == []
    assert (tmp_path / "evil.png").read_bytes() == b"<svg xmlns='x'/>"
