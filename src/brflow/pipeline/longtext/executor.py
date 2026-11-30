"""批次执行（P2-A）：逐批调用、checkpoint 端口、恢复、截断有界子批重切。

端口（p2-contracts-v1 / M.md §4 冻结，无新迁移）：
- 清单：``stage_results[batch_manifest_key(doc_id)]``；
- 批次结果：``stage_results[batch_result_key(doc_id, batch_id)]``（ModelBatchOutput dump）；
- ``persist``：每批产出后由接线方落库（M 接 ``commit_as_executor`` 单事务条件写）；
- ``on_call``：每次真实模型调用一条记录（M 接既有 ``timed``/``record_call`` →
  独立 AdapterCall 行）；executor 另把 usage 写入 ModelBatchOutput（契约字段）。

恢复规则（L08/L10/L11）：
- **先复算批次输入指纹，再决定复用**（OBS-A-002）：指纹不匹配 → 拒绝复用，
  受控重建清单（generation+1、新批次ID），不改写历史结果；
- 源指纹 / strategy_version / prompt_version / model_identifier 任一变化 →
  重建清单使用**本次传入的当前配置**，仅从历史记录取得代次（OBS-A-004）；
- 已完成结果仅在其输入指纹与结果哈希均一致时跳过；
- 清单结构损坏或结果哈希不符 → BatchCheckpointError 拒绝并指明恢复路径。

截断处理（L09）：``truncated_exc``（默认含 QwenOutputTruncatedError）→ 子批重切：
- 切点不拆散图片与其锚点文本（无合法切点 → 叶子截断明确失败，OBS-A-005）；
- 子批同样受批次数上限 ``max_batches`` 约束（OBS-A-006）；
- 深度上限内仍截断 → 叶子记 truncated 并计入失败，明确报错，不无限递归；
- 截断异常携带的已知 usage / 实际尝试次数如实入账（OBS-A-007），缺失才标未知。

input_sha256 口径：与规划期同一 ``assemble_batch_payload``（含图片条目与视觉
上下文；见 chunking.HASH_SCOPE 注释）。vision 以规范化 dict 条目参与哈希，
由调用方（M 的 runner，视觉阶段之后）传入本任务持久化的理解结果。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter

from ...hashing import canonical_hash
from ...knowledge.contracts import (
    BatchRange,
    ModelBatchInput,
    ModelBatchOutput,
    batch_manifest_key,
    batch_result_key,
)
from .chunking import (
    BatchCheckpointError,
    LongtextBudget,
    _block_index,
    assemble_batch_payload,
    plan_batches,
    validate_manifest,
)

USAGE_TOKEN_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


class _ManifestRebuild(Exception):
    """内部控制流：批次输入指纹不符 → 重建清单后重启执行（最多一次，防震荡）。"""

    def __init__(self, reason: str):
        self.reason = reason


@dataclass
class CallRecord:
    """一次批次调用的记录（on_call 参数；M 据此写独立 AdapterCall 行）。"""

    batch_id: str
    status: str
    usage: dict
    duration_ms: int
    attempts: int
    error: str | None = None


@dataclass
class BatchRunReport:
    done_ids: list[str] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)      # {batch_id, status, error}
    skipped_done: list[str] = field(default_factory=list)
    truncated_leaves: list[str] = field(default_factory=list)
    calls: list[CallRecord] = field(default_factory=list)
    rebuilt_manifest: str | None = None
    manifest: dict = field(default_factory=dict)
    prompt_tokens_total: int = 0
    completion_tokens_total: int = 0
    usage_unknown_count: int = 0


def _default_truncated_exc() -> tuple:
    from ...adapters.qwen import QwenOutputTruncatedError
    return (QwenOutputTruncatedError,)


def _normalize_usage(model: str, usage: dict) -> dict:
    tokens = {k: usage[k] for k in USAGE_TOKEN_KEYS
              if isinstance(usage.get(k), int) and usage[k] >= 0}
    if not tokens:
        return {"model": model, "usage_unknown": True}
    return {"model": model, **tokens}


def vision_entries(understandings) -> list[dict]:
    """视觉理解 → 规范化条目（公开接口，OBS-M-011；参与批次输入哈希）。

    接受 dict（已规范化）或带 ``context_ref.asset_ref`` 的理解对象；
    只读转换，不改动调用方传入的对象。
    """
    out: list[dict] = []
    for u in understandings or []:
        if isinstance(u, dict):
            out.append({"asset_ref": u.get("asset_ref"),
                        "description": u.get("description", ""),
                        "ocr_text": u.get("ocr_text"),
                        "uncertainties": list(u.get("uncertainties") or [])})
            continue
        ref_dict = getattr(u, "context_ref", None) or {}
        out.append({"asset_ref": ref_dict.get("asset_ref"),
                    "description": getattr(u, "description", ""),
                    "ocr_text": getattr(u, "ocr_text", None),
                    "uncertainties": list(ref_dict.get("uncertainties") or [])})
    return out


def _batch_depth(batch: ModelBatchInput, by_id: dict[str, ModelBatchInput]) -> int:
    depth, cur = 0, batch
    while cur.parent_batch_id and cur.parent_batch_id in by_id:
        cur = by_id[cur.parent_batch_id]
        depth += 1
    return depth


def _dump_manifest(manifest: dict) -> dict:
    dumped = dict(manifest)
    dumped["batches"] = [b.model_dump() if isinstance(b, ModelBatchInput) else b
                         for b in manifest["batches"]]
    return dumped


def _as_input(entry) -> ModelBatchInput:
    if isinstance(entry, ModelBatchInput):
        return entry
    return ModelBatchInput.model_validate(entry)


def _make_child(parent: ModelBatchInput, blocks: list[dict], start: int, end: int,
                context_refs: list[str], suffix: str, image_entries, vision
                ) -> ModelBatchInput:
    child = ModelBatchInput(
        batch_id=f"{parent.batch_id}{suffix}", task_id=parent.task_id,
        document_id=parent.document_id,
        ranges=[BatchRange(start_block=start, end_block=end,
                           heading_path=list(blocks[start]["heading_path"]))],
        context_refs=list(context_refs),
        asset_refs=[b["asset_ref"] for b in blocks[start: end + 1]
                    if b["kind"] == "image"],
        strategy_version=parent.strategy_version,
        prompt_version=parent.prompt_version,
        model_identifier=parent.model_identifier,
        input_sha256="0" * 64, parent_batch_id=parent.batch_id)
    assembled = assemble_batch_payload(child, blocks, image_entries, vision=vision)
    return child.model_copy(update={"input_sha256": assembled["input_sha256"]})


def _split_batch(batch: ModelBatchInput, blocks: list[dict],
                 image_entries, vision) -> list[ModelBatchInput] | None:
    """子批重切：选距中点最近且**不拆散图片与锚点**的切点（OBS-A-005）。

    边界 k（k 与 k+1 之间）合法 ⇔ 不存在图片块 p 满足 anchor ≤ k < p。
    无合法切点（如 [文本, 图片] 两块批）→ None → 叶子截断明确失败。
    """
    rng = batch.ranges[0]
    if rng.end_block <= rng.start_block:
        return None  # 单块批次无法再切 → 叶子截断，明确失败
    start, end = rng.start_block, rng.end_block
    forbidden: set[int] = set()
    for idx in range(start, end + 1):
        blk = blocks[idx]
        if blk["kind"] == "image" and blk.get("anchor_block_id"):
            anchor = _block_index(blk["anchor_block_id"])
            if start <= anchor < idx:
                forbidden.update(range(anchor, idx))
    mid = (start + end) // 2
    candidates = sorted(range(start, end), key=lambda k: (abs(k - mid), k))
    for k in candidates:
        if k in forbidden:
            continue
        children = [
            _make_child(batch, blocks, start, k, batch.context_refs, "c1",
                        image_entries, vision),
            _make_child(batch, blocks, k + 1, end, [blocks[k]["block_id"]], "c2",
                        image_entries, vision),
        ]
        return children
    return None


def _checkpoint_mismatch(stored: dict, manifest: dict,
                         source_sha256: str) -> str | None:
    """版本级检查点比对（结构损坏由 validate_manifest 负责）。"""
    if stored.get("source_sha256") != source_sha256:
        return "源指纹变化（源文件内容哈希不一致）"
    for field_name in ("strategy_version", "prompt_version", "model_identifier"):
        if stored.get(field_name) != manifest[field_name]:
            return f"{field_name} 变化（拒绝复用旧清单）"
    return None


def _record(report: BatchRunReport, batch: ModelBatchInput, out: ModelBatchOutput,
            on_call, *, intermediate: bool = False) -> None:
    """记录一次调用结果。

    ``intermediate=True``（截断父批且已产生子批）：调用记录与 usage 照实入账，
    但不计入 ``failed``/``truncated_leaves``——该批已由子批接管，不是终态失败。
    """
    if out.status == "done":
        report.done_ids.append(batch.batch_id)
    elif not intermediate:
        report.failed.append({"batch_id": batch.batch_id, "status": out.status,
                              "error": out.error})
        if out.status == "truncated":
            report.truncated_leaves.append(batch.batch_id)
    prompt = out.usage.get("prompt_tokens")
    completion = out.usage.get("completion_tokens")
    report.prompt_tokens_total += prompt if isinstance(prompt, int) else 0
    report.completion_tokens_total += completion if isinstance(completion, int) else 0
    if out.usage.get("usage_unknown"):
        report.usage_unknown_count += 1
    record = CallRecord(batch_id=batch.batch_id, status=out.status,
                        usage=dict(out.usage), duration_ms=out.duration_ms,
                        attempts=out.attempts, error=out.error)
    report.calls.append(record)
    if on_call is not None:
        on_call(record)


def _execute_once(*, manifest: dict, blocks: list[dict], image_entries: list[dict],
                  stage_results: dict, persist, draft, budget: LongtextBudget,
                  source_sha256: str, vision: list[dict], understandings, on_call,
                  truncated_exc: tuple) -> BatchRunReport:
    document_id = manifest["document_id"]
    mkey = batch_manifest_key(document_id)
    report = BatchRunReport()
    entries = {b.batch_id: b for b in manifest["batches"]}
    pending = list(validate_manifest(manifest, blocks))
    stage_results[mkey] = _dump_manifest(manifest)
    persist()

    while pending:
        batch = pending.pop(0)
        rkey = batch_result_key(document_id, batch.batch_id)
        # OBS-A-002：先复算输入指纹，再决定能否复用已完成结果；
        # 已完成批次若对应损坏/变化的输入指纹同样拒绝（不得跳过校验）。
        assembled = assemble_batch_payload(batch, blocks, image_entries, vision=vision)
        if assembled["input_sha256"] != batch.input_sha256:
            raise _ManifestRebuild("批次输入指纹变化（输入内容或策略参数不一致）")

        stored = stage_results.get(rkey)
        if stored is not None:
            out = ModelBatchOutput.model_validate(stored)
            if out.result_sha256 != canonical_hash(out.drafts):
                raise BatchCheckpointError(
                    f"批次 {batch.batch_id} 结果哈希与内容不符（检查点损坏或被改写）；"
                    "受控恢复路径：删除该批次结果键后仅重跑此批，或重建清单。")
            if out.status == "done":
                report.skipped_done.append(batch.batch_id)
                continue
            if any(b.parent_batch_id == batch.batch_id for b in manifest["batches"]):
                continue  # 截断父批已被子批取代，子批另行处理

        t0 = perf_counter()
        attempts = 1
        children = None  # 截断重切产生的子批（done/failed 路径恒为 None）
        try:
            drafts, usage, attempts = draft(batch, assembled["content"],
                                            understandings or [])
            out = ModelBatchOutput(
                batch_id=batch.batch_id, status="done", drafts=list(drafts),
                result_sha256=canonical_hash(list(drafts)),
                usage=_normalize_usage(batch.model_identifier, usage),
                duration_ms=int((perf_counter() - t0) * 1000), attempts=int(attempts))
        except truncated_exc as exc:  # 截断 → 有界子批重切
            usage_src = getattr(exc, "usage", None) or {}      # OBS-A-007
            exc_attempts = getattr(exc, "attempts", None)
            children = None
            if _batch_depth(batch, entries) < budget.max_depth:
                children = _split_batch(batch, blocks, image_entries, vision)
            if children and (len(manifest["batches"]) + len(children)
                             > budget.max_batches):
                children = None  # OBS-A-006：子批同样受批次数上限约束
            if children:
                manifest["batches"].extend(children)
                entries.update({c.batch_id: c for c in children})
                stage_results[mkey] = _dump_manifest(manifest)
                pending[:0] = children
            out = ModelBatchOutput(
                batch_id=batch.batch_id, status="truncated", drafts=[],
                result_sha256=canonical_hash([]),
                usage=_normalize_usage(batch.model_identifier, usage_src),
                duration_ms=int((perf_counter() - t0) * 1000),
                attempts=int(exc_attempts if exc_attempts else attempts),
                error=str(exc) or "输出被截断")
        except Exception as exc:
            out = ModelBatchOutput(
                batch_id=batch.batch_id, status="failed", drafts=[],
                result_sha256=canonical_hash([]),
                usage=_normalize_usage(batch.model_identifier, {"status": "unknown"}),
                duration_ms=int((perf_counter() - t0) * 1000), attempts=int(attempts),
                error=str(exc) or exc.__class__.__name__)
        stage_results[rkey] = out.model_dump()
        _record(report, batch, out, on_call, intermediate=bool(children))
        persist()
    return report


def _run_with_rebuild(*, manifest: dict, blocks: list[dict],
                      image_entries: list[dict], stage_results: dict, persist,
                      draft, budget: LongtextBudget, source_sha256: str,
                      vision: list[dict], understandings, on_call,
                      truncated_exc) -> BatchRunReport:
    reason = None
    for _ in range(2):  # 输入指纹不符最多重建一次，防震荡
        try:
            report = _execute_once(
                manifest=manifest, blocks=blocks, image_entries=image_entries,
                stage_results=stage_results, persist=persist, draft=draft,
                budget=budget, source_sha256=source_sha256, vision=vision,
                understandings=understandings, on_call=on_call,
                truncated_exc=truncated_exc)
            report.rebuilt_manifest = reason
            report.manifest = _dump_manifest(manifest)
            return report
        except _ManifestRebuild as rebuild:
            reason = rebuild.reason
            manifest = plan_fresh(manifest, blocks, budget, source_sha256,
                                  image_entries=image_entries, vision=vision)
    raise BatchCheckpointError(
        "批次清单输入指纹反复不匹配（可能是策略参数与检查点互相矛盾）；"
        "受控恢复路径：以当前配置重建任务批次清单。")


def plan_fresh(manifest: dict, blocks: list[dict], budget: LongtextBudget,
               source_sha256: str, *, generation_base: int | None = None,
               image_entries: list[dict] | tuple = (),
               vision: list[dict] | tuple = ()) -> dict:
    """按当前配置重建清单（OBS-A-004）：版本字段取自传入的当前 ``manifest``，
    仅代次可从历史记录（``generation_base``）+1；新批次ID，历史结果键不动（L10）。
    """
    return plan_batches(
        blocks, task_id=manifest["task_id"], document_id=manifest["document_id"],
        strategy_version=manifest["strategy_version"],
        prompt_version=manifest["prompt_version"],
        model_identifier=manifest["model_identifier"],
        budget=budget, source_sha256=source_sha256,
        generation=(int(generation_base) if generation_base is not None
                    else int(manifest.get("generation") or 0)) + 1,
        image_entries=list(image_entries), vision=list(vision))


def execute_batches(*, manifest: dict, blocks: list[dict],
                    image_entries: list[dict], stage_results: dict, persist,
                    draft, budget: LongtextBudget, source_sha256: str,
                    understandings: list | None = None, on_call=None,
                    truncated_exc: tuple | None = None) -> BatchRunReport:
    """逐批执行批次清单（含检查点恢复与有界子批重切），返回 BatchRunReport。

    ``draft(batch, content, understandings) -> (drafts, usage, attempts)``：
    单批整理入口（QwenText 批次方法或测试 Fake）；异常即该批失败；
    截断类异常（``truncated_exc``，默认 QwenOutputTruncatedError）触发子批重切。
    ``understandings`` 为视觉阶段产物（对象或规范化 dict），经 ``vision_entries``
    规范化后参与批次输入哈希，并原样传给 ``draft``。
    """
    if truncated_exc is None:
        truncated_exc = _default_truncated_exc()
    vision = vision_entries(understandings)
    document_id = manifest["document_id"]
    mkey = batch_manifest_key(document_id)
    stored = stage_results.get(mkey)
    rebuild_reason = None
    if stored is not None:
        rebuild_reason = _checkpoint_mismatch(stored, manifest, source_sha256)
        if rebuild_reason:
            # OBS-A-004：重建用本次传入的当前配置（manifest 的版本字段），
            # 代次取自历史记录 +1；stored 仅作历史留存，不改写。
            manifest = plan_fresh(manifest, blocks, budget, source_sha256,
                                  generation_base=int(stored.get("generation") or 0),
                                  image_entries=image_entries, vision=vision)
        else:
            manifest = {**stored, "batches": [_as_input(b) for b in stored["batches"]]}
    report = _run_with_rebuild(
        manifest=manifest, blocks=blocks, image_entries=image_entries,
        stage_results=stage_results, persist=persist, draft=draft,
        budget=budget, source_sha256=source_sha256, vision=vision,
        understandings=understandings, on_call=on_call,
        truncated_exc=truncated_exc)
    if rebuild_reason:
        report.rebuilt_manifest = rebuild_reason
    return report


__all__ = ["execute_batches", "plan_fresh", "BatchRunReport", "CallRecord",
           "BatchCheckpointError"]
