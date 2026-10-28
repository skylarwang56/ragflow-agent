"""真实 DOCX 本地解析测试（W1：build_payload 结构/损坏拒绝/确定性划分/locator）。

对应计划：docs/superpowers/plans/2026-10-28-brflow-web-workbench.md 批次 W1；
边界依据：AGENTS.md §5（库名≠能力，先实测后依赖）、P1 计划 Review Focus #1/#5。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.adapters.localparse.docx_parser import (  # noqa: E402
    _classify_media,
    build_payload,
    parse_docx,
)
from brflow.errors import ArtifactError  # noqa: E402


@pytest.fixture()
def manual(tmp_path) -> Path:
    return docxkit.build_manual(tmp_path / "虚构手册.docx")


def test_payload_top_level(manual):
    payload = build_payload(manual)
    assert payload["simulated"] is False
    assert payload["document"]["format"] == "docx"
    assert payload["document"]["filename"] == "虚构手册.docx"
    assert payload["document"]["label"] == "general"
    json.dumps(payload, ensure_ascii=False)  # 载荷必须可整体 JSON 化（parse_payload 存储）


def test_sections_follow_heading_structure(manual):
    payload = build_payload(manual)
    h1 = [s for s in payload["sections"] if s["level"] == 1]
    assert [s["heading"] for s in h1] == ["受试者数据查询流程（虚构）", "数据导出流程（虚构）"]
    assert payload["document"]["title"] == "受试者数据管理系统操作手册（虚构示例）"
    first = h1[0]
    assert first["id"].startswith("sec_")
    assert "本流程用于按条件查询受试者数据" in first["text"]
    assert first["context"] == ""  # 一级标题无父章节
    assert h1[1]["context"] == ""  # 父章节只有文档标题，不计入章节路径
    # 文档级说明段落归入隐含章节（首个 section，level 0）
    assert payload["sections"][0]["level"] == 0
    assert docxkit.FICTIONAL_NOTICE in payload["sections"][0]["text"]


def test_images_extracted_with_locator(manual):
    payload, blobs = parse_docx(manual)
    assert len(payload["images"]) == 2
    refs = {img["asset_ref"] for img in payload["images"]}
    assert all(ref.endswith(".png") for ref in refs)
    by_ref = {img["asset_ref"]: img for img in payload["images"]}
    img1 = next(img for img in payload["images"] if img["section_id"] == "sec_002")
    img2 = next(img for img in payload["images"] if img["section_id"] == "sec_003")
    assert set(by_ref) == {img1["asset_ref"], img2["asset_ref"]}
    for img in (img1, img2):
        loc = img["source_locator"]
        assert loc["type"] == "docx_paragraph"
        assert isinstance(loc["paragraph_index"], int)
        assert loc["heading_path"] == ["受试者数据查询流程（虚构）"] if img is img1 else True
        assert img["access_labels"] == ["general"]
        # 不编造图片理解：OCR/视觉描述留空，由检查界面与后续真实视觉补齐
        assert not img.get("ocr_text")
        assert img.get("vision_description", "") == ""
    assert set(blobs) == {img1["asset_ref"], img2["asset_ref"]}
    assert all(v.startswith(b"\x89PNG") for v in blobs.values())


def test_proposed_objects_deterministic_split(manual):
    payload = build_payload(manual)
    objs = payload["proposed_objects"]
    steps = [o for o in objs if o["otype"] == "step"]
    procs = [o for o in objs if o["otype"] == "process"]
    assert len(steps) == 5
    assert len(procs) == 2
    p1 = procs[0]
    assert p1["title"] == "受试者数据查询流程（虚构）"
    assert [r["position"] for r in p1["relations"]] == [1, 2, 3]
    assert len({r["step_key"] for r in p1["relations"]}) == 3
    # 配图归属：步骤段落内的图片归该步骤
    s2 = next(o for o in steps if o["title"].startswith("步骤2 输入查询条件"))
    assert len(s2["image_refs"]) == 1
    # 来源 locator：类型化段落定位 + heading 路径 + 正文摘录哈希
    assert s2["source"]["locator"]["type"] == "docx_paragraph"
    assert s2["source"]["locator"]["heading_path"] == ["受试者数据查询流程（虚构）"]
    # 表格按行转竖线分隔文本，落在其后的最后一个步骤正文里
    last_step = steps[-1]
    assert "|格式|说明|" in last_step["body"]
    assert "|XLS|表格文件（虚构）|" in last_step["body"]


def test_provenance_recorded(manual):
    payload = build_payload(manual)
    prov = payload["provenance"]
    assert prov["parser"] == "localparse-docx"
    assert prov["library"] == "python-docx"
    assert prov["library_version"]


def test_corrupt_docx_rejected(tmp_path):
    with pytest.raises(ArtifactError, match="损坏"):
        build_payload(docxkit.corrupt_docx(tmp_path / "bad.docx"))


def test_not_zip_rejected(tmp_path):
    with pytest.raises(ArtifactError, match="DOCX"):
        build_payload(docxkit.not_zip_docx(tmp_path / "fake.docx"))


def test_missing_file_rejected(tmp_path):
    with pytest.raises(ArtifactError, match="不存在"):
        build_payload(tmp_path / "nope.docx")


def test_no_heading_document_single_section(tmp_path):
    payload = build_payload(docxkit.build_no_heading(tmp_path / "noh.docx"))
    assert len(payload["sections"]) == 1
    steps = [o for o in payload["proposed_objects"] if o["otype"] == "step"]
    assert len(steps) == 1
    # 唯一步骤不足以构成流程（step<2 不升级 process）
    assert [o for o in payload["proposed_objects"] if o["otype"] == "process"] == []


def test_media_classifier_whitelist():
    assert _classify_media(b"\x89PNG\r\n\x1a\n" + b"x" * 8) == ".png"
    assert _classify_media(b"\xff\xd8\xff\xe0" + b"x" * 8) == ".jpg"
    assert _classify_media(b"GIF89a" + b"x" * 8) == ".gif"
    assert _classify_media(b"BM" + b"\x00" * 10) == ".bmp"
    assert _classify_media(b"\x00\x00\x00\x00") is None
    assert _classify_media(b"PK\x03\x04notimage") is None
