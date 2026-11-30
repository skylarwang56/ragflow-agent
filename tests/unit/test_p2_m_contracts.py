"""P2 阶段0契约增量测试（唯一维护者：主控M）。

冻结范围（P2 计划 §11 阶段0，2026-11-02）：
1. 新增批次输入输出：ModelBatchInput / ModelBatchOutput / BatchRange 与
   批次检查点键约定（复用 tasks.stage_results + checkpoint.items JSON 字段）；
2. 检查处置映射：ConsistencyStatus 增 CHECK_FAILED、CheckDisposition 与
   各状态的合法处置集合；
3. 单文档布局差异：REMOTE_LAYOUT 常量、PublishPlan.layout、
   AssetRemoteState.via 与"一源文档版本恰一远端 document"不变量辅助；
4. 统一 MD 规范块标记常量（可读正文 + 唯一完整规范 JSON 块）；
5. P2 共享虚构样例（delivery_samples 增量）可导入且自洽。

纪律：本文件只测契约形态与不变量，不实现 A/B/C 的业务逻辑。
"""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    CONSISTENCY_STATUS_BY_FINDING_KIND,
    MD_JSON_FENCE_INFO,
    P2_CONTRACTS_VERSION,
    ALLOWED_DISPOSITIONS,
    AssetRemoteState,
    BatchRange,
    CheckDisposition,
    ConsistencyStatus,
    ModelBatchInput,
    ModelBatchOutput,
    PublishPlan,
    REMOTE_LAYOUT_LEGACY,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    batch_manifest_key,
    batch_result_key,
)
from brflow.models.enums import FindingKind

from tests.unit.delivery_samples import (
    fictional_cross_batch_flow,
    fictional_image_text_trio,
    fictional_multi_image_source,
    fictional_p2_batch_manifest,
    fictional_p2_longtext_sections,
)


# ---------------------------------------------------------------------------
# 0. 契约版本边界：P1 bundle 契约不受 P2 增量影响
# ---------------------------------------------------------------------------


def test_p2_contract_version_declared_and_p1_bundle_version_unchanged():
    """P2 增量有自己的版本号；P1 bundle 契约 v3 保持不变（旧快照仍可加载）。"""
    from brflow.knowledge.contracts import CONTRACT_VERSION

    assert CONTRACT_VERSION == "knowledge-contracts-v3"
    assert P2_CONTRACTS_VERSION == "p2-contracts-v1"


# ---------------------------------------------------------------------------
# 1. 批次输入输出（模型输入批次 ≠ Object ≠ 知识chunk ≠ 远端document）
# ---------------------------------------------------------------------------


def test_model_batch_input_frozen_and_hash_required():
    batch = ModelBatchInput(
        batch_id="batch_demo_0001",
        task_id="task_demo_001",
        document_id="doc_demo",
        ranges=[BatchRange(start_block=0, end_block=40, heading_path=["第1章（虚构）"])],
        strategy_version="p2-longtext-v1",
        prompt_version="p2-prompt-v1",
        model_identifier="qwen3.8-max-0902",
        input_sha256="a" * 64,
    )
    with pytest.raises(ValidationError):
        batch.batch_id = "tampered"  # frozen：构造后赋值即抛错


def test_model_batch_input_requires_nonempty_ranges_and_sha():
    with pytest.raises(ContractError):
        ModelBatchInput(
            batch_id="batch_demo_0002", task_id="t", document_id="d",
            ranges=[], strategy_version="s", prompt_version="p",
            model_identifier="m", input_sha256="a" * 64)
    with pytest.raises(ContractError):
        ModelBatchInput(
            batch_id="batch_demo_0003", task_id="t", document_id="d",
            ranges=[BatchRange(start_block=0, end_block=1)],
            strategy_version="s", prompt_version="p",
            model_identifier="m", input_sha256="too-short")


def test_batch_range_bounds_and_parent_subbatch():
    # 闭区间语义：start==end 是合法单块（超长单段子切的最小形态）
    single = BatchRange(start_block=5, end_block=5)
    assert single.start_block == single.end_block == 5
    with pytest.raises(ContractError):
        BatchRange(start_block=7, end_block=3)  # 逆序拒绝
    child = ModelBatchInput(
        batch_id="batch_demo_sub_1", task_id="t", document_id="d",
        ranges=[BatchRange(start_block=0, end_block=2)],
        strategy_version="s", prompt_version="p", model_identifier="m",
        input_sha256="b" * 64, parent_batch_id="batch_demo_0001")
    assert child.parent_batch_id == "batch_demo_0001"  # 截断子批可溯源


def test_batch_ranges_adjacent_no_gap_no_overlap():
    """相邻批次边界（闭区间）：next.start == prev.end + 1，无漏块无重叠。

    重叠/漏块是**批次清单级**不变量（跨多条 BatchRange），不在单条范围模型
    内校验；清单组装方（A）负责，样例测试以下一条相邻断言钉住该边界。
    """
    a = BatchRange(start_block=0, end_block=29)
    b = BatchRange(start_block=30, end_block=59)
    assert a.end_block + 1 == b.start_block  # 相邻
    assert BatchRange(start_block=29, end_block=59).start_block == 29  # 单条自身合法


def test_model_batch_output_status_and_truncated_requires_error():
    ok = ModelBatchOutput(
        batch_id="batch_demo_0001", status="done", drafts=[{"key": "s1"}],
        result_sha256="c" * 64, usage={"model": "qwen3.8-max-0902",
                                       "prompt_tokens": 100, "completion_tokens": 200},
        duration_ms=1500, attempts=1)
    assert ok.status == "done"
    with pytest.raises(ContractError):
        ModelBatchOutput(batch_id="b", status="truncated", drafts=[],
                         result_sha256="c" * 64, usage={}, duration_ms=0, attempts=1)
    # usage 必须记录模型名（未返回用量时 tokens 置 None 并记 usage_unknown）
    unknown = ModelBatchOutput(
        batch_id="b2", status="done", drafts=[],
        result_sha256="c" * 64,
        usage={"model": "m", "prompt_tokens": None, "completion_tokens": None,
               "usage_unknown": True},
        duration_ms=1, attempts=1)
    assert unknown.usage["usage_unknown"] is True


def test_batch_checkpoint_key_convention():
    """检查点键约定冻结：清单键 + 每批结果键（复用既有 stage_results JSON 字段）。"""
    assert batch_manifest_key("doc_1") == "text:doc_1:batches"
    assert batch_result_key("doc_1", "batch_demo_0001") == "text:doc_1:batch:batch_demo_0001"


def test_fictional_batch_manifest_sample_self_consistent():
    manifest = fictional_p2_batch_manifest()
    assert manifest["strategy_version"] == "p2-longtext-v1"
    batch_ids = [b.batch_id for b in manifest["batches"]]
    assert len(batch_ids) == len(set(batch_ids))
    # 范围按闭区间语义连续覆盖：相邻批 next.start == prev.end + 1（无漏块无重叠）
    ordered = sorted(manifest["batches"], key=lambda b: b.ranges[0].start_block)
    for prev, nxt in zip(ordered, ordered[1:]):
        assert prev.ranges[-1].end_block + 1 == nxt.ranges[0].start_block


# ---------------------------------------------------------------------------
# 2. 检查处置映射（五态 + 合法处置集合）
# ---------------------------------------------------------------------------


def test_consistency_status_has_five_states():
    assert {s.value for s in ConsistencyStatus} == {
        "unchecked", "pending_confirm", "source_conflict",
        "confirmed_consistent", "check_failed"}


def test_finding_kind_maps_to_consistency_status():
    m = CONSISTENCY_STATUS_BY_FINDING_KIND
    assert m[FindingKind.OCR_VISION_CONFLICT] is ConsistencyStatus.SOURCE_CONFLICT
    assert m[FindingKind.MISSING_CONTEXT] is ConsistencyStatus.PENDING_CONFIRM


def test_check_disposition_frozen_and_basis_bound():
    d = CheckDisposition(
        disposition_id="disp_demo_0001", subject_type="asset", subject_id="image_01",
        status=ConsistencyStatus.SOURCE_CONFLICT, finding_ids=["find_1"],
        action="keep_with_note", note="保留来源并附警示（虚构演示）",
        decided_by="reviewer-demo-1", decided_at="2026-11-02T09:00:00+08:00",
        basis_hashes={"object:sec_demo_001:v1": "h1", "vision:und_1": "h2"})
    with pytest.raises(ValidationError):
        d.action = "pending_manual"  # frozen：构造后赋值即抛错


def test_disposition_action_allowed_per_status():
    # 冲突：可保留并备注 / 修订后重查 / 留待确认
    CheckDisposition(
        disposition_id="d1", subject_type="asset", subject_id="a1",
        status=ConsistencyStatus.SOURCE_CONFLICT, finding_ids=[],
        action="keep_with_note", decided_by="r", decided_at="t")
    # 检查失败不得"保留来源并备注"了事：必须重查/修订重查/留待确认
    with pytest.raises(ContractError):
        CheckDisposition(
            disposition_id="d2", subject_type="asset", subject_id="a2",
            status=ConsistencyStatus.CHECK_FAILED, finding_ids=[],
            action="keep_with_note", decided_by="r", decided_at="t")
    ok = CheckDisposition(
        disposition_id="d3", subject_type="asset", subject_id="a3",
        status=ConsistencyStatus.CHECK_FAILED, finding_ids=[],
        action="recheck", decided_by="r", decided_at="t")
    assert ok.action == "recheck"
    # 机器一致不是人工一致：confirmed_consistent 无处置入口
    with pytest.raises(ContractError):
        CheckDisposition(
            disposition_id="d4", subject_type="asset", subject_id="a4",
            status=ConsistencyStatus.CONFIRMED_CONSISTENT, finding_ids=[],
            action="keep_with_note", decided_by="r", decided_at="t")


def test_allowed_dispositions_table_frozen_shape():
    assert ALLOWED_DISPOSITIONS[ConsistencyStatus.SOURCE_CONFLICT] == {
        "keep_with_note", "revise_and_recheck", "pending_manual"}
    assert ALLOWED_DISPOSITIONS[ConsistencyStatus.CHECK_FAILED] == {
        "recheck", "revise_and_recheck", "pending_manual"}
    assert ConsistencyStatus.CONFIRMED_CONSISTENT not in ALLOWED_DISPOSITIONS


# ---------------------------------------------------------------------------
# 3. 单文档布局（一源文档版本 → 恰一个远端 document）
# ---------------------------------------------------------------------------


def test_layout_constants_and_legacy_default_preserves_history():
    assert REMOTE_LAYOUT_SINGLE_DOCUMENT == "single_document_v1"
    assert REMOTE_LAYOUT_LEGACY == "per_unit_carriers_v1"
    # 旧计划 JSON（无 layout 字段）按历史值加载，不冒充新布局
    old = PublishPlan.model_validate({
        "batch_id": "pb_legacy", "bundle_business_sha256": "x" * 64,
        "target": {"base_url": "https://ragflow.example.invalid",
                   "dataset_id": "demo-dataset-0000"},
        "operator": "bob", "created_at": "2026-10-30T16:00:00+08:00",
        "actions": [],
    })
    assert old.layout == REMOTE_LAYOUT_LEGACY


def test_asset_remote_state_via_route_default_legacy():
    st = AssetRemoteState(asset_id="image_01")
    assert st.via == "carrier_document"  # P1 历史路线
    st2 = AssetRemoteState(asset_id="image_02", via="asset_interface")
    assert st2.via == "asset_interface"
    with pytest.raises(ValidationError):
        AssetRemoteState(asset_id="image_03", via="guess")


# ---------------------------------------------------------------------------
# 4. 统一 MD 规范块标记（可读正文 + 唯一完整规范 JSON 块）
# ---------------------------------------------------------------------------


def test_md_canonical_fence_marker_frozen():
    assert MD_JSON_FENCE_INFO == "json brflow-knowledge"
    from brflow.knowledge.contracts import canonical_md_json_block

    block = canonical_md_json_block(json.dumps({"schema_version": "brflow-knowledge-v1"}))
    assert block.startswith("```json brflow-knowledge\n")
    assert block.endswith("\n```")
    # 规范块内不是第二个围栏，不得产生嵌套歧义
    assert block.count("```") == 2


# ---------------------------------------------------------------------------
# 5. P2 共享虚构样例自洽
# ---------------------------------------------------------------------------


def test_longtext_sample_generator_deterministic_and_reaches_threshold():
    s1 = fictional_p2_longtext_sections(target_chars=500)
    s2 = fictional_p2_longtext_sections(target_chars=500)
    total = sum(len(sec["text"]) for sec in s1)
    assert total >= 500
    assert s1 == s2  # 同参数完全确定（检查点输入指纹可复现）
    assert all(sec["heading_path"] for sec in s1)  # 每节带标题路径


def test_cross_batch_flow_sample_covers_two_batches_and_shared_step():
    flow = fictional_cross_batch_flow()
    assert flow["batch_plan"]["batch_count"] == 2
    step_keys = [s["key"] for s in flow["drafts"] if s["otype"] == "step"]
    assert len(step_keys) >= 4
    # 复用步骤：同一 key 内容出现在两个流程关系里，且适用条件不同
    reused = flow["relations_shared_step"]
    assert len(reused) == 2
    assert reused[0]["conditions"] != reused[1]["conditions"]


def test_image_text_trio_covers_conflict_consistent_unverifiable():
    trio = fictional_image_text_trio()
    kinds = {item["expected_status"] for item in trio}
    assert kinds == {ConsistencyStatus.SOURCE_CONFLICT,
                     ConsistencyStatus.CONFIRMED_CONSISTENT,
                     ConsistencyStatus.PENDING_CONFIRM}
    # 冲突样例即计划 §5 固定样例：正文"模板下载"，图内容为"用户列表"
    conflict = [i for i in trio
                if i["expected_status"] is ConsistencyStatus.SOURCE_CONFLICT][0]
    assert "模板下载" in conflict["caption_or_body"]
    assert "用户列表" in conflict["vision_description"]


def test_multi_image_source_sample_reuses_one_source():
    """OBS-M-002 关闭条件：不同图片与刻意复用并存，字节与哈希对应，
    “全部同图”退化能被本测试识别。"""
    import hashlib as _hashlib

    src = fictional_multi_image_source(image_count=10)
    assert src["document_id"]
    assert len(src["images"]) == 10
    shas = [img["sha256"] for img in src["images"]]
    assert len(set(shas)) >= 2  # 全部同图退化在此被拒绝
    assert len(set(shas)) == 8  # 10 图中恰 2 处刻意同字节复用，其余互不相同
    by_sha: dict[str, list[dict]] = {}
    for img in src["images"]:
        by_sha.setdefault(img["sha256"], []).append(img)
    reused = {sha: entries for sha, entries in by_sha.items() if len(entries) >= 2}
    assert len(reused) == 2  # P04：同图不同上下文
    for entries in reused.values():
        assert len({e["context"] for e in entries}) >= 2  # 复用对上下文不同
        assert len({e["caption"] for e in entries}) >= 2  # 复用对图注不同
    # 图片字节与哈希对应：样例携带全部引用图的真实字节
    for sha, data in src["png_bytes"].items():
        assert _hashlib.sha256(data).hexdigest() == sha
    for img in src["images"]:
        assert src["png_bytes"][img["sha256"]]
        assert img["byte_size"] == len(src["png_bytes"][img["sha256"]])
