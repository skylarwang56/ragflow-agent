"""ingest 真实 DOCX 导入测试（W1：虚构声明强制 / 损坏无半批写入 / REAL 资产登记）。

对应计划批次 W1；边界依据：P1 计划 D2（虚构声明语义拆分，程序强制而非操作者记忆）、
Review Focus #5（损坏文件不产生半批写入）、AGENTS.md §6（保留原图/来源）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.errors import ArtifactError, BrflowError  # noqa: E402
from brflow.models.enums import AssetOrigin  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples" / "demo" / "parse_result_manual.json"


@pytest.fixture()
def env(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def test_docx_without_fictional_declaration_rejected(env, tmp_path):
    store, _engine, settings, _registry = env
    src = docxkit.build_manual(tmp_path / "manual.docx")
    with pytest.raises(BrflowError, match="虚构"):
        register_document(store, settings, src)
    assert store.list_assets() == []  # 拒绝路径无任何资产写入
    assert store.get_document("any") is None


def test_docx_import_registers_real_document_and_source(env, tmp_path):
    store, _engine, settings, _registry = env
    src = docxkit.build_manual(tmp_path / "manual.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    doc = store.get_document(doc_id)
    assert doc is not None
    assert doc.simulated is False
    assert doc.format == "docx"
    assert doc.filename == "manual.docx"
    assert doc.parse_payload["simulated"] is False
    assert doc.parse_payload["provenance"]["parser"] == "localparse-docx"
    assets = store.list_assets()
    kinds = {a.kind: a for a in assets}
    # 源文件本体保留为资产（AGENTS.md §6：保留原图/来源）
    assert "docx" in kinds
    assert kinds["docx"].origin == AssetOrigin.REAL
    assert kinds["docx"].byte_size == src.stat().st_size
    # 图片资产 REAL 登记，载荷引用与资产一一对应
    image_assets = [a for a in assets if a.kind == "image"]
    assert len(image_assets) == 2
    assert all(a.origin == AssetOrigin.REAL for a in image_assets)
    refs = {img["asset_ref"] for img in doc.parse_payload["images"]}
    assert len(refs) == 2
    for a in image_assets:
        assert Path(a.rel_path).is_file()


def test_corrupt_docx_no_partial_write(env, tmp_path):
    store, _engine, settings, _registry = env
    bad = docxkit.corrupt_docx(tmp_path / "bad.docx")
    with pytest.raises(ArtifactError):
        register_document(store, settings, bad, fictional=True)
    assert store.list_assets() == []  # 无半批资产写入


def test_unsupported_format_rejected(env, tmp_path):
    store, _engine, settings, _registry = env
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    with pytest.raises(BrflowError, match="不支持"):
        register_document(store, settings, pdf, fictional=True)
    assert store.list_assets() == []


def test_json_demo_path_regression(env):
    """原 JSON 演示载荷路径行为不变（simulated 门禁与登记）。"""
    store, _engine, settings, _registry = env
    doc_id = register_document(store, settings, DEMO)
    doc = store.get_document(doc_id)
    assert doc.simulated is True
    assert doc.parse_payload["simulated"] is True


def test_different_docx_images_do_not_collide_and_repeat_reuses_files(env, tmp_path):
    from docx import Document
    from PIL import Image

    store, _, settings, _ = env
    documents = []
    for color in ("red", "blue"):
        picture = tmp_path / f"{color}.png"
        Image.new("RGB", (20, 20), color).save(picture)
        source = tmp_path / f"{color}.docx"
        word = Document()
        word.add_heading(f"Fictional {color}", level=1)
        word.add_paragraph("步骤1：Fictional action").add_run().add_picture(str(picture))
        word.save(source)
        doc_id = register_document(store, settings, source, fictional=True)
        documents.append(store.get_document(doc_id))
    bindings = [d.parse_payload["asset_bindings"]["img_01.png"] for d in documents]
    assert bindings[0] != bindings[1]
    assert [Path(store.get_asset(aid).rel_path).read_bytes() for aid in bindings] == [
        (tmp_path / "red.png").read_bytes(), (tmp_path / "blue.png").read_bytes()]
    before = {p.name for p in settings.assets_dir.iterdir()}
    register_document(store, settings, tmp_path / "red.docx", fictional=True)
    assert {p.name for p in settings.assets_dir.iterdir()} == before


def test_authorized_real_import_needs_server_gate_and_records_boundary(env, tmp_path):
    store, _, settings, _ = env
    source = docxkit.build_manual(tmp_path / "manual.docx")
    with pytest.raises(BrflowError, match="真实资料"):
        register_document(store, settings, source, authorized_real=True)
    assert store.list_assets() == []
    settings.allow_real_local_test = True
    doc_id = register_document(store, settings, source, authorized_real=True)
    doc = store.get_document(doc_id)
    assert doc.parse_payload["provenance"]["data_mode"] == "authorized_real_local"
    assert doc.parse_payload["provenance"]["processing_boundary"] == "local_only"
    assert Path(doc.source_label).read_bytes() == source.read_bytes()


def test_conflicting_data_declarations_rejected(env, tmp_path):
    store, _, settings, _ = env
    settings.allow_real_local_test = True
    source = docxkit.build_manual(tmp_path / "manual.docx")
    with pytest.raises(BrflowError, match="同时"):
        register_document(store, settings, source, fictional=True, authorized_real=True)
    assert store.list_assets() == []


def test_legacy_docx_keeps_resolving_and_new_import_reuses_legacy_assets(env, tmp_path):
    from brflow.adapters.localparse import parse_docx
    from brflow.hashing import sha256_hex
    from brflow.models.documents import ImportedDocument
    from brflow.pipeline.ingest import _register_asset_file, document_asset_bindings

    store, _, settings, _ = env
    source = docxkit.build_manual(tmp_path / "legacy.docx")
    payload, blobs = parse_docx(source)
    expected = {}
    for ref, data in blobs.items():
        expected[ref] = _register_asset_file(
            store, settings, data, rel_name=ref, kind="image", origin=AssetOrigin.REAL,
            source_ref={"imported_from": str(source)})
    legacy = ImportedDocument(doc_id="doc_legacy", filename=source.name, format="docx",
                              parse_payload=payload, simulated=False,
                              payload_sha256=sha256_hex(source.read_bytes()))
    store.insert_document(legacy)
    assert document_asset_bindings(store, store.get_document("doc_legacy")) == expected
    new_id = register_document(store, settings, source, fictional=True)
    assert store.get_document(new_id).parse_payload["asset_bindings"] == expected
    assert len([p for p in settings.assets_dir.iterdir() if p.suffix == ".png"]) == 2
    assert "asset_bindings" not in store.get_document("doc_legacy").parse_payload


def test_missing_explicit_binding_does_not_fall_back_to_global_assets(env, tmp_path):
    from brflow.pipeline.ingest import document_asset_bindings

    store, _, settings, _ = env
    source = docxkit.build_manual(tmp_path / "manual.docx")
    did = register_document(store, settings, source, fictional=True)
    document = store.get_document(did)
    document.parse_payload["asset_bindings"].clear()
    with pytest.raises(ArtifactError, match="绑定缺失"):
        document_asset_bindings(store, document)


def test_reusing_same_content_cannot_change_asset_permissions(env):
    from brflow.pipeline.ingest import _register_asset_file

    store, _, settings, _ = env
    data = b"fictional image content for ACL test"
    aid = _register_asset_file(store, settings, data, rel_name="public.png", kind="image",
                               origin=AssetOrigin.REAL, source_ref={}, access_labels=["general"])
    with pytest.raises(ArtifactError, match="权限标签"):
        _register_asset_file(store, settings, data, rel_name="restricted.png", kind="image",
                             origin=AssetOrigin.REAL, source_ref={}, access_labels=["blinded_sim"])
    assert store.get_asset(aid).access_labels == ["general"]
    assert not (settings.assets_dir / "restricted.png").exists()
