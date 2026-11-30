"""交付A：解析归属/图片重复/边界警告回归（执行单 §7/§14.4、§15.1 事实）。

红先绿后修复的三类已证实缺陷：
1. 步骤正文段落内与步骤后独立图片段的图片没有归属到该步骤（丢失结构归属）；
2. 普通章节文本段落内的图片引用被重复追加（同一 ref 出现两次 → 重复展示）；
3. 未使用标题样式的疑似新业务主题被默默并入前一章节（需可见边界警告，
   人工拆分仍是最终关口——规则模式不宣称自动识别任意主题）。

同时锁定既有正确行为（账号申请两子节同对象、跨主题不串图、原图保留不换图、
同名章节不自动合并）。全部内容虚构并显式标注；不读取任何真实业务资料。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.adapters.localparse.docx_parser import (  # noqa: E402
    build_payload,
    parse_docx,
)

ACC_TITLE = "1.1 账号申请（虚构）"
NOIMG_TITLE = "1.2 无图主题（虚构）"
ACT_TITLE = "2.1 数据激活（虚构）"
ORDER_TITLE = "2.2 一键下单（虚构）"
SAME_TITLE = "3.1 同名章节（虚构）"
APPENDIX_TITLE = "4.1 附录说明（虚构）"
UNSTYLED_TITLE = "1.9 未用标题样式的疑似新主题"


def _embed_png(run, png_path: Path) -> None:
    run.add_picture(str(png_path))


def build_delivery_a_manual(path: Path) -> Path:
    """交付A虚构手册：账号申请（两子节+一图+角色/并行/抄送条件）、无图主题、
    数据激活（步骤后独立图片段）、样式正常的新主题、同名章节两份、
    带图附录（普通章节图片重复缺陷样本）、未用标题样式的疑似新主题行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    png_a = docxkit.make_png(path.parent / "sample_a.png", "模板入口示意（虚构）")
    png_b = docxkit.make_png(path.parent / "sample_b.png", "激活请求示意（虚构）")
    png_c = docxkit.make_png(path.parent / "sample_c.png", "附录示意图（虚构）")

    from docx import Document

    doc = Document()
    doc.add_heading("虚构系统操作手册（交付A样例）", level=0)
    doc.add_paragraph("本手册为会话A自建虚构样例，仅用于解析与排序回归测试。")

    doc.add_heading(ACC_TITLE, level=1)
    doc.add_paragraph("本节说明账号申请流程（虚构）。仅指定项目角色可发起申请（角色限制·虚构）。")
    doc.add_paragraph("1.1.1 统一收集用户信息并申请账户：汇总操作者信息后发送申请邮件，"
                      "需抄送项目管理员（虚构）。可与中心申请同时提交（并行条件·虚构）。")
    doc.add_paragraph("1.1.2 模板获取：中心和用户新增用模板经系统下载路径获取（虚构）。")
    p_a = doc.add_paragraph("下图展示模板入口（虚构）。图注：下载模板入口"
                            "（图注与图片内容的来源一致性待人工核对·虚构）。")
    _embed_png(p_a.add_run(), png_a)

    doc.add_heading(NOIMG_TITLE, level=1)
    doc.add_paragraph("本主题不包含任何图片（虚构）。")

    doc.add_heading(ACT_TITLE, level=1)
    doc.add_paragraph("2.1.1 提交激活请求：在激活页面提交请求（虚构）。")
    p_b = doc.add_paragraph()  # 步骤后独立图片段（无文字）
    _embed_png(p_b.add_run(), png_b)
    doc.add_paragraph("2.1.2 确认激活结果：查看激活回执（虚构）。")
    # 未使用 Heading 样式的疑似新主题行（对应真实样本"激活正文并入后续主题"的
    # 场景；确定性规则只能标记，不能自动拆分，人工拆分仍是最终关口）
    doc.add_paragraph(f"{UNSTYLED_TITLE}：该行未使用标题样式（虚构）。")

    doc.add_heading(ORDER_TITLE, level=1)
    doc.add_paragraph("本主题使用标题样式，独立成节（虚构）。")

    doc.add_heading(SAME_TITLE, level=1)
    doc.add_paragraph("版本甲内容（虚构）。")
    doc.add_heading(SAME_TITLE, level=1)
    doc.add_paragraph("版本乙内容（虚构）。")

    doc.add_heading(APPENDIX_TITLE, level=1)
    p_c = doc.add_paragraph("附录说明正文，附示意图（虚构）。")
    _embed_png(p_c.add_run(), png_c)

    doc.save(str(path))
    return path


@pytest.fixture()
def manual(tmp_path) -> Path:
    return build_delivery_a_manual(tmp_path / "交付A虚构手册.docx")


def _step(payload, prefix: str) -> dict:
    return next(o for o in payload["proposed_objects"]
                if o["otype"] == "step" and o["title"].startswith(prefix))


def _plain(payload, title: str) -> dict:
    return next(o for o in payload["proposed_objects"]
                if o["otype"] == "section" and o["title"] == title)


def _process(payload, title: str) -> dict:
    return next(o for o in payload["proposed_objects"]
                if o["otype"] == "process" and o["title"] == title)


# ---- 账号申请：两子节同对象 + 完整正文/条件保留（既有正确行为回归锁）----

def test_account_application_two_subsections_in_one_section(manual):
    payload = build_payload(manual)
    secs = [s for s in payload["sections"] if s["heading"] == ACC_TITLE]
    assert len(secs) == 1, "账号申请必须保持为一个完整业务章节（不按子节重划）"
    sub_steps = [o for o in payload["proposed_objects"] if o["otype"] == "step"
                 and (o["title"].startswith("1.1.1") or o["title"].startswith("1.1.2"))]
    assert len(sub_steps) == 2
    assert {s["source"]["section_id"] for s in sub_steps} == {secs[0]["id"]}
    joined = secs[0]["text"] + "".join(s["body"] for s in sub_steps)
    assert "仅指定项目角色可发起申请" in joined   # 角色限制保留在正文（不编造 applicability）
    assert "可与中心申请同时提交" in joined       # 并行条件保留（不推导执行先后依赖）
    assert "抄送项目管理员" in joined
    for s in sub_steps:
        assert s["applicability"] == {}           # 无来源的角色字段不得凭空结构化


# ---- 缺陷1：步骤内图片归属 ----

def test_step_body_paragraph_image_belongs_to_step(manual):
    """步骤标题行之后的正文段落内图片：必须归属该步骤（旧代码丢失）。"""
    payload = build_payload(manual)
    s2 = _step(payload, "1.1.2")
    assert len(s2["image_refs"]) == 1, "步骤正文段内的图片必须归入该步骤"


def test_image_only_paragraph_after_step_belongs_to_step(manual):
    """步骤后独立图片段：必须归属该步骤，且不再重复出现在章节/流程层。"""
    payload = build_payload(manual)
    s21 = _step(payload, "2.1.1")
    assert len(s21["image_refs"]) == 1, "步骤后独立图片段必须归入该步骤"
    proc = _process(payload, ACT_TITLE)
    assert proc["image_refs"] == [], "已归属步骤的图片不得在流程层重复出现"
    s22 = _step(payload, "2.1.2")
    assert s22["image_refs"] == [], "图片不得串到后续步骤"


# ---- 缺陷2：普通章节图片引用重复追加 ----

def test_plain_section_image_reference_not_duplicated(manual):
    payload = build_payload(manual)
    appendix = _plain(payload, APPENDIX_TITLE)
    assert len(appendix["image_refs"]) == 1, \
        f"普通章节图片引用不得重复追加：{appendix['image_refs']}"


def test_export_level_no_duplicate_image_anywhere(manual):
    """全文档任一 proposed 对象的 image_refs 内不得出现重复 ref。"""
    payload = build_payload(manual)
    for obj in payload["proposed_objects"]:
        assert len(obj["image_refs"]) == len(set(obj["image_refs"])), \
            f"{obj['key']} 图片引用重复：{obj['image_refs']}"


# ---- 跨主题不串图 / 原图保留不换图 ----

def test_no_cross_theme_image_mixing(manual):
    payload, blobs = parse_docx(manual)
    media_by_ref = {m["asset_ref"]: m for m in payload["images"]}
    assert len(payload["images"]) == 3
    by_section: dict[str, set[str]] = {}
    for m in payload["images"]:
        by_section.setdefault(m["section_id"], set()).add(m["asset_ref"])
    assert all(len(v) == 1 for v in by_section.values()), "每主题一张图，不得混入其他主题的图"
    acc_id = next(s["id"] for s in payload["sections"] if s["heading"] == ACC_TITLE)
    act_id = next(s["id"] for s in payload["sections"] if s["heading"] == ACT_TITLE)
    app_id = next(s["id"] for s in payload["sections"] if s["heading"] == APPENDIX_TITLE)
    assert set(by_section) == {acc_id, act_id, app_id}
    # 原图字节逐位保留（不按视觉相似度换图/挪图）；理解字段留空（不编造）
    for ref, m in media_by_ref.items():
        assert not m.get("ocr_text")
        assert m.get("vision_description", "") == ""
        assert blobs[ref].startswith(b"\x89PNG")


def test_proposed_image_refs_match_extracted_assets(manual):
    payload, blobs = parse_docx(manual)
    used = {r for o in payload["proposed_objects"] for r in o["image_refs"]}
    assert used <= set(blobs), "对象引用的图片必须来自本次提取的资产"


# ---- 同名章节不自动合并（版本区分交人工/检查）----

def test_same_heading_sections_stay_separate_objects(manual):
    payload = build_payload(manual)
    twins = [o for o in payload["proposed_objects"]
             if o["otype"] == "section" and o["title"] == SAME_TITLE]
    assert len(twins) == 2 and twins[0]["key"] != twins[1]["key"]
    bodies = " ".join(o["body"] for o in twins)
    assert "版本甲内容" in bodies and "版本乙内容" in bodies


# ---- 缺陷3：未用标题样式的主题边界（可见警告，不默默并入）----

def test_boundary_warning_for_unstyled_theme(manual):
    payload = build_payload(manual)
    warns = payload.get("boundary_warnings")
    assert warns, "未用标题样式的疑似新主题必须产生可见边界警告"
    hit = [w for w in warns if w["title"].startswith(UNSTYLED_TITLE)]
    assert len(hit) == 1
    w = hit[0]
    assert w["needs_manual_split"] is True
    assert w["paragraph_index"] >= 0
    assert w["section_id"]


def test_no_false_boundary_warning_for_properly_styled_themes(manual):
    payload = build_payload(manual)
    warns = payload.get("boundary_warnings") or []
    offenders = [w for w in warns if not w["title"].startswith(UNSTYLED_TITLE)]
    assert offenders == [], f"样式正常的主题不得误报：{offenders}"


def test_no_boundary_warning_for_step_numbered_manual(tmp_path):
    """既有虚构手册（步骤N 编号、无数字前缀标题）不得产生边界警告。"""
    payload = build_payload(docxkit.build_manual(tmp_path / "虚构手册.docx"))
    assert not payload.get("boundary_warnings")


# ---- 边界警告：完整章节编号前缀比较（独立复核缺口2）----

def _numbered_section_doc(path: Path, heading: str, lines: list[str]) -> Path:
    from docx import Document

    doc = Document()
    doc.add_heading(heading, level=1)
    for line in lines:
        doc.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def test_boundary_warning_for_sibling_branch_prefix(tmp_path):
    """章节 2.1 下出现 2.2.1 编号行：深于章节但完整前缀 (2,2)≠(2,1)，
    疑似同级其他分支的主题被并入——必须警告（旧规则只比第一段数字，漏报）。"""
    payload = build_payload(_numbered_section_doc(
        tmp_path / "prefix_branch.docx",
        "2.1 虚构主题甲（虚构）",
        ["2.2.1 虚构主题乙的步骤：仅用于边界测试（虚构）。"]))
    warns = payload.get("boundary_warnings")
    assert warns, "同级其他分支编号的内容行必须产生边界警告"
    hit = [w for w in warns if w["title"].startswith("2.2.1")]
    assert len(hit) == 1
    assert hit[0]["rule"] == "numbering_mismatch"
    assert hit[0]["needs_manual_split"] is True


def test_no_warning_for_legal_substep_under_numbered_section(tmp_path):
    """章节 2.1 下的合法子步骤 2.1.1：完整前缀一致，不得报警。"""
    payload = build_payload(_numbered_section_doc(
        tmp_path / "prefix_legal.docx",
        "2.1 虚构主题甲（虚构）",
        ["2.1.1 合法子步骤：正常执行（虚构）。",
         "2.1.2 另一合法子步骤：正常执行（虚构）。"]))
    assert not payload.get("boundary_warnings"), \
        f"合法子步骤不得误报：{payload.get('boundary_warnings')}"
