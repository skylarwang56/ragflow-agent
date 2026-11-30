"""长文预处理脚本（P2-A）：本地分块预览与批次清单，供发布前人工预检。

边界（P2 计划 §4.2 / AGENTS.md §1、§6）：
- 与运行时**同一分块实现**（直接调用 ``brflow.pipeline.longtext``），
  不另写一套切块规则；批次 ``input_sha256`` 与运行时同口径（HASH_SCOPE）；
- 纯本地确定性操作：不调用模型、不联网、不产生知识对象/用户文档/远端 document；
- 输入仅限明确传入的文件：``--docx`` 走真实 DOCX 解析（P0 同构载荷），
  ``--text`` 为明确传入的本地文本预览（权限标签显式 general、来源模式如实标注，
  不冒充解析器结果）；不扩展工作台上传格式；
- 不静默截断：块超限、清单超批次数上限等一律明确报错退出（exit 2）。

用法示例：
    python scripts/preprocess_longtext.py --docx 资料.docx --target-chars 6000
    python scripts/preprocess_longtext.py --text 笔记.txt --output plan.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from brflow.adapters.localparse.docx_parser import build_payload
from brflow.errors import BrflowError
from brflow.hashing import sha256_hex
from brflow.pipeline.longtext import (
    HASH_SCOPE,
    ChunkingError,
    LongtextBudget,
    SourceBlockError,
    build_source_blocks,
    plan_batches,
)

PLAN_SCHEMA = "p2-preprocess-plan-v1"
PREVIEW_TASK_ID = "preprocess-preview"


def text_payload(source: Path, *, document_id: str) -> dict:
    """明确传入的本地文本 → 解析器同构载荷（确定性；每非空行一段）。"""
    raw = source.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        raise BrflowError(f"文本文件为空，无可分块内容：{source.name}")
    heading = source.stem
    objects = []
    for i, line in enumerate(lines):
        objects.append({
            "key": f"txt_{i:04d}", "otype": "section", "title": heading,
            "body": line, "image_refs": [],
            "source": {"section_id": "sec_001",
                       "locator": {"type": "text_line", "paragraph_index": i,
                                   "heading_path": [heading]}},
            "access_labels": ["general"], "applicability": {}})
    return {"simulated": False,
            "document": {"filename": source.name, "format": "text",
                         "title": heading, "label": "general"},
            "sections": [{"id": "sec_001", "heading": heading, "level": 1,
                          "text": "\n".join(lines), "context": ""}],
            "images": [], "proposed_objects": objects,
            "provenance": {"parser": "preprocess-text-preview",
                           "parser_version": PLAN_SCHEMA,
                           "mode": "plain_text_preview"}}


def build_plan(payload: dict, *, document_id: str, source: Path, mode: str,
               target_chars: int, hard_input_chars: int) -> dict:
    """载荷 → 分块预览清单（与运行时同一实现；无模型调用）。"""
    source_sha256 = sha256_hex(source.read_bytes())
    budget = LongtextBudget(target_chars=target_chars,
                            hard_input_chars=hard_input_chars)
    blocks = build_source_blocks(payload)
    manifest = plan_batches(
        blocks, task_id=PREVIEW_TASK_ID, document_id=document_id,
        model_identifier="",  # 预览无模型调用；运行时由 M 的 runner 按配置填入
        budget=budget, source_sha256=source_sha256)
    batch_rows = []
    for batch in manifest["batches"]:
        assembled = assemble_limited(batch, blocks)
        evidence_chars = sum(len(e["body"])
                             for e in assembled["content"]["source_evidence"])
        batch_rows.append({
            "batch_id": batch.batch_id,
            "task_id": batch.task_id,
            "ranges": [rng.model_dump() for rng in batch.ranges],
            "context_refs_readonly": list(batch.context_refs),
            "asset_refs": list(batch.asset_refs),
            "input_sha256": batch.input_sha256,
            "evidence_chars": evidence_chars,
            "json_chars": len(json.dumps(assembled["content"], ensure_ascii=False)),
            "model_identifier": batch.model_identifier})
    return {
        "schema": PLAN_SCHEMA,
        "document_id": document_id,
        "source": {"path": str(source), "mode": mode, "sha256": source_sha256},
        "hash_scope": HASH_SCOPE,
        "block_count": len(blocks),
        "budget": manifest["budget"],
        "blocks": [{"block_id": b["block_id"], "kind": b["kind"],
                    "section_id": b["section_id"], "owner_key": b["owner_key"],
                    "heading_path": b["heading_path"],
                    "char_start": b["char_start"], "char_end": b["char_end"],
                    "chars": len(b["text"]), "asset_ref": b["asset_ref"]}
                   for b in blocks],
        "batches": batch_rows,
        "warnings": list(payload.get("boundary_warnings") or []),
        "notes": ["纯本地分块预览：不调用模型、不产生知识对象或用户文档",
                  "input_sha256 与运行时同一口径（hash_scope 字段）；批次 model_identifier "
                  "为空表示预览未绑定模型，运行时由 runner 按配置填入",
                  "json_chars 为组装后输入 JSON 字符数，硬上限见 budget.hard_input_chars"
                  "（=应用 qwen_max_input_chars 口径）"],
    }


def assemble_limited(batch, blocks):
    """局部导入避免循环：仅脚本预览用（与 chunking.assemble 同一函数）。"""
    from brflow.pipeline.longtext import assemble_batch_payload
    return assemble_batch_payload(batch, blocks, [])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="长文预处理预览：分块与批次清单（不调用模型）")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--docx", type=str, help="DOCX 资料文件路径（真实解析）")
    group.add_argument("--text", type=str, help="本地文本文件路径（明确传入的预览数据）")
    parser.add_argument("--target-chars", type=int, default=6000,
                        help="批次内容目标字符数（默认 6000；应用策略参数，非模型能力）")
    parser.add_argument("--hard-input-chars", type=int, default=100000,
                        help="组装 JSON 字符硬上限（默认 100000，=qwen_max_input_chars；"
                             "与运行时配置保持一致）")
    parser.add_argument("--output", type=str, default=None,
                        help="输出 JSON 文件路径（缺省打印到 stdout）")
    args = parser.parse_args(argv)

    try:
        if (args.docx is None) == (args.text is None):  # pragma: no cover
            parser.error("必须且只能选择 --docx 或 --text")
        if args.target_chars <= 0 or args.hard_input_chars <= 0:
            raise BrflowError("字符数参数必须为正。")
        source = Path(args.docx or args.text)
        if not source.is_file():
            raise BrflowError(f"资料文件不存在：{source}")
        if args.docx:
            mode = "docx"
            document_id = f"docx_{source.stem}"
            payload = build_payload(source)
        else:
            mode = "text"
            document_id = f"text_{source.stem}"
            payload = text_payload(source, document_id=document_id)
        plan = build_plan(payload, document_id=document_id, source=source,
                          mode=mode, target_chars=args.target_chars,
                          hard_input_chars=args.hard_input_chars)
    except (BrflowError, ChunkingError, SourceBlockError) as exc:
        print(f"预处理失败：{exc}", file=sys.stderr)
        return 2

    rendered = json.dumps(plan, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
