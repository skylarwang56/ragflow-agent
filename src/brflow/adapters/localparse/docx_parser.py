"""真实 DOCX 本地解析（P1 批次 2 · 决策 D1：导入期确定性解析，无模型）。

边界（AGENTS.md §5/§7、P1 计划 Review Focus #1/#5、用户启动 Prompt §五）：
- 解析是确定性库操作（python-docx），不联网、不调用模型；proposed_objects 来自
  确定性结构规则（标题分层 + 步骤模式识别），属"规则建议"而非模型语义理解，
  由检查界面人工修正——页面与交付文档必须如实标注，不得冒充真实语义划分；
- 不编造图片理解：ocr_text / vision_description 留空（视觉理解当前为模拟适配器，
  批次 3 授权后替换）；
- 非白名单/无法识别的嵌入媒体不假装提取：记录进 payload["skipped_media"]，如实呈现；
- 损坏文件（伪 zip / 截断 / 非 DOCX 结构）→ ArtifactError，绝不产出半批载荷；
- 图片经关系（relationship）取 blob，不经过 zip 路径拼装，无路径穿越面。

载荷与 P0 演示载荷同构（pipeline 不改形），locator 约定：
  {"type": "docx_paragraph", "paragraph_index": N, "heading_path": [...]}
"""
from __future__ import annotations

import re
from pathlib import Path

import docx
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from ... import __version__
from ...errors import ArtifactError

_MAGIC_PNG = b"\x89PNG\r\n\x1a\n"
_MAGIC_JPEG = b"\xff\xd8\xff"
_MAGIC_GIF = (b"GIF87a", b"GIF89a")
_MAGIC_BMP = b"BM"

# 步骤模式：中文"步骤N / 第N步"、西文序号"N. / N、"
_STEP_RE = re.compile(r"^\s*(?:步骤\s*\d+|第\s*[0-9一二三四五六七八九十百]+\s*步|[0-9]{1,2}\s*[.、、])")
# 标题样式：python-docx 默认模板为 "Heading N"；中文 Word 模板为 "标题 N"
_HEADING_RE = re.compile(r"^(?:Heading|标题)\s*(\d+)$", re.IGNORECASE)
_TITLE_STYLES = {"title", "标题"}


def _classify_media(blob: bytes) -> str | None:
    """按魔数判定可提取的图片类型（扩展名白名单 + 魔数双校验）。"""
    if blob.startswith(_MAGIC_PNG):
        return ".png"
    if blob.startswith(_MAGIC_JPEG):
        return ".jpg"
    if blob.startswith(_MAGIC_GIF[0]) or blob.startswith(_MAGIC_GIF[1]):
        return ".gif"
    if blob.startswith(_MAGIC_BMP):
        return ".bmp"
    return None


def _iter_blocks(document):
    """按文档顺序产出段落与表格（python-docx 的 paragraphs/tables 是两个序列，
    顺序重建必须遍历 body 子元素）。"""
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, document)
        elif child.tag == qn("w:tbl"):
            yield Table(child, document)


def _paragraph_media(paragraph, document_part) -> list[tuple[str, bytes]]:
    """段落内嵌图片：a:blip → r:embed → 关系部件 blob（不拼 zip 路径）。"""
    out: list[tuple[str, bytes]] = []
    for blip in paragraph._element.findall(".//" + qn("a:blip")):
        rid = blip.get(qn("r:embed"))
        if not rid:
            continue
        part = document_part.related_parts.get(rid)
        if part is None:
            continue
        out.append((str(part.partname), part.blob))
    return out


def _table_lines(table: Table) -> list[str]:
    """表格 → 竖线分隔行（"|c1|c2|"），导出侧按同约定还原为 DOCX 表格。"""
    lines = []
    for row in table.rows:
        cells = [cell.text.strip().replace("|", "/") for cell in row.cells]
        lines.append("|" + "|".join(cells) + "|")
    return lines


def _step_title(text: str) -> str:
    """步骤标题 = 首个冒号/全角冒号前的前缀（无冒号取前 24 字）。"""
    for sep in ("：", ":"):
        idx = text.find(sep)
        if 0 < idx <= 40:
            return text[:idx].strip()
    return text[:24].strip()


# 多级数字编号前缀（如 1.1、2.1.1）；单级"1. "属步骤序号，不参与主题边界判定
_NUM_PREFIX_RE = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})+)(?:\s|：|:|、|（|\(|$)")


def _number_prefix(text: str) -> tuple[int, ...] | None:
    match = _NUM_PREFIX_RE.match(text)
    if match is None:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def _boundary_warnings(sections: list[dict], steps: list[dict]) -> list[dict]:
    """未用标题样式的疑似主题边界（确定性规则建议，非语义理解、非自动拆分）。

    章节标题带多级编号时，检查其下步骤行的编号：层级不深于章节标题（兄弟级）
    或编号前缀与章节脱节 → 提示"疑似独立业务主题被并入"。只产可见警告供检查
    界面人工确认/拆分；不改划分结果，不宣称自动识别任意业务主题。
    """
    by_section: dict[str, list[dict]] = {}
    for st in steps:
        by_section.setdefault(st["section_id"], []).append(st)
    warnings: list[dict] = []
    for sec in sections:
        base = _number_prefix(sec["heading"])
        if base is None:
            continue
        for st in by_section.get(sec["id"], []):
            comps = _number_prefix(st["title"])
            if comps is None:
                continue
            if len(comps) <= len(base):
                rule, message = "possible_unstyled_theme", (
                    f"编号层级不深于所属章节“{sec['heading']}”，"
                    "疑似未使用标题样式的独立业务主题被并入本章节")
            elif comps[:len(base)] != base:
                # 完整前缀比较（独立复核缺口2）：如章节 2.1 下出现 2.2.1——
                # 深于章节但 (2,2)≠(2,1)，同级其他分支疑似被并入；
                # 旧规则只比第一段数字（comps[0]==base[0]）会漏报
                rule, message = "numbering_mismatch", (
                    f"编号前缀“{'.'.join(str(c) for c in comps)}”与所属章节"
                    f"“{sec['heading']}”的编号前缀不一致，"
                    "疑似其他主题的内容被并入本章节")
            else:
                continue
            warnings.append({
                "section_id": sec["id"], "step_key": st["key"],
                "paragraph_index": st["para_idx"],
                "heading_path": list(st["heading_path"]),
                "title": st["title"], "rule": rule, "message": message,
                "needs_manual_split": True})
    return warnings


def parse_docx(source: Path) -> tuple[dict, dict[str, bytes]]:
    """解析 DOCX → (P0 同构载荷, {asset_ref: 图片字节})。

    返回的载荷不含任何二进制（可整体 JSON 化入库）；图片字节仅供导入方
    复制登记为 REAL 资产。
    """
    if not source.is_file():
        raise ArtifactError(f"资料文件不存在：{source}")
    if not source.read_bytes().startswith(b"PK\x03\x04"):
        raise ArtifactError(f"不是有效的 DOCX（zip 格式）文件：{source.name}")
    try:
        document = docx.Document(str(source))
    except Exception as exc:  # BadZipFile / ValueError / KeyError 等均属损坏形态
        raise ArtifactError(
            f"DOCX 解析失败（文件可能损坏或非 Word 结构）：{source.name}"
            f"（{exc.__class__.__name__}: {exc}）") from exc

    doc_part = document.part
    title = ""
    sections: list[dict] = []  # {id, heading, level, text, context, images, para_idx}
    steps: list[dict] = []  # {key, title, body, images, section_id, para_idx, heading_path}
    media: list[dict] = []  # payload images 条目
    blobs: dict[str, bytes] = {}
    skipped: list[dict] = []
    heading_path: list[tuple[int, str]] = []
    current_section: dict | None = None
    current_step: dict | None = None
    img_seq = 0

    def _ensure_implicit_section() -> dict:
        nonlocal current_section
        if current_section is None:
            current_section = {
                "id": f"sec_{len(sections) + 1:03d}", "heading": title or "（未命名章节）",
                "level": 0, "text": "", "context": "",
                "images": [], "para_idx": -1,
                "heading_path": [t for _, t in heading_path]}
            sections.append(current_section)
        return current_section

    para_index = -1
    for block in _iter_blocks(document):
        para_index += 1
        if isinstance(block, Table):
            target = current_step if current_step is not None else _ensure_implicit_section()
            target["body" if current_step is not None else "text"] += \
                "".join(line + "\n" for line in _table_lines(block))
            continue
        text = block.text.strip()
        style_name = (block.style.name if block.style is not None else "") or ""
        if style_name.lower() in _TITLE_STYLES:
            title = title or text
            continue
        heading_match = _HEADING_RE.match(style_name)
        if heading_match:
            level = int(heading_match.group(1))
            while heading_path and heading_path[-1][0] >= level:
                heading_path.pop()
            heading_path.append((level, text))
            current_step = None
            current_section = {
                "id": f"sec_{len(sections) + 1:03d}", "heading": text, "level": level,
                "text": "",
                "context": " / ".join(t for _, t in heading_path[:-1]),
                "images": [], "para_idx": para_index,
                "heading_path": [t for _, t in heading_path]}
            sections.append(current_section)
            continue
        media_hits = _paragraph_media(block, doc_part)
        image_refs: list[str] = []
        for partname, blob in media_hits:
            ext = _classify_media(blob)
            if ext is None:
                skipped.append({"part": partname, "reason": "非白名单图片格式（按魔数判定）"})
                continue
            img_seq += 1
            ref = f"img_{img_seq:02d}{ext}"
            blobs[ref] = blob
            image_refs.append(ref)
            section_id = _ensure_implicit_section()["id"]
            media.append({
                "asset_ref": ref, "section_id": section_id,
                "ocr_text": None, "vision_description": "",
                "source_locator": {"type": "docx_paragraph", "paragraph_index": para_index,
                                   "heading_path": list(current_section["heading_path"])},
                "access_labels": ["general"]})
        if not text and not image_refs:
            continue
        # 图片结构归属：归入当前内容目标（新步骤/进行中步骤/章节），且只归属一次。
        # 修复（交付A）：①步骤标题行后的正文段与步骤后独立图片段的图片归入该步骤
        # （旧实现只挂章节/流程层，丢失步骤归属）；②普通章节图片只追加一次（旧实现
        # media 预挂 + 正文路径再追加，同 ref 重复出现导致导出重复展示）。
        if text and _STEP_RE.match(text):
            current_step = {
                "key": f"S{len(steps) + 1}", "title": _step_title(text), "body": "",
                "images": [], "section_id": _ensure_implicit_section()["id"],
                "para_idx": para_index,
                "heading_path": list(current_section["heading_path"])}
            steps.append(current_step)
        target = current_step if current_step is not None else _ensure_implicit_section()
        body_key = "body" if current_step is not None else "text"
        if text:
            target[body_key] += text + "\n"
        target["images"].extend(image_refs)

    # ---- proposed_objects：确定性结构划分（规则建议，非模型语义理解）----
    proposed: list[dict] = []
    section_of: dict[str, dict] = {s["id"]: s for s in sections}
    steps_by_section: dict[str, list[dict]] = {}
    for st in steps:
        steps_by_section.setdefault(st["section_id"], []).append(st)
    used_step_keys = {st["key"] for st in steps}
    process_counter = 0
    plain_counter = 0
    for sec in sections:
        sec_steps = steps_by_section.get(sec["id"], [])
        claimed_images = {img for st in sec_steps for img in st["images"]}
        if sec_steps and sec["level"] > 0:
            process_counter += 1
            proposed.append({
                "otype": "process", "key": f"P{process_counter}",
                "title": sec["heading"],
                "body": sec["text"].strip(),
                "image_refs": [i for i in sec["images"] if i not in claimed_images],
                "applicability": {}, "access_labels": ["general"],
                "source": {"locator": {"type": "docx_paragraph",
                                       "paragraph_index": sec["para_idx"],
                                       "heading_path": list(sec["heading_path"])},
                           "section_id": sec["id"]},
                "relations": [{"step_key": st["key"], "position": pos, "conditions": {}}
                              for pos, st in enumerate(sec_steps, start=1)]})
        else:
            plain_counter += 1
            proposed.append({
                "otype": "section", "key": f"C{plain_counter}",
                "title": sec["heading"], "body": (sec["text"] + "\n").strip(),
                "image_refs": list(sec["images"]),
                "applicability": {}, "access_labels": ["general"],
                "source": {"locator": {"type": "docx_paragraph",
                                       "paragraph_index": max(sec["para_idx"], 0),
                                       "heading_path": list(sec["heading_path"])},
                           "section_id": sec["id"]}})
    for st in steps:
        proposed.append({
            "otype": "step", "key": st["key"], "title": st["title"],
            "body": st["body"].strip(), "image_refs": list(st["images"]),
            "applicability": {}, "access_labels": ["general"],
            "source": {"locator": {"type": "docx_paragraph",
                                   "paragraph_index": st["para_idx"],
                                   "heading_path": st["heading_path"]},
                       "section_id": st["section_id"]}})

    payload = {
        "simulated": False,
        "document": {"filename": source.name, "format": "docx",
                     "title": title or source.stem, "label": "general"},
        "sections": [{"id": s["id"], "heading": s["heading"], "level": s["level"],
                      "text": s["text"], "context": s["context"]} for s in sections],
        "images": media,
        "proposed_objects": proposed,
        "provenance": {"parser": "localparse-docx", "parser_version": __version__,
                       "library": "python-docx", "library_version": docx.__version__,
                       "mode": "deterministic_rules"},
    }
    if skipped:
        payload["skipped_media"] = skipped
    boundary_warnings = _boundary_warnings(sections, steps)
    if boundary_warnings:
        payload["boundary_warnings"] = boundary_warnings
    assert not used_step_keys - {st["key"] for st in steps}  # 防御：key 生成即登记
    return payload, blobs


def build_payload(source: Path) -> dict:
    """仅返回载荷（不含图片字节）；测试与只读探查用。"""
    payload, _blobs = parse_docx(source)
    return payload

