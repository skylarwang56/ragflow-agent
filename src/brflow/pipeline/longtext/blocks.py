"""来源块提取（P2-A）：解析载荷 → 文档内来源块序。

递归顺序（P2 计划 §4.2 步骤2）：章节 → 段落 → 表格行组 → 句子 → 最后带偏移量硬切。
块序（``block_id`` 顺序，0 起）即冻结契约 ``BatchRange`` 语义中的"解析器确定的
文档内块序"；同载荷逐字节确定，可作批次输入指纹的稳定依据。

边界：
- 保留来源 ID（owner_key/section_id）、定位（paragraph_index/heading_path/字符偏移）、
  标题路径、图注/图片关系（asset_ref + anchor_block_id）与文档顺序；
- **逐项保留来源适用条件（applicability）与权限标签（access_labels）**（OBS-A-003）：
  不得替换为默认值；来源块缺失权限标签时明确拒绝（AGENTS.md §11.1 默认拒绝精神），
  不静默按 general 放行；
- 表头只被首个行组拥有一次，后续行组以只读 ``context_header`` 携带，不重复拥有；
- 图片字节绝不进入块文本（``text=""``），仅登记 asset_ref 与锚点；
- 纯确定性函数：不调用模型、不落盘、不静默截断。
"""
from __future__ import annotations

import re

from ...errors import BrflowError

_SENTENCE_RE = re.compile(r"[^。！？；!?;]+[。！？；!?;]?")

SECTION_OBJECT_TYPES = ("process", "section")


class SourceBlockError(BrflowError):
    """来源块构造失败：来源元数据不完整时明确拒绝，不静默补默认值。"""


def _sentence_spans(line: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _SENTENCE_RE.finditer(line)]


def _unit_labels(obj: dict, *, kind: str) -> tuple[list[str], dict]:
    """透传来源权限标签与适用条件；权限标签缺失/为空 → 明确拒绝。"""
    labels = obj.get("access_labels")
    if not isinstance(labels, list) or not labels:
        key = obj.get("key") or obj.get("asset_ref") or "<未命名来源>"
        raise SourceBlockError(
            f"来源对象 {key}（{kind}）缺少权限标签（access_labels 为空或缺失）；"
            "不静默按 general 放行，请检查解析载荷。")
    applicability = obj.get("applicability")
    return list(labels), dict(applicability) if isinstance(applicability, dict) else {}


def _ordered_units(parsed: dict) -> list[dict]:
    """章节优先分组：每节 = 节级对象（process/section）+ 步骤对象（按段序）。"""
    objects = parsed.get("proposed_objects", []) or []
    by_section: dict[str, dict] = {}
    order: list[str] = []
    for obj in objects:
        sid = (obj.get("source") or {}).get("section_id") or ""
        if sid not in by_section:
            by_section[sid] = {"section_objs": [], "steps": []}
            order.append(sid)
        bucket = by_section[sid]
        if obj.get("otype") in SECTION_OBJECT_TYPES:
            bucket["section_objs"].append(obj)
        else:
            bucket["steps"].append(obj)
    claimed_refs = {ref for obj in objects for ref in obj.get("image_refs", []) or []}
    orphan_images: dict[str, list[dict]] = {}
    for img in parsed.get("images", []) or []:
        if img.get("asset_ref") and img["asset_ref"] not in claimed_refs:
            orphan_images.setdefault(img.get("section_id") or "", []).append(img)
    units: list[dict] = []
    for sid in order:
        bucket = by_section[sid]
        section_objs = sorted(bucket["section_objs"], key=lambda o: o.get("key", ""))
        steps = sorted(
            bucket["steps"],
            key=lambda o: ((o.get("source") or {}).get("locator") or {}).get("paragraph_index", 0))
        for obj in section_objs + steps:
            locator = (obj.get("source") or {}).get("locator") or {}
            labels, applicability = _unit_labels(obj, kind=obj.get("otype") or "object")
            units.append({
                "owner_key": obj.get("key", ""),
                "section_id": sid,
                "heading_path": list(locator.get("heading_path") or []),
                "paragraph_index": locator.get("paragraph_index"),
                "lines": [ln for ln in (obj.get("body") or "").split("\n") if ln.strip()],
                "image_refs": list(obj.get("image_refs") or []),
                "access_labels": labels, "applicability": applicability,
            })
        for img in orphan_images.get(sid, []):
            labels, applicability = _unit_labels(img, kind="orphan_image")
            units.append({
                "owner_key": "",
                "section_id": sid,
                "heading_path": list((img.get("source_locator") or {}).get("heading_path") or []),
                "paragraph_index": (img.get("source_locator") or {}).get("paragraph_index"),
                "lines": [],
                "image_refs": [img["asset_ref"]],
                "access_labels": labels, "applicability": applicability,
                "orphan_image": img,
            })
    return units


def _unit_blocks(unit: dict, start_index: int, *, max_para_chars: int,
                 hard_slice_chars: int, table_rows_per_block: int) -> list[dict]:
    blocks: list[dict] = []

    def _push(kind: str, text: str, *, cs: int, ce: int, context_header=None) -> None:
        blocks.append({
            "block_id": f"blk_{start_index + len(blocks):05d}",
            "kind": kind, "text": text, "char_start": cs, "char_end": ce,
            "paragraph_index": unit["paragraph_index"],
            "heading_path": list(unit["heading_path"]),
            "section_id": unit["section_id"], "owner_key": unit["owner_key"],
            "access_labels": list(unit["access_labels"]),
            "applicability": dict(unit["applicability"]),
            "asset_ref": None, "anchor_block_id": None, "context_header": context_header,
        })

    table_run: list[str] = []

    def _flush_table() -> None:
        if not table_run:
            return
        header, rows = table_run[0], table_run[1:]
        for gi in range(0, max(len(rows), 1), table_rows_per_block):
            chunk = rows[gi:gi + table_rows_per_block]
            if not chunk and gi > 0:
                break
            text = "\n".join(([header] if gi == 0 else []) + chunk)
            _push("table_rows", text, cs=0, ce=len(text),
                  context_header=None if gi == 0 else header)
        table_run.clear()

    for line in unit["lines"]:
        if line.startswith("|"):
            table_run.append(line)
            continue
        _flush_table()
        if len(line) <= max_para_chars:
            _push("paragraph", line, cs=0, ce=len(line))
            continue
        for cs, ce in _sentence_spans(line):
            if ce - cs <= max_para_chars:
                _push("sentence", line[cs:ce], cs=cs, ce=ce)
                continue
            for hs in range(cs, ce, hard_slice_chars):
                he = min(hs + hard_slice_chars, ce)
                _push("hard_slice", line[hs:he], cs=hs, ce=he)
    _flush_table()

    anchor = blocks[-1]["block_id"] if blocks else None
    for ref in unit["image_refs"]:
        blocks.append({
            "block_id": f"blk_{start_index + len(blocks):05d}",
            "kind": "image", "text": "", "char_start": 0, "char_end": 0,
            "paragraph_index": unit["paragraph_index"],
            "heading_path": list(unit["heading_path"]),
            "section_id": unit["section_id"], "owner_key": unit["owner_key"],
            "access_labels": list(unit["access_labels"]),
            "applicability": dict(unit["applicability"]),
            "asset_ref": ref, "anchor_block_id": anchor, "context_header": None,
        })
    return blocks


def build_source_blocks(parsed: dict, *, max_para_chars: int = 1500,
                        hard_slice_chars: int = 800,
                        table_rows_per_block: int = 20) -> list[dict]:
    """解析载荷 → 来源块列表（确定性；不调用模型）。"""
    blocks: list[dict] = []
    for unit in _ordered_units(parsed):
        blocks.extend(_unit_blocks(unit, len(blocks), max_para_chars=max_para_chars,
                                   hard_slice_chars=hard_slice_chars,
                                   table_rows_per_block=table_rows_per_block))
    return blocks


def block_evidence(block: dict) -> dict:
    """来源块 → source_evidence 条目（QwenText 严格校验同形的最小证据）。"""
    locator = {"type": "docx_block", "block_id": block["block_id"],
               "kind": block["kind"], "char_start": block["char_start"],
               "char_end": block["char_end"], "owner_key": block["owner_key"]}
    if block.get("paragraph_index") is not None:
        locator["paragraph_index"] = block["paragraph_index"]
    if block.get("context_header") is not None:
        locator["context_header_readonly"] = block["context_header"]
    return {"key": block["block_id"], "body": block["text"],
            "applicability": dict(block.get("applicability") or {}),
            "access_labels": list(block.get("access_labels") or []),
            "source": {"locator": locator, "section_id": block["section_id"],
                       "heading_path": list(block["heading_path"]),
                       "asset_ref": block.get("asset_ref")}}
