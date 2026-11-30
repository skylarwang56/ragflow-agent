"""递归分批（P2-A）：来源块 → 模型输入批次清单（≠ Object ≠ 知识chunk ≠ 远端document）。

预算语义（AGENTS.md §5、P2 计划 §4.2）：
- ``hard_input_chars`` 来自应用设置 ``qwen_max_input_chars``（当前 100000）——
  它是**组装 JSON 的字符数限制**，不是模型上下文；本模块只在限制内分批，
  不提供删除或绕过该限制的路径；
- ``target_chars`` 是起步实验的批次内容目标（6千—1万字符），可实验调节；
  字符数不是精确 Token，Token 用量以每次调用的真实 usage 记录为准；
- 输出上限（``qwen_max_output_tokens``，当前 8192）由客户端参数生效，
  输出截断的重切在 executor 内做有界子批处理，不在本模块放宽。

清单级不变量（p2-contracts-v1 冻结）：闭区间批次 ``next.start == prev.end + 1``，
无漏块无重叠；图片块与其锚点文本不得被批次边界拆开。
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from ...errors import BrflowError
from ...hashing import canonical_json, sha256_hex
from ...knowledge.contracts import BatchRange, ModelBatchInput
from .blocks import block_evidence

DEFAULT_STRATEGY_VERSION = "p2-longtext-v1"
DEFAULT_PROMPT_VERSION = "p2-prompt-v1"
# input_sha256 口径（p2-contracts-v1“实际输入哈希”的落地）：对**组装后实际发往模型
# 的内容**（来源证据/只读上下文/章节/图片条目元数据/视觉上下文）取哈希；
# 系统提示与 schema 不重复入哈希——其身份由 prompt_version 承载并参与清单级
# 版本比对（恢复时同样拒绝）。规划、执行、恢复三方均按此同一函数重算（OBS-A-001）。
HASH_SCOPE = "p2-batch-input-v1"


class ChunkingError(BrflowError):
    """分块/清单组装失败：明确拒绝，不静默截断。"""


class BatchCheckpointError(BrflowError):
    """批次检查点损坏/不匹配：拒绝复用并指明受控恢复路径（L11）。"""


@dataclass(frozen=True)
class LongtextBudget:
    """长文批次预算参数（应用侧实验调节项，非模型能力声明）。"""

    target_chars: int = 6000          # 起步批次内容目标（计划 §4.2：6千—1万字符）
    overlap_blocks: int = 1           # 相邻批只读重叠块数
    max_para_chars: int = 1500        # 超过则退到句子边界
    hard_slice_chars: int = 800       # 句子仍超长时的硬切长度
    table_rows_per_block: int = 20    # 表格行组大小
    hard_input_chars: int = 100000    # 组装 JSON 字符硬上限（=qwen_max_input_chars）
    max_batches: int = 512            # 批次数上限（防无穷规划）
    max_depth: int = 3                # 输出截断子批重切深度上限

    def __post_init__(self) -> None:
        if self.target_chars <= 0 or self.hard_input_chars <= 0:
            raise ChunkingError("预算参数必须为正")
        if self.target_chars > self.hard_input_chars:
            raise ChunkingError("批次目标字符数不得超过应用硬上限（组装 JSON 字符数限制）")
        if self.overlap_blocks < 0 or self.max_batches <= 0 or self.max_depth <= 0:
            raise ChunkingError("预算参数不合法")

    @classmethod
    def from_settings(cls, settings) -> "LongtextBudget":
        return cls(hard_input_chars=settings.qwen_max_input_chars)


def _hashable_content(content: dict) -> dict:
    """哈希覆盖完整实际输入（含 vision）；scope 标记防止跨口径误比。"""
    return {**content, "hash_scope": HASH_SCOPE}


def assemble_batch_payload(batch: ModelBatchInput, blocks: list[dict],
                           image_entries: list[dict] | tuple = (), *,
                           vision: list[dict] | tuple | None = None) -> dict:
    """批次 → 组装输入内容与实际输入哈希（规划/执行/恢复同一口径，恢复时重算比对）。

    返回 ``{"content": ..., "input_sha256": ...}``；content 即发往模型整理的
    用户内容 dict（QwenText 批次方法消费），图片仅按引用携带条目元数据，
    不含图片字节。context_blocks 是只读重叠上下文，明确标注不得作为 source_keys。
    vision（视觉上下文条目，dict 形）按本批拥有图片的 asset_ref 过滤后入内容与哈希。
    """
    owned: list[dict] = []
    for rng in batch.ranges:
        owned.extend(blocks[rng.start_block: rng.end_block + 1])
    by_id = {b["block_id"]: b for b in blocks}
    context = [by_id[ref] for ref in batch.context_refs if ref in by_id]
    owned_refs = {b.get("asset_ref") for b in owned if b["kind"] == "image"}
    images = [img for img in image_entries if img.get("asset_ref") in owned_refs]
    vision_entries = [v for v in (vision or [])
                      if isinstance(v, dict) and v.get("asset_ref") in owned_refs]
    section_ids: list[str] = []
    for b in owned + context:
        if b["section_id"] and b["section_id"] not in section_ids:
            section_ids.append(b["section_id"])
    content = {
        "batch": {"batch_id": batch.batch_id, "document_id": batch.document_id,
                  "ranges": [rng.model_dump() for rng in batch.ranges],
                  "context_blocks_readonly": True},
        "source_evidence": [block_evidence(b) for b in owned if b["kind"] != "image"],
        "context_blocks": [block_evidence(b) for b in context if b["kind"] != "image"],
        "sections": [{"id": sid,
                      "heading_path": next(b["heading_path"] for b in owned + context
                                           if b["section_id"] == sid)}
                     for sid in section_ids],
        "images": images,
        "vision": vision_entries,
    }
    return {"content": content,
            "input_sha256": sha256_hex(canonical_json(_hashable_content(content)))}


def _block_index(block_id: str) -> int:
    return int(block_id[4:])


def _pack_end(blocks: list[dict], start: int, budget: LongtextBudget,
              per_block_chars: list[int], base_overhead: int) -> int:
    """贪心装箱：返回本批最后一个块下标（≥ start）。图片跟随锚点不拆散。"""
    total = base_overhead + per_block_chars[start]
    if total > budget.hard_input_chars:
        raise ChunkingError(
            f"单个来源块 {blocks[start]['block_id']} 组装后超过应用单批输入上限"
            f"（组装 JSON 字符数限制 {budget.hard_input_chars}）；不静默截断。")
    end = start
    for j in range(start + 1, len(blocks)):
        if total + per_block_chars[j] > budget.target_chars:
            break
        total += per_block_chars[j]
        end = j
    while (end + 1 < len(blocks) and blocks[end + 1]["kind"] == "image"
           and blocks[end + 1].get("anchor_block_id") is not None
           and start <= _block_index(blocks[end + 1]["anchor_block_id"]) <= end):
        total += per_block_chars[end + 1]
        if total > budget.hard_input_chars:
            raise ChunkingError(
                f"图片 {blocks[end + 1].get('asset_ref')} 及其锚点组装后超过应用单批输入上限"
                f"（{budget.hard_input_chars}）；不静默截断、不拆散图文。")
        end += 1
    return end


def plan_batches(blocks: list[dict], *, task_id: str, document_id: str,
                 strategy_version: str = DEFAULT_STRATEGY_VERSION,
                 prompt_version: str = DEFAULT_PROMPT_VERSION,
                 model_identifier: str, budget: LongtextBudget,
                 source_sha256: str, generation: int = 0,
                 image_entries: list[dict] | tuple = (),
                 vision: list[dict] | tuple = ()) -> dict:
    """来源块 → 批次清单（含 ModelBatchInput；闭区间相邻无漏无重叠）。

    ``image_entries``/``vision`` 与执行期同一传入（OBS-A-001）：规划期即按实际
    输入（含图片条目与视觉上下文）计算 input_sha256，恢复时才能重算匹配。
    """
    if not blocks:
        raise ChunkingError("来源块为空，无法组装批次清单。")
    per_block_chars = [len(json.dumps(block_evidence(b), ensure_ascii=False)) + 1
                       for b in blocks]
    base_overhead = 400  # batch 元数据/sections/vision 等固定键的保守估计
    suffix = "" if generation == 0 else f"r{generation}"

    batches: list[ModelBatchInput] = []
    start = 0
    while start < len(blocks):
        end = _pack_end(blocks, start, budget, per_block_chars, base_overhead)
        context_refs: list[str] = []
        if batches:
            prev_end = batches[-1].ranges[0].end_block
            lo = max(0, prev_end - budget.overlap_blocks + 1)
            context_refs = [blocks[k]["block_id"] for k in range(lo, prev_end + 1)]
        batch = ModelBatchInput(
            batch_id=f"batch_{len(batches) + 1:04d}{suffix}",
            task_id=task_id, document_id=document_id,
            ranges=[BatchRange(start_block=start, end_block=end,
                               heading_path=list(blocks[start]["heading_path"]))],
            context_refs=context_refs,
            asset_refs=[b["asset_ref"] for b in blocks[start: end + 1]
                        if b["kind"] == "image"],
            strategy_version=strategy_version, prompt_version=prompt_version,
            model_identifier=model_identifier, input_sha256="0" * 64)
        assembled = assemble_batch_payload(batch, blocks, image_entries,
                                           vision=vision)
        if len(json.dumps(assembled["content"], ensure_ascii=False)) > budget.hard_input_chars:
            raise ChunkingError(
                f"批次 {batch.batch_id} 组装输入超过应用硬上限"
                f"（组装 JSON 字符数限制 {budget.hard_input_chars}）；不静默截断。")
        batch = batch.model_copy(update={"input_sha256": assembled["input_sha256"]})
        batches.append(batch)
        start = end + 1
    if len(batches) > budget.max_batches:
        raise ChunkingError(
            f"批次清单需要 {len(batches)} 批，超过批次数上限 {budget.max_batches}；"
            "请调大批次目标或由维护者调整预算参数。")
    return {
        "document_id": document_id, "task_id": task_id,
        "strategy_version": strategy_version, "prompt_version": prompt_version,
        "model_identifier": model_identifier, "source_sha256": source_sha256,
        "block_count": len(blocks), "generation": generation,
        "budget": {"target_chars": budget.target_chars,
                   "overlap_blocks": budget.overlap_blocks,
                   "hard_input_chars": budget.hard_input_chars,
                   "max_batches": budget.max_batches, "max_depth": budget.max_depth},
        "batches": batches,
    }


def _as_model(entry) -> ModelBatchInput:
    if isinstance(entry, ModelBatchInput):
        return entry
    return ModelBatchInput.model_validate(entry)


def leaf_batches(batches: list[ModelBatchInput]) -> list[ModelBatchInput]:
    """叶批视图（公开接口，OBS-M-011）：父批（truncated 重切）不进聚合。"""
    parent_ids = {b.parent_batch_id for b in batches if b.parent_batch_id}
    return [b for b in batches if b.batch_id not in parent_ids]


def validate_manifest(manifest: dict, blocks: list[dict]) -> list[ModelBatchInput]:
    """清单结构校验（清单级不变量）。返回有效叶子批次（按起始排序）；损坏即拒绝（L11）。"""
    entries = [_as_model(b) for b in manifest.get("batches") or []]
    if not entries:
        raise BatchCheckpointError("批次清单缺少批次条目；受控恢复路径：重建清单后重跑。")
    ids = [b.batch_id for b in entries]
    if len(set(ids)) != len(ids):
        raise BatchCheckpointError("批次清单存在重复批次ID；受控恢复路径：重建清单后重跑。")
    spans: list[tuple[int, int, str]] = []
    for batch in entries:
        for rng in batch.ranges:
            if rng.end_block >= len(blocks):
                raise BatchCheckpointError(
                    f"批次 {batch.batch_id} 范围越界（块总数 {len(blocks)}）；"
                    "受控恢复路径：重建清单后重跑。")
            spans.append((rng.start_block, rng.end_block, batch.batch_id))
    spans.sort()
    expected = 0
    for start, end, batch_id in _leaf_spans(entries, spans):
        if start < expected:
            raise BatchCheckpointError(
                f"批次清单存在范围重叠（批次 {batch_id} 起始 {start} < 期望 {expected}）；"
                "受控恢复路径：重建清单后仅重跑未完成批次。")
        if start > expected:
            raise BatchCheckpointError(
                f"批次清单存在漏块（期望起始 {expected}，实际 {start}）；"
                "受控恢复路径：重建清单后仅重跑未完成批次。")
        expected = end + 1
    if expected != len(blocks):
        raise BatchCheckpointError(
            f"批次清单未覆盖全部来源块（覆盖到 {expected - 1}，共 {len(blocks)}）；"
            "受控恢复路径：重建清单后仅重跑未完成批次。")
    return sorted(leaf_batches(entries), key=lambda b: b.ranges[0].start_block)


def _leaf_spans(entries: list[ModelBatchInput],
                spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    parent_ids = {b.batch_id for b in entries if any(
        other.parent_batch_id == b.batch_id for other in entries)}
    return [s for s in spans if s[2] not in parent_ids]


__all__ = [
    "DEFAULT_STRATEGY_VERSION", "DEFAULT_PROMPT_VERSION", "HASH_SCOPE",
    "LongtextBudget", "ChunkingError", "BatchCheckpointError",
    "assemble_batch_payload", "plan_batches", "validate_manifest",
]
