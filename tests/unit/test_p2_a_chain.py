"""P2-A 串联验证（OBS-A-008 连接缺口）：MockTransport Qwen 严格校验输出
→ executor 批次持久化/恢复 → aggregate 跨批汇总。

此前 executor/aggregate 测试各自使用手工构造的顶层 ``source_keys`` 草稿，未证明
真实批次产出（来源键在 ``source.locator.evidence_keys``）能进入汇总。本文件用
真实 ``QwenText.batch_draft_objects``（含全部严格校验）作为 draft callable 跑通
executor，再以其 ModelBatchOutput 产出喂 aggregate，要求结果非空、来源全覆盖、
无异常。全程 Mock，无真实端点。
"""
import json

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenText
from brflow.knowledge.contracts import batch_result_key
from brflow.pipeline.longtext import (
    LongtextBudget,
    aggregate_batches,
    build_source_blocks,
    execute_batches,
    plan_batches,
)
from tests.unit.test_p2_a_chunking import _parsed, _section


def _response(payload):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
        "message": {"content": json.dumps(payload), "reasoning_content": "DO NOT STORE"}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 4}})


def _client(settings, handler):
    settings.qwen_api_key = SecretStr("fictional-key-for-tests")
    return QwenClient(settings, transport=httpx.MockTransport(handler), sleep=lambda _: None)


def _chain_env(settings):
    """三文本块 → 两批：批1 = 流程+步骤一（同批内关系），批2 = 步骤二。"""
    sec1 = _section(1, ["第1章"], ["（虚构演示）" * 10, "（虚构演示）步骤一。" * 10])
    sec2 = _section(2, ["第2章"], ["（虚构演示）步骤二。" * 20])
    parsed = _parsed([sec1, sec2])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=1500,
                            hard_input_chars=settings.qwen_max_input_chars)
    manifest = plan_batches(blocks, task_id="task_chain", document_id="doc_chain",
                            prompt_version=QwenText.batch_prompt_version,
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="c" * 64)
    assert len(manifest["batches"]) == 2, "夹具前提：流程+步骤一同批、步骤二另一批"
    return blocks, manifest, budget


def _handler_which_fails_if_called():
    def handler(request):
        raise AssertionError("恢复阶段不得再发起模型调用")
    return handler


def test_mock_qwen_through_executor_into_aggregate(settings):
    blocks, manifest, budget = _chain_env(settings)
    calls = []

    def handler(request):
        calls.append(1)
        body = json.loads(request.content)
        content = json.loads(body["messages"][1]["content"])
        if content["batch"]["batch_id"].endswith("0001"):
            return _response({"objects": [
                {"key": "f1", "otype": "process", "title": "（虚构）演示流程",
                 "body": "流程总述（虚构正文）。",
                 "source_keys": ["blk_00000"], "image_refs": [],
                 "relations": [{"step_key": "st1", "position": 1,
                                "conditions": {"note": "（虚构条件）演示环境"}}]},
                {"key": "st1", "otype": "step", "title": "（虚构）步骤一",
                 "body": "步骤一正文（虚构）。", "source_keys": ["blk_00001"],
                 "image_refs": [], "relations": []}]})
        return _response({"objects": [
            {"key": "st2", "otype": "step", "title": "（虚构）步骤二",
             "body": "步骤二正文（虚构）。", "source_keys": ["blk_00002"],
             "image_refs": [], "relations": []}]})

    # 真实批次整理作为 draft callable（含严格校验），usage/attempts 来自元数据
    def draft_callable(batch, content, understandings):
        drafts = text.batch_draft_objects(content, understandings)
        meta = text.call_metadata()
        assert meta["prompt_version"] == "p2-prompt-v1"
        return drafts, meta["usage"], meta["attempts"]

    text = QwenText(_client(settings, handler), settings)
    stage_results = {}
    persist_calls = []
    report = execute_batches(
        manifest=manifest, blocks=blocks, image_entries=[],
        stage_results=stage_results, persist=lambda: persist_calls.append(1),
        draft=draft_callable, budget=budget, source_sha256="c" * 64,
        understandings=[])
    assert report.failed == [] and len(report.done_ids) == 2
    assert report.usage_unknown_count == 0, "Mock usage 必须如实入账"
    assert len(persist_calls) >= 3, "清单+每批产出逐批落库"
    assert len(calls) == 2, "两批各一次调用"

    # 恢复：同检查点重跑 → 全部跳过，零调用（handler 若被调用即失败）
    text2 = QwenText(_client(settings, _handler_which_fails_if_called()), settings)

    def draft_callable_resume(batch, content, understandings):
        drafts = text2.batch_draft_objects(content, understandings)
        meta = text2.call_metadata()
        return drafts, meta["usage"], meta["attempts"]

    report2 = execute_batches(
        manifest=manifest, blocks=blocks, image_entries=[],
        stage_results=stage_results, persist=lambda: None,
        draft=draft_callable_resume, budget=budget, source_sha256="c" * 64,
        understandings=[])
    assert len(report2.skipped_done) == 2 and report2.calls == []

    # aggregate 消费真实批次产出（来源键在 source.locator.evidence_keys）
    ranges = {b.batch_id: (b.ranges[0].start_block, b.ranges[0].end_block)
              for b in manifest["batches"]}
    batch_outputs = [stage_results[batch_result_key("doc_chain", b.batch_id)]
                     for b in manifest["batches"]]
    result = aggregate_batches(batch_outputs, ranges, block_count=len(blocks),
                               image_block_ids=set())
    assert len(result.accepted) == 3, "真实校验产出必须进入汇总（OBS-A-008）"
    assert result.anomalies == [], "端到端干净产出：无异常"
    assert {d["key"] for d in result.accepted} == {"f1", "st1", "st2"}
    entry = result.flows["f1"][0]
    assert entry["step_key"] == "st1" and entry["position"] == 1
    assert entry["conditions"] == {"note": "（虚构条件）演示环境"}, \
        "草稿关系条件经真实链路保留（OBS-A-009）"
    assert [e["step_key"] for e in result.flows["f1"]] == ["st1"], \
        "st2 已接受但不越权接入他批流程：跨批步骤接线依赖 M 的全局标识重指向（OBS-A-010）"
    assert "flow_key_span_batches" not in {a["code"] for a in result.anomalies}, \
        "本夹具两批流程 key 不同名，不触发同名合并告警"


def test_metadata_versions_differ_per_call_type(settings):
    blocks, manifest, budget = _chain_env(settings)
    parsed = _parsed([_section(1, ["第1章"], ["单文档段落。（虚构演示）"])])

    def handler(request):
        body = json.loads(request.content)
        content = json.loads(body["messages"][1]["content"])
        if "batch" in content:  # 批次请求
            keys = [e["key"] for e in content["source_evidence"]]
            return _response({"objects": [{"key": "o_b", "otype": "section",
                "title": "t", "body": "b", "source_keys": keys,
                "image_refs": [], "relations": []}]})
        return _response({"objects": [{"key": "o_doc", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["C1"],
            "image_refs": [], "relations": []}]})

    from brflow.pipeline.longtext import assemble_batch_payload

    text = QwenText(_client(settings, handler), settings)
    text.draft_objects(parsed, [])
    assert text.call_metadata()["prompt_version"] == "qwen-grounded-text-v2"
    first = manifest["batches"][0]
    content_env = assemble_batch_payload(first, blocks, [])
    text.batch_draft_objects(content_env["content"], [])
    assert text.call_metadata()["prompt_version"] == "p2-prompt-v1"
    assert text.call_metadata()["usage"]["prompt_tokens"] == 9
