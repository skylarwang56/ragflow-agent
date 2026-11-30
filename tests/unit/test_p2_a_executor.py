"""P2-A 批次执行：checkpoint 端口、逐批保存、恢复、截断有界重切、usage 逐次记录。

端口（M.md §4 冻结）：清单 = stage_results[batch_manifest_key(doc_id)]，
批次结果 = stage_results[batch_result_key(doc_id, batch_id)]；persist 由接线方
（M 的 runner）接 commit_as_executor，测试内以计数器替代。全程 Fake，无真实模型。
"""
import pytest

from brflow.errors import BrflowError
from brflow.hashing import canonical_hash
from brflow.knowledge.contracts import (
    ModelBatchInput,
    ModelBatchOutput,
    batch_manifest_key,
    batch_result_key,
)
from brflow.pipeline.longtext import (
    BatchCheckpointError,
    LongtextBudget,
    build_source_blocks,
    execute_batches,
    plan_batches,
)
from brflow.adapters.qwen import QwenOutputTruncatedError

from tests.unit.test_p2_a_chunking import _image, _parsed, _section, _step

BUDGET = LongtextBudget(target_chars=2000)


def _long_parsed(n_lines=240):
    lines = [f"（虚构演示·行{i:03d}）操作者核对演示数据后继续。" for i in range(n_lines)]
    return _parsed([_section(1, ["第1章"], lines)])


def _run_env(parsed=None, budget=BUDGET, source_sha256="b" * 64):
    parsed = parsed or _long_parsed()
    blocks = build_source_blocks(parsed)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902",
                            budget=budget, source_sha256=source_sha256)
    return blocks, manifest


class FakeDraft:
    """确定性 Fake：按调用序记录；支持按批号失败与按输入体量模拟输出截断。"""

    def __init__(self, fail_batch_ids=(), truncate_over_chars=None,
                 usage=None, unknown_usage=False):
        self.fail_batch_ids = set(fail_batch_ids)
        self.truncate_over_chars = truncate_over_chars
        self.usage = usage or {"prompt_tokens": 10, "completion_tokens": 5}
        self.unknown_usage = unknown_usage
        self.calls: list[str] = []

    def __call__(self, batch, content, understandings):
        self.calls.append(batch.batch_id)
        chars = sum(len(e["body"]) for e in content["source_evidence"])
        if self.truncate_over_chars is not None and chars > self.truncate_over_chars:
            raise QwenOutputTruncatedError("（虚构模拟）输出被截断")
        if batch.batch_id in self.fail_batch_ids:
            raise RuntimeError("注入故障：模型调用失败")
        drafts = [{"key": f"o_{batch.batch_id}", "otype": "section", "title": "t",
                   "body": "（虚构草稿）", "source_keys": [content["source_evidence"][0]["key"]],
                   "image_refs": [], "relations": []}]
        usage = ({"status": "unknown"} if self.unknown_usage else dict(self.usage))
        return drafts, usage, 1


def _execute(blocks, manifest, draft, *, source_sha256="b" * 64, persisted=None,
             stage_results=None, on_call=None, image_entries=(), understandings=(),
             budget=None):
    stage_results = stage_results if stage_results is not None else {}
    persist_calls = []
    report = execute_batches(
        manifest=manifest, blocks=blocks, image_entries=list(image_entries),
        stage_results=stage_results, persist=lambda: persist_calls.append(1),
        draft=draft, budget=budget or BUDGET, source_sha256=source_sha256,
        understandings=list(understandings), on_call=on_call)
    persisted = persisted if persisted is not None else persist_calls
    return report, stage_results, persisted


# ---------------------------------------------------------------------------
# L01 单批兼容 / 逐批保存
# ---------------------------------------------------------------------------


def test_small_document_runs_single_batch_and_persists_each_step():
    parsed = _parsed([_section(1, ["第1章"], ["段落A。", "段落B。"])])
    blocks, manifest = _run_env(parsed)
    assert len(manifest["batches"]) == 1
    report, results, persisted = _execute(blocks, manifest, FakeDraft())
    assert report.done_ids == ["batch_0001"]
    assert report.failed == []
    assert results[batch_manifest_key("doc_a")]["batches"]
    out = ModelBatchOutput.model_validate(results[batch_result_key("doc_a", "batch_0001")])
    assert out.status == "done"
    assert persisted, "每批产出必须经 persist 逐批落库"


# ---------------------------------------------------------------------------
# L08 第二批失败 → 恢复只重跑未完成批次
# ---------------------------------------------------------------------------


def test_second_batch_failure_then_resume_only_reruns_unfinished():
    blocks, manifest = _run_env()
    second_id = manifest["batches"][1].batch_id
    first = FakeDraft(fail_batch_ids={second_id})
    report1, results, _ = _execute(blocks, manifest, first)
    expected_done = [b.batch_id for b in manifest["batches"] if b.batch_id != second_id]
    assert report1.done_ids == expected_done
    assert [f["batch_id"] for f in report1.failed] == [second_id]
    first_done_id = expected_done[0]
    done1 = results[batch_result_key("doc_a", first_done_id)]

    resume = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, resume,
                                    stage_results=dict(results))
    assert resume.calls == [second_id], "恢复只重跑未完成批次"
    assert report2.done_ids == [second_id]
    assert results2[batch_result_key("doc_a", first_done_id)] == done1  # 旧结果原样保留


# ---------------------------------------------------------------------------
# L09 输出截断 → 有界子批重切；深度用尽明确失败
# ---------------------------------------------------------------------------


def test_truncated_output_resplits_bounded_until_done():
    blocks, manifest = _run_env()
    # FakeDraft 截断阈值按正文原始字符计：单批 4 块 × 24 字符 = 96 > 90 触发截断；
    # 对半子批（2 块 = 48 字符）后通过，深度 2 内收敛。
    draft = FakeDraft(truncate_over_chars=90)
    report, results, _ = _execute(blocks, manifest, draft)
    assert report.failed == []
    all_batches = results[batch_manifest_key("doc_a")]["batches"]
    children = [b for b in all_batches if b["parent_batch_id"]]
    assert children, "截断批次必须产生可溯源子批"
    for child in children:
        assert child["input_sha256"] and len(child["input_sha256"]) == 64
    truncated = [b for b in all_batches
                 if ModelBatchOutput.model_validate(
                     results[batch_result_key("doc_a", b["batch_id"])]).status == "truncated"]
    child_parents = {b["parent_batch_id"] for b in all_batches if b["parent_batch_id"]}
    assert truncated, "截断必须发生（阈值 90 < 单批 96）"
    assert {b["batch_id"] for b in truncated} <= child_parents, \
        "每条截断记录都必须已由子批接管"
    # 叶子全部 done：清单覆盖不变量仍成立
    from brflow.pipeline.longtext import validate_manifest
    leaves = validate_manifest(results[batch_manifest_key("doc_a")], blocks)
    assert {b.batch_id for b in leaves} <= set(report.done_ids + [b["batch_id"] for b in children])


def test_truncation_at_max_depth_fails_explicitly_without_infinite_calls():
    blocks, manifest = _run_env(budget=LongtextBudget(target_chars=2000, max_depth=1))
    draft = FakeDraft(truncate_over_chars=1)  # 无论多小都截断
    report, results, _ = _execute(blocks, manifest, draft)
    assert report.failed, "深度用尽必须明确失败，不得伪装完成"
    assert draft.calls, "至少发起过调用"
    assert len(draft.calls) <= 3 * len(manifest["batches"]), \
        "调用次数必须有界（随批次数有界，防无限收费）"
    truncated_ids = [f["batch_id"] for f in report.failed if f["status"] == "truncated"]
    assert truncated_ids
    for batch_id in truncated_ids:
        out = ModelBatchOutput.model_validate(results[batch_result_key("doc_a", batch_id)])
        assert (out.error or "").strip()


# ---------------------------------------------------------------------------
# L10 源/策略/输入指纹变化 → 拒绝复用，受控重建清单，不改写历史
# ---------------------------------------------------------------------------


def test_source_change_rebuilds_manifest_without_touching_history():
    blocks, manifest = _run_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft)
    old_result = results[batch_result_key("doc_a", "batch_0001")]

    draft2 = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, draft2,
                                    source_sha256="c" * 64, stage_results=dict(results))
    assert report2.rebuilt_manifest and "源" in report2.rebuilt_manifest
    new_manifest = results2[batch_manifest_key("doc_a")]
    assert new_manifest["generation"] == 1
    new_ids = {b["batch_id"] for b in new_manifest["batches"]}
    assert all(bid.endswith("r1") for bid in new_ids), "重建清单使用新批次ID（不改写历史）"
    assert results2[batch_result_key("doc_a", "batch_0001")] == old_result  # 历史保留
    assert set(draft2.calls) == new_ids


def test_tampered_input_hash_rebuilds_manifest():
    blocks, manifest = _run_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft)
    tampered = dict(results)
    stored = tampered[batch_manifest_key("doc_a")]
    stored["batches"][1]["input_sha256"] = "f" * 64  # 与重算值不符

    draft2 = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, draft2, stage_results=tampered)
    assert report2.rebuilt_manifest and "输入指纹" in report2.rebuilt_manifest
    assert results2[batch_manifest_key("doc_a")]["generation"] == 1


def test_strategy_version_change_rebuilds_manifest():
    blocks, manifest = _run_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft)
    stored = dict(results)
    stored[batch_manifest_key("doc_a")]["strategy_version"] = "p2-longtext-v0"

    draft2 = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, draft2, stage_results=stored)
    assert report2.rebuilt_manifest
    assert report2.done_ids, "重建后按新清单正常执行"


def test_rebuild_records_current_versions_not_stale():
    """OBS-A-004：版本变化后的重建使用本次传入的新配置，仅从历史取代次。"""
    blocks, manifest = _run_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft)
    stored = dict(results)
    stale = stored[batch_manifest_key("doc_a")]
    stale["strategy_version"] = "p2-longtext-v0"
    stale["prompt_version"] = "p2-prompt-v0"
    stale["model_identifier"] = "qwen-old-fictional"
    stale["generation"] = 3

    draft2 = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, draft2, stage_results=stored)
    new_m = results2[batch_manifest_key("doc_a")]
    assert report2.rebuilt_manifest
    assert new_m["strategy_version"] == "p2-longtext-v1"
    assert new_m["prompt_version"] == "p2-prompt-v1"
    assert new_m["model_identifier"] == "qwen3.8-max-0902"
    assert new_m["generation"] == 4, "代次来自历史记录 +1"
    assert all(b["strategy_version"] == "p2-longtext-v1" for b in new_m["batches"])
    assert all(b["model_identifier"] == "qwen3.8-max-0902" for b in new_m["batches"])


# ---------------------------------------------------------------------------
# L11 结果哈希不符 → 拒绝并指明恢复路径
# ---------------------------------------------------------------------------


def test_corrupt_result_hash_rejected_with_recovery_path():
    blocks, manifest = _run_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft)
    corrupted = dict(results)
    rkey = batch_result_key("doc_a", "batch_0001")
    out = dict(corrupted[rkey])
    out["result_sha256"] = "0" * 64
    corrupted[rkey] = out

    with pytest.raises(BatchCheckpointError, match="恢复路径"):
        _execute(blocks, manifest, FakeDraft(), stage_results=corrupted)


# ---------------------------------------------------------------------------
# L12 每次调用 usage 独立记录、正确累计；未知用量如实标记
# ---------------------------------------------------------------------------


def test_each_call_usage_recorded_independently_and_totals_accumulate():
    blocks, manifest = _run_env()
    n = len(manifest["batches"])
    per_call = [{"prompt_tokens": 11 * (i + 1), "completion_tokens": 3 * (i + 1)}
                for i in range(n)]
    usages = iter(per_call)

    class _Seq(FakeDraft):
        def __call__(self, batch, content, understandings):
            self.calls.append(batch.batch_id)
            return [{"key": "o1", "otype": "section", "title": "t", "body": "b",
                     "source_keys": [content["source_evidence"][0]["key"]],
                     "image_refs": [], "relations": []}], next(usages), 1

    records = []
    report, _, _ = _execute(blocks, manifest, _Seq(), on_call=records.append)
    assert len(report.calls) == n
    assert [c.usage["prompt_tokens"] for c in report.calls] == \
        [u["prompt_tokens"] for u in per_call]
    assert [c.usage["completion_tokens"] for c in report.calls] == \
        [u["completion_tokens"] for u in per_call]
    assert report.prompt_tokens_total == sum(u["prompt_tokens"] for u in per_call)
    assert report.completion_tokens_total == sum(u["completion_tokens"] for u in per_call)
    assert len(records) == n, "on_call 每次调用一条（M 接 timed/record_call）"


def test_unknown_usage_marked_not_fabricated():
    blocks, manifest = _run_env()
    report, results, _ = _execute(blocks, manifest, FakeDraft(unknown_usage=True))
    assert report.usage_unknown_count >= 1
    assert report.prompt_tokens_total == 0
    out = ModelBatchOutput.model_validate(
        results[batch_result_key("doc_a", "batch_0001")])
    assert out.usage["model"] == "qwen3.8-max-0902"
    assert out.usage.get("usage_unknown") is True


# ---------------------------------------------------------------------------
# persist 失败 → 已完成批次保留（恢复语义的基础）
# ---------------------------------------------------------------------------


def test_persist_failure_midrun_keeps_completed_batches():
    blocks, manifest = _run_env()
    results = {}
    persist_state = {"n": 0}

    def persist():
        persist_state["n"] += 1
        if persist_state["n"] >= 3:  # 第3次落库时故障
            raise RuntimeError("注入故障：检查点落库失败")

    draft = FakeDraft()
    with pytest.raises(RuntimeError, match="落库失败"):
        execute_batches(manifest=manifest, blocks=blocks, image_entries=[],
                        stage_results=results, persist=persist, draft=draft,
                        budget=BUDGET, source_sha256="b" * 64)
    assert results[batch_result_key("doc_a", "batch_0001")]["status"] == "done"
    draft2 = FakeDraft()
    report, _, _ = _execute(blocks, manifest, draft2, stage_results=results)
    assert "batch_0001" not in draft2.calls  # 已完成批次不重跑
    assert report.done_ids


# ---------------------------------------------------------------------------
# OBS-A-001：带图批次规划/执行/恢复的输入哈希口径一致；视觉变化不得复用旧结果
# ---------------------------------------------------------------------------

_IMG_ENTRY = {"asset_ref": "img_01.png", "section_id": "sec_001",
              "caption": "（虚构图注）演示界面"}
_VISION_V1 = [{"asset_ref": "img_01.png", "description": "（虚构视觉描述v1）",
               "ocr_text": "模板下载", "uncertainties": []}]


def _image_env(budget=None):
    parsed = _parsed(
        [_step(1, "sec_001", ["第1章"], 0, ["（虚构演示）核对页面（虚构正文）。" * 10],
               image_refs=["img_01.png"])],
        images=[_image("img_01.png", "sec_001", 1, ["第1章"])])
    blocks = build_source_blocks(parsed)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902",
                            budget=budget or LongtextBudget(target_chars=1200),
                            source_sha256="b" * 64,
                            image_entries=[_IMG_ENTRY], vision=_VISION_V1)
    return blocks, manifest


def test_batch_with_images_plan_execute_resume_share_one_hash_scope():
    blocks, manifest = _image_env()
    draft = FakeDraft()
    report, results, _ = _execute(blocks, manifest, draft,
                                  image_entries=[_IMG_ENTRY],
                                  understandings=_VISION_V1)
    assert report.done_ids and report.failed == []
    stored = ModelBatchOutput.model_validate(
        results[batch_result_key("doc_a", report.done_ids[0])])
    assert stored.usage["model"] == "qwen3.8-max-0902"

    resume = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, resume,
                                    image_entries=[_IMG_ENTRY],
                                    understandings=_VISION_V1,
                                    stage_results=dict(results))
    assert resume.calls == [], "同视觉输入恢复不得重跑已完成批次"
    assert len(report2.skipped_done) == len(report.done_ids)


def test_changed_vision_input_rebuilds_instead_of_reusing():
    blocks, manifest = _image_env()
    draft = FakeDraft()
    _, results, _ = _execute(blocks, manifest, draft,
                             image_entries=[_IMG_ENTRY], understandings=_VISION_V1)
    vision_v2 = [dict(_VISION_V1[0], description="（虚构视觉描述v2，内容不同）")]

    draft2 = FakeDraft()
    report2, results2, _ = _execute(blocks, manifest, draft2,
                                    image_entries=[_IMG_ENTRY],
                                    understandings=vision_v2,
                                    stage_results=dict(results))
    assert report2.rebuilt_manifest and "输入指纹" in report2.rebuilt_manifest
    assert draft2.calls, "视觉输入变化必须重跑（不复用旧结果）"
    assert results2[batch_manifest_key("doc_a")]["generation"] == 1


# ---------------------------------------------------------------------------
# OBS-A-005：截断子批保持图文归属；无合法切点时明确截断失败
# ---------------------------------------------------------------------------


def test_truncation_split_keeps_image_with_anchor_text():
    parsed = _parsed([_step(1, "sec_001", ["第1章"], 0,
                            ["（虚构演示）" * 40, "（虚构演示）" * 40, "（虚构演示）" * 40],
                            image_refs=["img_01.png"])],
                     images=[_image("img_01.png", "sec_001", 1, ["第1章"])])
    blocks = build_source_blocks(parsed)
    assert [b["kind"] for b in blocks] == ["paragraph", "paragraph", "paragraph", "image"]
    budget = LongtextBudget(target_chars=3000)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64, image_entries=[_IMG_ENTRY])
    assert len(manifest["batches"]) == 1
    draft = FakeDraft(truncate_over_chars=1)
    report, results, _ = _execute(blocks, manifest, draft, budget=budget,
                                  image_entries=[_IMG_ENTRY])
    stored = results[batch_manifest_key("doc_a")]["batches"]
    children = [b for b in stored if b["parent_batch_id"]]
    assert children, "4块批次存在合法切点，应子批重切"
    for child in children:
        owned = [blocks[i]
                 for rng in child["ranges"] for i in range(rng["start_block"],
                                                           rng["end_block"] + 1)]
        img_ids = {b["block_id"] for b in owned if b["kind"] == "image"}
        owned_ids = {b["block_id"] for b in owned}
        for img_id in img_ids:
            anchor = next(b["anchor_block_id"] for b in blocks
                          if b["block_id"] == img_id)
            assert anchor in owned_ids, "图片与锚点文本必须同批拥有"


def test_two_block_image_batch_without_legal_cut_fails_explicitly():
    blocks, manifest = _image_env(budget=LongtextBudget(target_chars=12000))
    assert len(manifest["batches"]) == 1
    draft = FakeDraft(truncate_over_chars=1)
    report, results, _ = _execute(blocks, manifest, draft,
                                  budget=LongtextBudget(target_chars=12000, max_depth=1),
                                  image_entries=[_IMG_ENTRY])
    stored = results[batch_manifest_key("doc_a")]["batches"]
    assert not [b for b in stored if b["parent_batch_id"]], "无合法切点不得产生拆散图文的子批"
    assert report.failed and report.failed[0]["status"] == "truncated"


# ---------------------------------------------------------------------------
# OBS-A-006：子批受批次数上限约束
# ---------------------------------------------------------------------------


def test_subbatches_respect_max_batches_cap():
    lines = [("（虚构演示）" * 40)] * 4  # 4 个 200 字符段 → 2 批（target=1600）
    parsed = _parsed([_section(1, ["第1章"], lines)])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=1600, max_batches=2, max_depth=2)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64)
    assert len(manifest["batches"]) == 2
    draft = FakeDraft(truncate_over_chars=1)
    report, results, _ = _execute(blocks, manifest, draft, budget=budget)
    stored = results[batch_manifest_key("doc_a")]["batches"]
    assert len(stored) == 2, "达到批次数上限后不得再追加子批"
    assert len(draft.calls) == 2, "不发出超限子批调用"
    assert [f["status"] for f in report.failed] == ["truncated", "truncated"]


# ---------------------------------------------------------------------------
# OBS-A-007：截断调用保留已知 usage 与实际尝试次数
# ---------------------------------------------------------------------------


def test_truncation_preserves_known_usage_and_attempts():
    budget = LongtextBudget(target_chars=2000, max_depth=1)
    blocks, manifest = _run_env(budget=budget)

    class _TruncateAlways(FakeDraft):
        def __call__(self, batch, content, understandings):
            self.calls.append(batch.batch_id)
            raise QwenOutputTruncatedError(
                "（虚构模拟）输出被截断",
                usage={"prompt_tokens": 7, "completion_tokens": 2}, attempts=3)

    draft = _TruncateAlways()
    records = []
    report, results, _ = _execute(blocks, manifest, draft, budget=budget,
                                  on_call=records.append)
    assert report.failed and all(f["status"] == "truncated" for f in report.failed)
    for call in report.calls:
        assert call.usage["prompt_tokens"] == 7
        assert call.usage["completion_tokens"] == 2
        assert call.attempts == 3
    assert report.prompt_tokens_total == 7 * len(report.calls)
    for f in report.failed:
        out = ModelBatchOutput.model_validate(results[batch_result_key("doc_a", f["batch_id"])])
        assert out.usage["prompt_tokens"] == 7 and out.attempts == 3
