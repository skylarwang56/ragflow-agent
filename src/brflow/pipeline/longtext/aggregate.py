"""跨批汇总（P2-A）：按来源归属去重、跨批关系对账、覆盖与缺图检查。

对应 P2 计划 §4.2 步骤8-9：
- 去重按**来源归属**判定（M.md 冻结规则），不按文本相似度合并（AGENTS.md §3）：
  draft 的 ``source_keys`` 全部属于本批 → 接受；全部属于其他批 → 重叠重复丢弃；
  跨多批 → 异常转人工；来源键未知 → 异常转人工。
- 步骤顺序来自**流程关系**（流程草稿的 relations + ``relations`` 参数中的
  跨批关系记录），不以返回次序或批次顺序推断；共享步骤按各流程分别保留，
  条件差异逐项保留并转人工，不自动归一。
- 检查全来源覆盖（清单级闭区间无缝无叠）、批次完成状态、未知来源、缺图
  （文档拥有图未被任何草稿引用）与未知图引用。矛盾转人工，不静默取舍。

边界：纯函数、无库写、无 Finding 对象；``anomalies`` 为结构化 dict，
checks 阶段的接线与对象落库归 M/B（交付纪律：A 不越界建库表）。
块 ID 形如 ``blk_{i:05d}``，与 blocks/chunking 同一来源块序。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ...hashing import canonical_json


def _blk(i: int) -> str:
    return f"blk_{i:05d}"


def _source_keys_of(draft: dict) -> list[str]:
    """草稿来源键的统一读取（OBS-A-008）。

    兼容两种现存形态：顶层 ``source_keys``（executor Fake / 契约草稿形）与
    QwenText 严格校验产出的 ``source.locator.evidence_keys``。不新增共享契约。
    """
    keys = list(draft.get("source_keys") or [])
    if keys:
        return keys
    locator = ((draft.get("source") or {}).get("locator") or {})
    return list(locator.get("evidence_keys") or [])


@dataclass
class AggregateResult:
    """汇总结果：接受的草稿、丢弃的重叠重复、结构化异常、按流程排序的步骤。

    ``accepted_pairs``：接受草稿的 ``(产出批次, 草稿)`` 对（OBS-M-011：批次
    归属由 A 唯一计算并随结果暴露，M 经此明确接口消费，不再按来源 key 反推）。
    """

    accepted: list[dict] = field(default_factory=list)
    dropped_duplicates: list[dict] = field(default_factory=list)
    anomalies: list[dict] = field(default_factory=list)
    flows: dict[str, list[dict]] = field(default_factory=dict)
    accepted_pairs: list[tuple[str, dict]] = field(default_factory=list)


def _coverage_anomalies(batch_ranges: dict[str, tuple[int, int]],
                        block_count: int, anomalies: list[dict]) -> dict[str, str]:
    """清单级闭区间覆盖检查：无漏块、无重叠、不越界。返回 块ID → 拥有批。"""
    owner: dict[str, str] = {}
    spans = []
    for batch_id, rng in batch_ranges.items():
        start, end = int(rng[0]), int(rng[1])
        spans.append((start, end, batch_id))
    spans.sort()
    expected = 0
    for start, end, batch_id in spans:
        if start < expected:
            anomalies.append({"code": "coverage_overlap",
                              "detail": f"批次 {batch_id} 起始块 {start} 与前一批重叠",
                              "batch_id": batch_id})
        elif start > expected:
            anomalies.append({"code": "coverage_gap",
                              "detail": f"块 {expected}-{start - 1} 未被任何批次拥有",
                              "block_id": _blk(expected),
                              "batch_id": batch_id})
        for i in range(max(start, expected), end + 1):
            owner[_blk(i)] = batch_id
        expected = max(expected, end + 1)
    if expected < block_count:
        anomalies.append({"code": "coverage_incomplete",
                          "detail": f"块 {expected}-{block_count - 1} 未被任何批次拥有",
                          "block_id": _blk(expected)})
    return owner


def _accept_drafts(batch_outputs: list[dict], owner: dict[str, str],
                   result: AggregateResult) -> tuple[set[str], list[tuple[str, dict]]]:
    """逐批逐草稿按来源归属分类（接受/重叠丢弃/转人工）。

    返回（接受键集合, 接受草稿的 (batch_id, draft) 对列表）——后者供流程对账
    附加批次归属（OBS-A-010 A 侧诚实标记），不改变 ``result.accepted`` 形态。
    """
    accepted_keys: set[str] = set()
    accepted_pairs: list[tuple[str, dict]] = []
    for out in batch_outputs:
        batch_id = out.get("batch_id", "")
        if out.get("status") != "done":
            result.anomalies.append({
                "code": "batch_not_done", "batch_id": batch_id,
                "detail": f"批次状态为 {out.get('status')!r}，其草稿不进入汇总"})
            continue
        seen_in_batch: set[str] = set()
        for draft in out.get("drafts") or []:
            key = draft.get("key")
            if not key:
                result.anomalies.append({"code": "draft_missing_key",
                                         "batch_id": batch_id,
                                         "detail": "草稿缺少 key，无法对账"})
                continue
            source_keys = _source_keys_of(draft)
            if not source_keys:
                result.anomalies.append({"code": "draft_missing_source",
                                         "key": key, "batch_id": batch_id,
                                         "detail": "草稿缺少 source_keys，无法按来源归属去重"})
                continue
            unknown = [s for s in source_keys if s not in owner]
            if unknown:
                result.anomalies.append({"code": "unknown_source", "key": key,
                                         "batch_id": batch_id,
                                         "detail": f"来源块不在本文档批次清单内：{unknown}"})
                continue
            if key in seen_in_batch:
                # OBS-A-010：key 语义=本批唯一（批次提示词/校验口径）；跨批同名
                # 局部 key 不据此拒收——最终对象标识转换由 M 协调，不在此丢弃。
                result.anomalies.append({"code": "duplicate_key", "key": key,
                                         "batch_id": batch_id,
                                         "detail": "同批内同键草稿重复出现，"
                                                   "不静默二选一；保留首份并交人工核对"})
                continue
            seen_in_batch.add(key)
            mine = [s for s in source_keys if owner[s] == batch_id]
            if len(mine) == len(source_keys):
                result.accepted.append(draft)
                accepted_keys.add(key)
                accepted_pairs.append((batch_id, draft))
                continue
            if not mine:  # 全部属于其他批：重叠上下文造成的重复 → 丢弃
                owners = sorted({owner[s] for s in source_keys})
                result.dropped_duplicates.append({"key": key, "batch_id": batch_id,
                                                  "owner_batch_id": owners[0]})
                result.anomalies.append({
                    "code": "duplicate_overlap", "key": key, "batch_id": batch_id,
                    "detail": f"来源全部属于其他批（{owners}），按拥有批次保留一份"})
                continue
            result.anomalies.append({
                "code": "draft_cross_batch_source", "key": key, "batch_id": batch_id,
                "detail": "source_keys 跨多批（混批引用），不自动归属，转人工"})
    return accepted_keys, accepted_pairs


def _reconcile_flows(result: AggregateResult, accepted_keys: set[str],
                     accepted_pairs: list[tuple[str, dict]],
                     relations: list[dict] | None) -> None:
    """跨批关系对账：流程顺序按 relations；缺步/悬空/条件差异转人工。

    OBS-A-009（第二轮）：草稿关系条件与外部关系条件同台比较，冲突保留两份
    依据并报告，不静默覆盖。OBS-A-014：外部记录缺/非法 position 时不按输入
    次序推断，报可定位异常并保留原始关系。OBS-A-010（A 侧）：条目携带批次
    归属；同名流程 key 跨批合并仅保真，显式报 ``flow_key_span_batches``，
    最终标识转换与关系重指向归 M。
    """
    flows: dict[str, list[dict]] = {}
    # 条件依据登记：step_key → [(origin, conditions, 规范签名)]（仅非空条件参与）
    condition_variants: dict[str, list[tuple[str, dict, str]]] = {}
    # 条目内现行条件的实际来源（OBS-A-009 第二轮：供冲突 variants 据实标注）
    entry_condition_origin: dict[tuple[str, str], str] = {}
    flow_key_batches: dict[str, set[str]] = {}

    for batch_id, draft in accepted_pairs:
        if draft.get("otype") != "process":
            continue
        flow_key = draft.get("key")
        flow_key_batches.setdefault(flow_key, set()).add(batch_id)
        entries: list[dict] = []
        for edge in draft.get("relations") or []:
            step_key = edge.get("step_key")
            if not step_key:
                continue
            try:
                position = int(edge.get("position"))
            except (TypeError, ValueError):
                result.anomalies.append({"code": "flow_position_invalid",
                                         "flow_key": flow_key, "step_key": step_key,
                                         "detail": "流程关系缺少有效 position，"
                                                   "不接受返回次序推断"})
                continue
            conds = dict(edge.get("conditions") or {})
            entries.append({"step_key": step_key, "position": position,
                            "conditions": conds, "batch_id": batch_id})
            if conds:
                condition_variants.setdefault(step_key, []).append(
                    ("draft_relation", conds, canonical_json(conds)))
                entry_condition_origin[(flow_key, step_key)] = "draft_relation"
        entries.sort(key=lambda e: e["position"])
        # 跨批同名局部 key 的流程草稿条目合并保留（保真，不覆盖）；并显式告警
        flows.setdefault(flow_key, []).extend(entries)
        flows[flow_key].sort(key=lambda e: e["position"])

    for flow_key, batches in sorted(flow_key_batches.items()):
        if len(batches) > 1:
            result.anomalies.append({
                "code": "flow_key_span_batches", "flow_key": flow_key,
                "batch_ids": sorted(batches),
                "detail": "同名局部流程 key 出现在多个批次：条目已合并保真，"
                          "但全局标识转换完成前不作为最终流程消费（转 M/人工）"})

    # ``relations`` 参数：跨批关系记录（含共享步骤条件），叠加到流程条目上
    for rel in relations or []:
        flow_key = rel.get("flow_key")
        step_key = rel.get("step_key")
        if not flow_key or not step_key:
            continue
        conditions = dict(rel.get("conditions") or {})
        if conditions:
            condition_variants.setdefault(step_key, []).append(
                ("relation_record", conditions, canonical_json(conditions)))
        try:
            position = int(rel.get("position"))
        except (TypeError, ValueError):
            # OBS-A-014（第二轮）：position 校验在条目匹配前统一执行——命中已有
            # 关系的记录缺失/非法 position 同样报警，不改变既有顺序。
            position = None
        bucket = flows.setdefault(flow_key, [])
        entry = next((e for e in bucket if e["step_key"] == step_key), None)
        if position is None:
            result.anomalies.append({
                "code": "relation_position_invalid", "flow_key": flow_key,
                "step_key": step_key, "position": rel.get("position"),
                "conditions": conditions,
                "detail": ("跨批关系记录命中已有流程关系但缺少有效 position；"
                           "不改变既有顺序，原始关系保留，转人工确认"
                           if entry is not None else
                           "跨批关系记录缺少有效 position；不推断顺序，"
                           "原始关系保留，转人工确认")})
            if entry is None:
                continue
            # 命中已有条目：position 缺失只影响顺序字段，该记录的条件证据
            # 仍参与下方对账，不静默丢弃。
        elif entry is None:
            entry = {"step_key": step_key, "position": position,
                     "conditions": {}, "batch_id": None}
            bucket.append(entry)
            bucket.sort(key=lambda e: e["position"])
        if conditions:
            current = entry.get("conditions") or {}
            if current and canonical_json(current) != canonical_json(conditions):
                # OBS-A-009：条件冲突 → 条目保留原文，两份依据连同**实际来源**
                # 写入异常，可追溯（现行条件也可能来自前一条外部记录）。
                result.anomalies.append({
                    "code": "shared_step_condition_diff", "step_key": step_key,
                    "flow_key": flow_key,
                    "variants": [
                        {"origin": entry_condition_origin.get(
                             (flow_key, step_key), "draft_relation"),
                         "conditions": current},
                        {"origin": "relation_record", "conditions": conditions}],
                    "detail": "同一关系的条件记录冲突；条目保留先到原文，"
                              "差异双方来源可追溯，不自动合并，转人工确认"})
            elif not current:
                entry["conditions"] = conditions  # 先到条件为空，外部补充不构成冲突
                entry_condition_origin[(flow_key, step_key)] = "relation_record"
        if step_key not in accepted_keys:
            result.anomalies.append({"code": "missing_step", "flow_key": flow_key,
                                     "step_key": step_key,
                                     "detail": "流程引用的步骤草稿未出现在任何完成批次，"
                                               "缺口事实保留，交人工判断"})
    for flow_key, entries in flows.items():
        for entry in entries:
            if entry["step_key"] not in accepted_keys:
                if not any(a["code"] == "missing_step"
                           and a["step_key"] == entry["step_key"]
                           and a["flow_key"] == flow_key
                           for a in result.anomalies):
                    result.anomalies.append({"code": "missing_step",
                                             "flow_key": flow_key,
                                             "step_key": entry["step_key"],
                                             "detail": "流程引用的步骤草稿未出现在"
                                                       "任何完成批次，交人工判断"})
    for step_key, variants in sorted(condition_variants.items()):
        signatures = {sig for _, _, sig in variants}
        if len(signatures) > 1 and not any(
                a["code"] == "shared_step_condition_diff"
                and a["step_key"] == step_key for a in result.anomalies):
            result.anomalies.append({
                "code": "shared_step_condition_diff", "step_key": step_key,
                "variants": [{"origin": origin, "conditions": conds}
                             for origin, conds, _ in variants],
                "detail": "共享步骤在不同流程/关系记录下适用条件不同，"
                          "差异逐项保留，不自动合并，转人工确认"})
    result.flows = flows


def _check_image_refs(result: AggregateResult, accepted_keys: set[str],
                      expected_asset_refs: list[str] | None) -> None:
    if expected_asset_refs is None:
        return
    referenced: set[str] = set()
    unknown: set[str] = set()
    expected = set(expected_asset_refs)
    for draft in result.accepted:
        for ref in draft.get("image_refs") or []:
            if ref in expected:
                referenced.add(ref)
            else:
                unknown.add(ref)
    if expected - referenced:
        result.anomalies.append({
            "code": "missing_image_ref",
            "detail": "文档拥有的图片未被任何接受草稿引用（缺图）："
                      f"{sorted(expected - referenced)}"})
    if unknown:
        result.anomalies.append({
            "code": "unknown_image_ref",
            "detail": f"草稿引用了不属于本文档的图片（未知图引用）：{sorted(unknown)}"})


def _check_result_coverage(batch_outputs: list[dict], batch_ranges: dict,
                           owner: dict[str, str], result: AggregateResult,
                           image_block_ids: set[str] | None) -> None:
    """结果级覆盖检查（OBS-A-011）：清单范围覆盖 ≠ 实际产出覆盖。

    - 清单中每个批次必须有对应输出记录（缺记录即缺产出，不静默）；
    - 每个文本来源块必须被至少一份接受草稿引用（图片块不要求正文引用，
      由 ``image_block_ids`` 排除；缺图引用另有 missing_image_ref 检查）。
    """
    output_batch_ids = {out.get("batch_id") for out in batch_outputs}
    for batch_id in batch_ranges:
        if batch_id not in output_batch_ids:
            result.anomalies.append({
                "code": "batch_output_missing", "batch_id": batch_id,
                "detail": "清单中的批次没有对应输出记录（结果缺失或未持久化）"})
    referenced: set[str] = set()
    for draft in result.accepted:
        referenced.update(_source_keys_of(draft))
    owned_text = set(owner) - set(image_block_ids or ())
    uncovered = sorted(owned_text - referenced)
    if uncovered:
        result.anomalies.append({
            "code": "source_uncovered",
            "block_ids": uncovered[:20],
            "detail": f"接受草稿未覆盖 {len(uncovered)} 个文本来源块"
                      f"（如 {uncovered[:5]}）；缺整理或缺产出，转人工"})


def aggregate_batches(batch_outputs: list[dict],
                      batch_ranges: dict[str, tuple[int, int]], *,
                      block_count: int, relations: list[dict] | None = None,
                      expected_asset_refs: list[str] | None = None,
                      image_block_ids: set[str] | None = None
                      ) -> AggregateResult:
    """跨批汇总批次草稿（纯函数；不写库、不构造 Finding 对象）。

    ``batch_outputs``：ModelBatchOutput dump 列表（含 ``batch_id``/``status``/
    ``drafts``）；``batch_ranges``：叶子批次 → 拥有块闭区间（清单冻结语义）；
    ``block_count``：文档来源块总数（覆盖检查基准）；``relations``：跨批关系
    记录（``{flow_key, step_key, position, conditions}``）；``expected_asset_refs``：
    文档拥有的全部图片 asset_ref（缺图检查基准，None 跳过该检查）；
    ``image_block_ids``：图片来源块 ID 集合（结果覆盖检查只要求文本块被引用）。
    """
    result = AggregateResult()
    owner = _coverage_anomalies(batch_ranges, block_count, result.anomalies)
    accepted_keys, accepted_pairs = _accept_drafts(batch_outputs, owner, result)
    result.accepted_pairs = accepted_pairs  # OBS-M-011：批次归属随结果暴露
    _check_result_coverage(batch_outputs, batch_ranges, owner, result,
                           image_block_ids)
    _reconcile_flows(result, accepted_keys, accepted_pairs, relations)
    _check_image_refs(result, accepted_keys, expected_asset_refs)
    return result


__all__ = ["aggregate_batches", "AggregateResult"]
