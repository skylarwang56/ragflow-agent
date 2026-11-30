"""虚构 JSON 演示资料的同名图片隔离与存量资产兼容回归。"""
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from brflow.models.enums import AssetOrigin
from brflow.pipeline.ingest import (
    _register_asset_file,
    document_asset_bindings,
    register_document,
)
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


@pytest.fixture()
def store(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    try:
        yield Store(engine, settings)
    finally:
        engine.dispose()


def _png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _payload(root, color):
    (root / "assets").mkdir(parents=True)
    data = _png(color)
    (root / "assets" / "img_01.png").write_bytes(data)
    path = root / "payload.json"
    path.write_text(json.dumps({
        "simulated": True,
        "document": {"filename": "fictional.json", "format": "json"},
        "images": [{"asset_ref": "img_01.png", "access_labels": ["general"]}],
        "sections": [], "proposed_objects": [],
    }), encoding="utf-8")
    return path, data


def test_same_image_name_in_different_json_documents_preserves_both(store, settings, tmp_path):
    first, red = _payload(tmp_path / "first", "red")
    second, blue = _payload(tmp_path / "second", "blue")
    first_id = register_document(store, settings, first)
    second_id = register_document(store, settings, second)
    first_doc = store.get_document(first_id)
    second_doc = store.get_document(second_id)
    first_asset = document_asset_bindings(store, first_doc)["img_01.png"]
    second_asset = document_asset_bindings(store, second_doc)["img_01.png"]
    assert first_asset != second_asset
    assert Path(store.get_asset(first_asset).rel_path).read_bytes() == red
    assert Path(store.get_asset(second_asset).rel_path).read_bytes() == blue
    before = {p.name for p in settings.assets_dir.iterdir()}
    repeated = register_document(store, settings, first)
    assert document_asset_bindings(store, store.get_document(repeated)) == {"img_01.png": first_asset}
    assert {p.name for p in settings.assets_dir.iterdir()} == before


def test_builtin_demo_import_preserves_old_unregistered_filename(store, settings):
    demo = Path(__file__).resolve().parents[2] / "src/brflow/web/demo/parse_result_manual.json"
    ref = json.loads(demo.read_text(encoding="utf-8"))["images"][0]["asset_ref"]
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    old_path = settings.assets_dir / ref
    old_bytes = _png("red")
    old_path.write_bytes(old_bytes)
    doc_id = register_document(store, settings, demo)
    bindings = document_asset_bindings(store, store.get_document(doc_id))
    image = store.get_asset(bindings[ref])
    assert old_path.read_bytes() == old_bytes
    assert Path(image.rel_path) != old_path
    assert Path(image.rel_path).read_bytes() == (demo.parent / "assets" / ref).read_bytes()


def test_legacy_registered_image_and_document_still_resolve(store, settings, tmp_path):
    from brflow.hashing import sha256_hex
    from brflow.models.documents import ImportedDocument

    source, old_bytes = _payload(tmp_path / "legacy", "red")
    aid = _register_asset_file(
        store, settings, old_bytes, rel_name="img_01.png", kind="image",
        origin=AssetOrigin.SIMULATED, source_ref={})
    legacy_payload = json.loads(source.read_text(encoding="utf-8"))
    store.insert_document(ImportedDocument(
        doc_id="doc_legacy_demo", filename="legacy.json", format="json",
        parse_payload=legacy_payload, payload_sha256=sha256_hex(source.read_bytes()),
        simulated=True))
    other, new_bytes = _payload(tmp_path / "other", "blue")
    other_id = register_document(store, settings, other)
    reused = register_document(store, settings, source)
    assert document_asset_bindings(store, store.get_document("doc_legacy_demo")) == {"img_01.png": aid}
    assert document_asset_bindings(store, store.get_document(reused)) == {"img_01.png": aid}
    new_aid = document_asset_bindings(store, store.get_document(other_id))["img_01.png"]
    assert Path(store.get_asset(aid).rel_path).read_bytes() == old_bytes
    assert Path(store.get_asset(new_aid).rel_path).read_bytes() == new_bytes
    assert "asset_bindings" not in store.get_document("doc_legacy_demo").parse_payload
