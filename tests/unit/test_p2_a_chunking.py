"""P2-A 来源块提取与递归分批：顺序/定位/偏移/表格/图文边界/相邻无漏无重叠。

块序即 BatchRange 冻结语义中的"解析器确定的文档内块序"（0 起闭区间）。
全部输入为虚构演示文本，无模型调用。
"""
import json

import pytest

from brflow.knowledge.contracts import BatchRange, batch_manifest_key, batch_result_key
from brflow.pipeline.longtext import (
    ChunkingError,
    LongtextBudget,
    assemble_batch_payload,
    build_source_blocks,
    plan_batches,
    validate_manifest,
)

BUDGET = LongtextBudget()


# ---------------------------------------------------------------------------
# 夹具：与 docx_parser 载荷同构（sections/proposed_objects/images）
# ---------------------------------------------------------------------------


def _section(i, heading_path, lines, image_refs=()):
    body = "\n".join(lines)
    return {
        "otype": "section", "key": f"C{i}", "title": heading_path[-1],
        "body": body, "image_refs": list(image_refs), "applicability": {},
        "access_labels": ["general"],
        "source": {"locator": {"type": "docx_paragraph", "paragraph_index": i,
                               "heading_path": list(heading_path)},
                   "section_id": f"sec_{i:03d}"}}


def _step(no, sid, heading_path, para_idx, lines, image_refs=()):
    body = "\n".join(lines)
    return {
        "otype": "step", "key": f"S{no}", "title": (lines[0] if lines else "")[:24],
        "body": body, "image_refs": list(image_refs), "applicability": {},
        "access_labels": ["general"],
        "source": {"locator": {"type": "docx_paragraph", "paragraph_index": para_idx,
                               "heading_path": list(heading_path)},
                   "section_id": sid}}


def _image(ref, sid, para_idx, heading_path):
    return {"asset_ref": ref, "section_id": sid, "ocr_text": None,
            "vision_description": "",
            "source_locator": {"type": "docx_paragraph", "paragraph_index": para_idx,
                               "heading_path": list(heading_path)},
            "access_labels": ["general"]}


def _parsed(proposed, images=()):
    sections = []
    seen = set()
    for obj in proposed:
        sid = obj["source"]["section_id"]
        if sid not in seen:
            seen.add(sid)
            hp = obj["source"]["locator"]["heading_path"]
            sections.append({"id": sid, "heading": hp[-1], "level": len(hp),
                             "text": "", "context": ""})
    return {"sections": sections, "proposed_objects": proposed, "images": list(images)}


# ---------------------------------------------------------------------------
# T2 来源块提取
# ---------------------------------------------------------------------------


def test_blocks_preserve_order_locators_and_headings():
    parsed = _parsed([
        _section(1, ["第1章（虚构演示）", "1.1 虚构节"], ["段落A。"]),
        _step(1, "sec_001", ["第1章（虚构演示）", "1.1 虚构节"], 5, ["步骤一：做某事（虚构）。"]),
    ])
    blocks = build_source_blocks(parsed)
    assert [b["block_id"] for b in blocks] == ["blk_00000", "blk_00001"]
    assert blocks[0]["kind"] == "paragraph"
    assert blocks[0]["text"] == "段落A。"
    assert blocks[0]["owner_key"] == "C1"
    assert blocks[0]["section_id"] == "sec_001"
    assert blocks[0]["heading_path"] == ["第1章（虚构演示）", "1.1 虚构节"]
    assert blocks[1]["owner_key"] == "S1"
    assert blocks[1]["paragraph_index"] == 5


def test_single_overlong_paragraph_hard_split_with_contiguous_offsets():
    """单个超长段（无句读）：带偏移硬切，终止且不越界（L04）。"""
    text = "虚" * 5000 + "。"
    parsed = _parsed([_section(1, ["第1章"], [text])])
    blocks = build_source_blocks(parsed)
    assert all(b["kind"] == "hard_slice" for b in blocks)
    assert len(blocks) == 7  # ceil(5001 / 800)，有限深度终止
    assert blocks[0]["char_start"] == 0
    assert blocks[-1]["char_end"] == 5001
    for prev, cur in zip(blocks, blocks[1:]):
        assert cur["char_start"] == prev["char_end"]  # 偏移连续、无重叠无遗漏


def test_long_table_row_groups_keep_header_context():
    """长表格：表头只被拥有一次，后续行组以只读表头为上下文（L05）。"""
    rows = ["|表头1|表头2|"] + [f"|r{i:02d}|x|" for i in range(1, 46)]
    parsed = _parsed([_section(1, ["第1章"], ["段落A。"] + rows)])
    blocks = build_source_blocks(parsed)
    groups = [b for b in blocks if b["kind"] == "table_rows"]
    assert len(groups) == 3  # (表头+20) / (20, 只读表头) / (5, 只读表头)
    assert groups[0]["text"].startswith("|表头1|表头2|")
    assert groups[0]["context_header"] is None  # 表头在本组正文中被拥有
    for g in groups[1:]:
        assert g["context_header"] == "|表头1|表头2|"
        assert "|表头1|表头2|" not in g["text"]  # 只读上下文不重复拥有
    owned_rows = "".join(g["text"] + "\n" for g in groups)
    assert owned_rows.count("|r") == 45  # 45 数据行不丢
    assert sum(g["text"].count("\n") + 1 for g in groups) == 46  # 表头1次+45行


def test_image_blocks_follow_owner_text_and_carry_asset_ref():
    """图片块紧随其所属文本块，携带 asset_ref 与锚点（图文跨边界的前提）。"""
    parsed = _parsed(
        [_step(1, "sec_001", ["第1章"], 3, ["步骤一：核对页面（虚构）。"],
               image_refs=["img_01.png"])],
        images=[_image("img_01.png", "sec_001", 4, ["第1章"])])
    blocks = build_source_blocks(parsed)
    assert [b["kind"] for b in blocks] == ["paragraph", "image"]
    img = blocks[1]
    assert img["asset_ref"] == "img_01.png"
    assert img["anchor_block_id"] == blocks[0]["block_id"]
    assert img["text"] == ""  # 图片字节绝不进入块文本
    assert img["heading_path"] == ["第1章"]


# ---------------------------------------------------------------------------
# T3 递归分批（清单级不变量）
# ---------------------------------------------------------------------------


def _manifest_for(parsed, budget=None):
    blocks = build_source_blocks(parsed)
    return blocks, plan_batches(
        blocks, task_id="task_a", document_id="doc_a",
        strategy_version="p2-longtext-v1", prompt_version="p2-prompt-v1",
        model_identifier="qwen3.8-max-0902", budget=budget or BUDGET,
        source_sha256="b" * 64)


def test_manifest_ranges_adjacent_no_gap_no_overlap():
    """清单覆盖 0..N-1 各一次：next.start == prev.end + 1（冻结不变量）。"""
    sec_lines = [f"（虚构演示·行{i:03d}）操作者核对演示数据后继续。" for i in range(400)]
    blocks, manifest = _manifest_for(_parsed([_section(1, ["第1章"], sec_lines)]))
    assert len(manifest["batches"]) > 1
    owned = []
    for prev, cur in zip(manifest["batches"], manifest["batches"][1:]):
        pr, cr = prev.ranges[0], cur.ranges[0]
        assert cr.start_block == pr.end_block + 1
    for batch in manifest["batches"]:
        rng = batch.ranges[0]
        owned.extend(range(rng.start_block, rng.end_block + 1))
    assert owned == list(range(len(blocks)))  # 无漏块、无重叠


def test_overlap_context_is_readonly_and_not_owned():
    """重叠上下文只登记 context_refs，不属于本批拥有范围（L07 结构前提）。"""
    sec_lines = [f"（虚构演示·行{i:03d}）操作者核对演示数据后继续。" for i in range(200)]
    blocks, manifest = _manifest_for(_parsed([_section(1, ["第1章"], sec_lines)]))
    second = manifest["batches"][1]
    first_last = manifest["batches"][0].ranges[0].end_block
    assert second.context_refs == [f"blk_{first_last:05d}"]
    owned_ids = {b["block_id"] for b in blocks[
        second.ranges[0].start_block: second.ranges[0].end_block + 1]}
    assert not (set(second.context_refs) & owned_ids)


def test_image_never_separated_from_anchor_at_batch_boundary():
    """批次边界不得把图片与其锚点文本拆开（图文跨边界）。"""
    anchor_text = "（虚构演示）" * 40  # ~200 字符：正好落在默认目标附近
    parsed = _parsed([_step(1, "sec_001", ["第1章"], 0, [anchor_text],
                            image_refs=["img_01.png"])],
                     images=[_image("img_01.png", "sec_001", 1, ["第1章"])])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=len(anchor_text), hard_input_chars=100000)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902",
                            budget=budget, source_sha256="c" * 64)
    assert len(manifest["batches"]) >= 1
    for batch in manifest["batches"]:
        owned = list(range(batch.ranges[0].start_block, batch.ranges[0].end_block + 1))
        block_kinds = [blocks[i]["kind"] for i in owned]
        if "image" in block_kinds:
            img_pos = owned[block_kinds.index("image")]
            anchor_id = blocks[img_pos]["anchor_block_id"]
            assert anchor_id in {blocks[i]["block_id"] for i in owned}


def test_small_document_plans_single_batch():
    parsed = _parsed([_section(1, ["第1章"], ["段落A。", "段落B。"])])
    blocks, manifest = _manifest_for(parsed)
    assert len(manifest["batches"]) == 1
    only = manifest["batches"][0]
    assert only.ranges == [BatchRange(start_block=0, end_block=len(blocks) - 1,
                                      heading_path=["第1章"])]
    assert only.context_refs == []


def test_batch_count_limit_rejects_instead_of_infinite_planning():
    sec_lines = [f"（虚构演示·行{i:03d}）操作者核对演示数据后继续。" for i in range(300)]
    budget = LongtextBudget(target_chars=600, max_batches=2)
    with pytest.raises(ChunkingError, match="批次数"):
        _manifest_for(_parsed([_section(1, ["第1章"], sec_lines)]), budget=budget)


def test_single_block_over_hard_limit_rejected_not_truncated():
    """单块超过应用硬上限：明确拒绝（不静默截断、不假装能发送）。"""
    text = "虚" * 900 + "。"
    parsed = _parsed([_section(1, ["第1章"], [text])])
    budget = LongtextBudget(target_chars=400, hard_input_chars=500,
                            max_para_chars=2000, hard_slice_chars=1000)
    with pytest.raises(ChunkingError, match="应用单批输入上限"):
        _manifest_for(parsed, budget=budget)


def test_validate_manifest_detects_gap_and_overlap():
    def _bi(seq, start, end):
        return {"batch_id": f"batch_{seq:04d}", "task_id": "task_a",
                "document_id": "doc_a",
                "ranges": [{"start_block": start, "end_block": end,
                            "heading_path": ["第1章"]}],
                "strategy_version": "p2-longtext-v1", "prompt_version": "p2-prompt-v1",
                "model_identifier": "qwen3.8-max-0902", "input_sha256": "a" * 64}
    blocks = build_source_blocks(_parsed([_section(1, ["第1章"], ["段落A。", "段落B。",
                                                                "段落C。"])]))
    manifest = {"document_id": "doc_a", "task_id": "task_a", "generation": 0,
                "source_sha256": "d" * 64, "block_count": 3,
                "batches": [_bi(1, 0, 0), _bi(2, 2, 2)]}
    with pytest.raises(Exception, match="漏块"):
        validate_manifest(manifest, blocks)
    manifest["batches"] = [_bi(1, 0, 1), _bi(2, 1, 2)]
    with pytest.raises(Exception, match="重叠"):
        validate_manifest(manifest, blocks)


def test_checkpoint_keys_follow_frozen_contract():
    assert batch_manifest_key("doc_a") == "text:doc_a:batches"
    assert batch_result_key("doc_a", "batch_0001") == "text:doc_a:batch:batch_0001"


# ---------------------------------------------------------------------------
# OBS-A-003：来源适用条件与权限标签逐项保留；缺失标签明确拒绝
# ---------------------------------------------------------------------------


def test_source_conditions_and_access_labels_survive_chunking():
    from brflow.pipeline.longtext import block_evidence

    restricted = _section(1, ["第1章"], ["受限段落。"])
    restricted["access_labels"] = ["restricted-demo"]
    restricted["applicability"] = {"env": "demo-a"}
    plain = _section(2, ["第2章"], ["普通段落。"])
    blocks = build_source_blocks(_parsed([restricted, plain]))
    first = blocks[0]
    assert first["access_labels"] == ["restricted-demo"]
    assert first["applicability"] == {"env": "demo-a"}
    assert blocks[-1]["access_labels"] == ["general"]
    assert blocks[-1]["applicability"] == {}

    evidence = block_evidence(first)
    assert evidence["access_labels"] == ["restricted-demo"]
    assert evidence["applicability"] == {"env": "demo-a"}

    budget = LongtextBudget(target_chars=100000)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="e" * 64)
    assembled = assemble_batch_payload(manifest["batches"][0], blocks, [])
    evid = {e["key"]: e for e in assembled["content"]["source_evidence"]}
    assert evid[first["block_id"]]["access_labels"] == ["restricted-demo"]
    assert evid[first["block_id"]]["applicability"] == {"env": "demo-a"}


def test_missing_access_labels_rejected_not_silently_defaulted():
    unlabeled = _section(3, ["第3章"], ["无标签段落。"])
    del unlabeled["access_labels"]
    with pytest.raises(Exception, match="权限标签"):
        build_source_blocks(_parsed([unlabeled]))
