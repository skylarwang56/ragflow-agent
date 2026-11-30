"""P2-A 跨批汇总：来源归属去重、流程顺序按 relations、覆盖/缺图检查、异常转人工。

输入为 ModelBatchOutput dump 形（测试内构造）+ 冻结样例 ``fictional_cross_batch_flow``；
纯函数、无库写、无 Finding 对象——anomaly 为结构化 dict，checks 阶段接线归 M/B。
去重规则（M.md 冻结）：source_keys 全部属于本批 → 接受；全部属于其他批 →
重叠重复丢弃；跨多批 → 异常转人工。不按文本相似度合并（AGENTS.md §3）。
"""
from brflow.pipeline.longtext import aggregate_batches
from tests.unit.delivery_samples import fictional_cross_batch_flow


def _blk(i: int) -> str:
    return f"blk_{i:05d}"


_KEY_RANGE = {"flow_a": (0, 9), "s1": (10, 19), "s2": (20, 24),
              "flow_b": (25, 29)}          # 批1 拥有 0-29
_B2_RANGE = {"s3": (30, 44), "s4": (45, 59)}  # 批2 拥有 30-59


def _sample_outputs(*, duplicate_s3_in_batch1=False, cross_source=False,
                    drop_s4=False, unknown_source=False,
                    statuses=("done", "done")):
    sample = fictional_cross_batch_flow()
    b1_drafts, b2_drafts = [], []
    for d in sample["drafts"]:
        d = dict(d)
        if drop_s4 and d["key"] == "s4":
            continue
        # 每份草稿引用其拥有范围内的连续块（完整产出形态：来源全覆盖）
        rng = _KEY_RANGE.get(d["key"]) or _B2_RANGE[d["key"]]
        d["source_keys"] = [_blk(i) for i in range(rng[0], rng[1] + 1)]
        (b1_drafts if d["key"] in _KEY_RANGE else b2_drafts).append(d)
    if duplicate_s3_in_batch1:
        dup = dict(next(x for x in sample["drafts"] if x["key"] == "s3"))
        dup["source_keys"] = [_blk(35)]  # 只落在批2拥有范围 → 重叠重复丢弃
        b1_drafts.append(dup)
    if cross_source:
        cross = dict(next(x for x in sample["drafts"] if x["key"] == "s3"),
                     key="s3_cross")
        cross["source_keys"] = [_blk(1), _blk(31)]  # 跨批1+批2 → 异常转人工
        b2_drafts.append(cross)
    if unknown_source:
        ghost = dict(b2_drafts[0], key="s3_ghost", source_keys=[_blk(99999)])
        b2_drafts.append(ghost)
    outputs = [
        {"batch_id": "batch_demo_0001", "status": statuses[0], "drafts": b1_drafts},
        {"batch_id": "batch_demo_0002", "status": statuses[1], "drafts": b2_drafts},
    ]
    ranges = {"batch_demo_0001": (0, 29), "batch_demo_0002": (30, 59)}
    return outputs, ranges, sample


def _codes(anomalies):
    return {a["code"] for a in anomalies}


def test_cross_batch_flow_steps_ordered_by_relations():
    outputs, ranges, _sample = _sample_outputs()
    # 流程顺序完全来自流程草稿的 relations；不传跨批关系记录时无异常
    result = aggregate_batches(outputs, ranges, block_count=60)
    keys = {d["key"] for d in result.accepted}
    assert {"flow_a", "flow_b", "s1", "s2", "s3", "s4"} <= keys
    assert result.anomalies == [], "干净样例不得产生异常"
    # 步骤顺序来自流程关系（draft 内 relations），不是输出批次次序
    assert [e["step_key"] for e in result.flows["flow_a"]] == ["s1", "s2", "s3", "s4"]
    assert [e["position"] for e in result.flows["flow_a"]] == [1, 2, 3, 4]
    assert [e["step_key"] for e in result.flows["flow_b"]] == ["s2"]
    # s3/s4 来自批2（输出次序在后），仍按流程位置排对
    assert result.flows["flow_a"][2]["step_key"] == "s3"


def test_accepted_pairs_expose_batch_attribution():
    """OBS-M-011：批次归属由 A 唯一计算并随结果暴露（accepted_pairs）——
    M 经明确接口消费，不再按来源 key 反推归属（消除两套解释）。"""
    outputs, ranges, _sample = _sample_outputs()
    result = aggregate_batches(outputs, ranges, block_count=60)
    by_key = {d["key"]: (bid, d) for bid, d in result.accepted_pairs}
    # 每份接受草稿归属其产出批次（权威归属，非来源 key 推断）
    assert {k for k, _ in by_key.values()} <= {"batch_demo_0001", "batch_demo_0002"}
    assert by_key["s1"][0] == "batch_demo_0001"
    assert by_key["s3"][0] == "batch_demo_0002"
    assert by_key["s4"][0] == "batch_demo_0002"
    assert by_key["flow_a"][0] == "batch_demo_0001"
    # 与 result.accepted 一一对应（同序、同对象）
    assert [d for _, d in result.accepted_pairs] == result.accepted


def test_overlap_duplicate_dropped_when_owned_by_other_batch():
    outputs, ranges, sample = _sample_outputs(duplicate_s3_in_batch1=True)
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    s3_accepted = [d for d in result.accepted if d["key"] == "s3"]
    assert len(s3_accepted) == 1, "重叠重复只保留拥有批次的一份"
    assert s3_accepted[0]["source_keys"][0] == _blk(30), "保留的是拥有批次（批2）的草稿"
    dropped = [x for x in result.dropped_duplicates if x["key"] == "s3"]
    assert len(dropped) == 1 and dropped[0]["batch_id"] == "batch_demo_0001"
    assert dropped[0]["owner_batch_id"] == "batch_demo_0002"
    assert "duplicate_overlap" in _codes(result.anomalies)


def test_shared_step_condition_difference_kept_for_human():
    outputs, ranges, sample = _sample_outputs()
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "shared_step_condition_diff" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies
                   if a["code"] == "shared_step_condition_diff")
    assert anomaly["step_key"] == "s2"
    # 保留差异不合并：s2 仍只有一份草稿，但两个流程各自保留条目
    assert len([d for d in result.accepted if d["key"] == "s2"]) == 1
    assert [e["position"] for e in result.flows["flow_a"] if e["step_key"] == "s2"] == [2]
    assert [e["position"] for e in result.flows["flow_b"] if e["step_key"] == "s2"] == [1]
    conditions = {tuple(sorted(e["conditions"].items()))
                  for f in result.flows.values() for e in f if e["step_key"] == "s2"
                  if e.get("conditions")}
    assert conditions == {(("env", "demo-a"),), (("env", "demo-b"),)}, \
        "两处条件差异逐项保留，不得自动归一"


def test_missing_step_detected_for_human():
    outputs, ranges, sample = _sample_outputs(drop_s4=True)
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "missing_step" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies if a["code"] == "missing_step")
    assert anomaly["step_key"] == "s4" and anomaly["flow_key"] == "flow_a"
    assert [e["step_key"] for e in result.flows["flow_a"]] == ["s1", "s2", "s3", "s4"], \
        "流程条目保留缺口事实，交人工判断"


def test_cross_batch_source_reference_is_anomaly():
    outputs, ranges, sample = _sample_outputs(cross_source=True)
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "draft_cross_batch_source" in _codes(result.anomalies)
    assert "s3_cross" not in {d["key"] for d in result.accepted}, \
        "混批引用不自动归属，转人工"


def test_unknown_source_key_is_anomaly():
    outputs, ranges, sample = _sample_outputs(unknown_source=True)
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "unknown_source" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies if a["code"] == "unknown_source")
    assert "s3_ghost" in (anomaly.get("key") or "")
    assert "s3_ghost" not in {d["key"] for d in result.accepted}


def test_coverage_gap_detected():
    outputs, ranges, sample = _sample_outputs()
    ranges = {"batch_demo_0001": (0, 29), "batch_demo_0002": (31, 59)}  # 块30无批拥有
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "coverage_gap" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies if a["code"] == "coverage_gap")
    assert anomaly.get("block_id") == _blk(30)


def test_failed_batch_blocks_its_drafts():
    outputs, ranges, sample = _sample_outputs(statuses=("done", "truncated"))
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "batch_not_done" in _codes(result.anomalies)
    assert "s3" not in {d["key"] for d in result.accepted}, \
        "未完成批次的草稿不进入汇总"
    assert "missing_step" in _codes(result.anomalies), "s3 缺失须暴露给人工"


def test_missing_and_unknown_image_refs_detected():
    outputs, ranges, sample = _sample_outputs()
    for d in (outputs[0]["drafts"][1],):  # s1 引用一个未知图
        d["image_refs"] = ["img_not_in_doc.png"]
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"],
                               expected_asset_refs=["img_expected.png"])
    assert "missing_image_ref" in _codes(result.anomalies), "文档拥有图未被引用 → 缺图"
    assert "unknown_image_ref" in _codes(result.anomalies), "引用不存在的图 → 异常"


def test_duplicate_key_within_batch_is_anomaly():
    outputs, ranges, sample = _sample_outputs()
    clash = dict(outputs[0]["drafts"][1], body="（同批内同键的第二份草稿）")
    outputs[0]["drafts"].append(clash)  # s1 的 key 在批1内重复出现
    result = aggregate_batches(outputs, ranges, block_count=60,
                               relations=sample["relations_shared_step"])
    assert "duplicate_key" in _codes(result.anomalies)
    assert len([d for d in result.accepted if d["key"] == "s1"]) == 1, \
        "同键冲突不静默二选一，保留首份并报异常交人工"


# ---------------------------------------------------------------------------
# OBS-A-010：key 语义=本批唯一；跨批同名局部 key 不得据此拒收（标识转换归 M）
# ---------------------------------------------------------------------------


def _two_batch_same_local_key():
    def drafts(first_block):
        flow = {"key": "f", "otype": "process", "title": "（虚构）流程", "body": "流程总述。",
                "image_refs": [],
                "relations": [{"step_key": "step_1", "position": 1}],
                "source_keys": [_blk(first_block)]}
        step = {"key": "step_1", "otype": "step", "title": "步骤一", "body": "步骤正文。",
                "image_refs": [], "source_keys": [_blk(first_block + 1)]}
        return [flow, step]

    outputs = [
        {"batch_id": "b1", "status": "done", "drafts": drafts(0)},
        {"batch_id": "b2", "status": "done", "drafts": drafts(2)},
    ]
    return outputs, {"b1": (0, 1), "b2": (2, 3)}


def test_same_local_key_in_two_batches_both_kept():
    outputs, ranges = _two_batch_same_local_key()
    result = aggregate_batches(outputs, ranges, block_count=4)
    steps = [d for d in result.accepted if d["key"] == "step_1"]
    assert len(steps) == 2, "两批各自的局部 key 均保留，不因跨批同名而拒收"
    assert "duplicate_key" not in _codes(result.anomalies)
    assert len(result.flows["f"]) == 2, "两个流程草稿的关系条目都保留（合并且显式标记）"
    # OBS-A-010（A 侧诚实标记）：条目带批次归属；同名流程跨批必须报异常——
    # 最终标识转换与关系重指向归 M，未转换前不得当最终流程消费。
    assert "flow_key_span_batches" in _codes(result.anomalies)
    span = next(a for a in result.anomalies if a["code"] == "flow_key_span_batches")
    assert span["batch_ids"] == ["b1", "b2"]
    assert {e["batch_id"] for e in result.flows["f"]} == {"b1", "b2"}, \
        "合并条目必须可追溯到所属批次"


# ---------------------------------------------------------------------------
# OBS-A-009：草稿关系条件原样保留；嵌套条件 JSON 不崩溃（规范序列化比较）
# ---------------------------------------------------------------------------


def test_flow_conditions_from_draft_relations_preserved_without_param():
    outputs, ranges, _ = _sample_outputs()
    flow_a = outputs[0]["drafts"][0]
    flow_a["relations"][0]["conditions"] = {"note": "（虚构条件）演示环境A"}
    result = aggregate_batches(outputs, ranges, block_count=60)  # 不传 relations
    entry = next(e for e in result.flows["flow_a"] if e["step_key"] == "s1")
    assert entry["conditions"] == {"note": "（虚构条件）演示环境A"}, \
        "模型产出的流程条件必须原样保留，不得置空"


def test_nested_condition_json_no_crash_and_conflict_reported():
    outputs, ranges, _ = _sample_outputs()
    relations = [
        {"flow_key": "flow_x", "step_key": "s2", "position": 1,
         "conditions": {"env": {"tier": "a", "opts": [1, 2]}}},
        {"flow_key": "flow_y", "step_key": "s2", "position": 1,
         "conditions": {"env": {"tier": "b", "opts": [1, 2]}}},
    ]
    result = aggregate_batches(outputs, ranges, block_count=60, relations=relations)
    assert "shared_step_condition_diff" in _codes(result.anomalies), \
        "嵌套 JSON 条件经规范序列化比较，冲突保留并报告"


# ---------------------------------------------------------------------------
# OBS-A-011：清单范围覆盖 ≠ 结果覆盖；缺输出/缺来源明确报告
# ---------------------------------------------------------------------------


def test_missing_batch_output_reported():
    outputs, ranges, _ = _sample_outputs()
    result = aggregate_batches(outputs[:1], ranges, block_count=60)  # 批2无输出记录
    assert "batch_output_missing" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies if a["code"] == "batch_output_missing")
    assert anomaly["batch_id"] == "batch_demo_0002"
    assert "source_uncovered" in _codes(result.anomalies), "缺批的来源不得静默消失"


def test_empty_outputs_not_silently_accepted():
    outputs, ranges, _ = _sample_outputs()
    result = aggregate_batches([], ranges, block_count=60)
    assert result.accepted == []
    assert result.anomalies, "空产出不得无异常返回"


def test_uncovered_source_reported_when_draft_removed():
    outputs, ranges, _ = _sample_outputs()
    outputs[1]["drafts"] = [d for d in outputs[1]["drafts"] if d["key"] != "s3"]
    result = aggregate_batches(outputs, ranges, block_count=60)
    assert "source_uncovered" in _codes(result.anomalies)
    anomaly = next(a for a in result.anomalies if a["code"] == "source_uncovered")
    assert anomaly["block_ids"][0] == _blk(30), "缺失草稿的来源块如实列出"


# ---------------------------------------------------------------------------
# OBS-A-009（第二轮）：草稿关系条件与外部记录冲突时对账报告，不静默覆盖
# ---------------------------------------------------------------------------


def test_draft_relation_condition_conflicts_with_external_record():
    outputs, ranges, _ = _sample_outputs()
    flow_a = outputs[0]["drafts"][0]
    edge = next(e for e in flow_a["relations"] if e["step_key"] == "s2")
    edge["conditions"] = {"env": "draft-a"}  # 草稿关系自带条件
    relations = [{"flow_key": "flow_a", "step_key": "s2", "position": 2,
                  "conditions": {"env": "external-b"}}]  # 同一关系的外部条件不同
    result = aggregate_batches(outputs, ranges, block_count=60, relations=relations)
    diffs = [a for a in result.anomalies if a["code"] == "shared_step_condition_diff"]
    assert diffs, "草稿条件与外部记录冲突必须报告，不得静默覆盖"
    anomaly = next(a for a in diffs if a.get("flow_key") == "flow_a")
    origins = {v["origin"] for v in anomaly["variants"]}
    assert origins == {"draft_relation", "relation_record"}, "两份依据均可追溯"
    assert {v["conditions"]["env"] for v in anomaly["variants"]} == {"draft-a", "external-b"}
    entry = next(e for e in result.flows["flow_a"] if e["step_key"] == "s2")
    assert entry["conditions"] == {"env": "draft-a"}, \
        "冲突时条目保留草稿原文，外部条件留在异常记录中"


def test_two_external_records_condition_conflict_origins_accurate():
    outputs, ranges, _ = _sample_outputs()
    relations = [
        {"flow_key": "flow_a", "step_key": "s2", "position": 2,
         "conditions": {"env": "ext-a"}},
        {"flow_key": "flow_a", "step_key": "s2", "position": 2,
         "conditions": {"env": "ext-b"}},
    ]
    result = aggregate_batches(outputs, ranges, block_count=60, relations=relations)
    pair = next(a for a in result.anomalies
                if a["code"] == "shared_step_condition_diff"
                and a.get("flow_key") == "flow_a")
    assert {v["origin"] for v in pair["variants"]} == {"relation_record"}, \
        "两条外部记录冲突时，前者不得被错标为草稿依据"
    assert {v["conditions"]["env"] for v in pair["variants"]} == {"ext-a", "ext-b"}


# ---------------------------------------------------------------------------
# OBS-A-014（第二轮）：命中已有关系的外部记录同样要过 position 校验
# ---------------------------------------------------------------------------


def test_existing_relation_with_missing_or_invalid_position_reported():
    outputs, ranges, _ = _sample_outputs()
    relations = [
        {"flow_key": "flow_a", "step_key": "s1", "conditions": {}},  # 命中已有，缺 position
        {"flow_key": "flow_a", "step_key": "s2", "position": "第一",
         "conditions": {}},  # 命中已有，非法 position
    ]
    result = aggregate_batches(outputs, ranges, block_count=60, relations=relations)
    bad = [a for a in result.anomalies if a["code"] == "relation_position_invalid"]
    assert {a["step_key"] for a in bad} == {"s1", "s2"}, \
        "命中已有关系时缺失/非法 position 同样报警，不得静默忽略"
    assert [e["position"] for e in result.flows["flow_a"]] == [1, 2, 3, 4], \
        "报告异常但不改变既有顺序"


# ---------------------------------------------------------------------------
# OBS-A-014：外部关系缺 position / 非法 position → 报警保留原始关系，不猜补顺序
# ---------------------------------------------------------------------------


def test_relation_position_missing_or_invalid_reported_not_inferred():
    outputs, ranges, _ = _sample_outputs()
    relations = [
        {"flow_key": "flow_x", "step_key": "s1", "conditions": {}},  # 缺 position
        {"flow_key": "flow_x", "step_key": "s2", "position": "第一",
         "conditions": {}},  # 非法 position
    ]
    result = aggregate_batches(outputs, ranges, block_count=60, relations=relations)
    bad = [a for a in result.anomalies if a["code"] == "relation_position_invalid"]
    assert {a["step_key"] for a in bad} == {"s1", "s2"}, "缺失/非法 position 均报警"
    assert all("position" in a for a in bad), "原始关系值保留，供人工确认"
    assert not result.flows.get("flow_x"), "不得按输入列表次序生成流程条目"


def test_relation_order_swap_does_not_invent_sequence():
    outputs, ranges, _ = _sample_outputs()

    def rel(step):
        return {"flow_key": "flow_y", "step_key": step, "conditions": {}}

    r1 = aggregate_batches(outputs, ranges, block_count=60,
                           relations=[rel("s2"), rel("s1")])
    r2 = aggregate_batches(outputs, ranges, block_count=60,
                           relations=[rel("s1"), rel("s2")])
    assert r1.flows == r2.flows, "调换输入顺序不得产生一份被默认为有效的新顺序"
    assert sorted(a["code"] for a in r1.anomalies) == \
        sorted(a["code"] for a in r2.anomalies)
    assert "relation_position_invalid" in {a["code"] for a in r1.anomalies}
