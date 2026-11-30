"""P2-A QwenText 批次整理：批次输入组装 → 单批整理（复用严格校验）。

批次方法（``batch_draft_objects``）消费 ``assemble_batch_payload`` 的 content dict：
- ``source_evidence`` 是本批拥有来源；``context_blocks`` 是相邻批只读重叠上下文，
  **禁止引用为 source_keys**（只读上下文不得产生对象归属）；
- ``images`` 是本批拥有图片；全部图片必须保留引用且与来源同章节；
- 全部来源证据必须有对象覆盖；prompt_version 冻结为 ``p2-prompt-v1``，
  与 chunking.DEFAULT_PROMPT_VERSION 同步（清单版本比对依赖此一致）。
测试经 MockTransport 走真实 HTTP 客户端，无真实端点、无业务数据。
"""
import json

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenOutputTruncatedError, QwenText
from brflow.config import Settings
from brflow.errors import BrflowError
from brflow.pipeline.longtext import (
    DEFAULT_PROMPT_VERSION,
    LongtextBudget,
    assemble_batch_payload,
    build_source_blocks,
    plan_batches,
)
from tests.unit.test_p2_a_chunking import _image, _parsed, _section


def _response(payload):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
        "message": {"content": json.dumps(payload), "reasoning_content": "DO NOT STORE"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3}})


def _client(settings, handler):
    settings.qwen_api_key = SecretStr("fictional-key-for-tests")
    return QwenClient(settings, transport=httpx.MockTransport(handler), sleep=lambda _: None)


def _batch_content(settings, *, sections=1, lines=("（虚构演示）段落内容。", "（虚构演示）第二段。"),
                   with_image=False, target_chars=100000):
    sec = _section(1, ["第1章"], list(lines) * sections)
    if with_image:
        sec["image_refs"] = ["img_01.png"]
    parsed = _parsed([sec], images=[_image("img_01.png", "sec_001", 1, ["第1章"])]
                     if with_image else [])
    image_entries = ([{"asset_ref": "img_01.png", "section_id": "sec_001",
                       "caption": "（虚构图注）演示界面"}] if with_image else [])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=target_chars,
                            hard_input_chars=settings.qwen_max_input_chars)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            prompt_version=QwenText.batch_prompt_version,
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64, image_entries=image_entries)
    first = manifest["batches"][0]
    return assemble_batch_payload(first, blocks, image_entries), manifest, blocks


def test_batch_prompt_version_frozen_and_matches_chunking_default():
    assert QwenText.batch_prompt_version == "p2-prompt-v1"
    assert QwenText.batch_prompt_version == DEFAULT_PROMPT_VERSION, \
        "清单 prompt_version 与批次提示词版本必须同步演进"


def test_batch_draft_objects_merges_and_carries_source_conditions(settings):
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return _response({"objects": [{"key": "o_sec", "otype": "section",
            "title": "（虚构演示）章节", "body": "（虚构整理正文）",
            "source_keys": ["blk_00000", "blk_00001"], "image_refs": [],
            "relations": []}]})

    settings_q = settings
    content_env, _, _ = _batch_content(settings_q)
    text = QwenText(_client(settings_q, handler), settings_q)
    result = text.batch_draft_objects(content_env["content"], [])
    assert [o["key"] for o in result] == ["o_sec"]
    merged = result[0]
    assert merged["source"]["locator"]["evidence_keys"] == ["blk_00000", "blk_00001"]
    assert len(merged["source"]["evidence_sources"]) == 2
    # 请求内容为完整组装 dict（含 images/vision 键）；模型参数走配置
    sent = json.loads(requests[0]["messages"][1]["content"])
    assert set(sent) >= {"source_evidence", "context_blocks", "sections", "images", "vision"}
    assert requests[0]["model"] == settings_q.qwen_text_model
    usage = text.call_metadata()
    assert usage["usage"]["prompt_tokens"] == 5 and usage["attempts"] == 1


def test_batch_preserves_restricted_labels_and_conditions(settings):
    def handler(_):
        return _response({"objects": [{"key": "o_sec", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["blk_00000"],
            "image_refs": [], "relations": []}]})

    sec = _section(1, ["第1章"], ["受限段落。"])
    sec["access_labels"] = ["restricted-demo"]
    sec["applicability"] = {"env": "demo-a"}
    parsed = _parsed([sec])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=100000,
                            hard_input_chars=settings.qwen_max_input_chars)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64)
    assembled = assemble_batch_payload(manifest["batches"][0], blocks, [])
    text = QwenText(_client(settings, handler), settings)
    merged = text.batch_draft_objects(assembled["content"], [])[0]
    assert merged["access_labels"] == ["restricted-demo"]
    assert merged["applicability"] == {"env": "demo-a"}


def test_batch_rejects_source_keys_pointing_at_context_blocks(settings):
    parsed = _parsed([_section(1, ["第1章"], ["（虚构演示）" * 40]),
                      _section(2, ["第2章"], ["（虚构演示）" * 40])])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=700,
                            hard_input_chars=settings.qwen_max_input_chars)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64)
    assert len(manifest["batches"]) >= 2
    second = manifest["batches"][1]
    assert second.context_refs, "第二批必须携带只读上下文（测试前提）"
    context_key = second.context_refs[0]
    assembled = assemble_batch_payload(second, blocks, [])
    captured = {}

    def handler_capture(request):
        captured["content"] = json.loads(request.content)["messages"][1]["content"]
        # 模型把只读上下文块当作来源引用 → 必须拒绝
        return _response({"objects": [{"key": "o_ctx", "otype": "section",
            "title": "t", "body": "b", "source_keys": [context_key],
            "image_refs": [], "relations": []}]})

    text = QwenText(_client(settings, handler_capture), settings)
    with pytest.raises(BrflowError, match="来源"):
        text.batch_draft_objects(assembled["content"], [])
    sent = json.loads(captured["content"])
    ctx_keys = {e["key"] for e in sent["context_blocks"]}
    assert context_key in ctx_keys, "只读上下文以独立键携带，供提示词禁止引用"


def test_batch_rejects_incomplete_coverage(settings):
    def handler(_):
        return _response({"objects": [{"key": "o_half", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["blk_00000"],
            "image_refs": [], "relations": []}]})

    content_env, _, _ = _batch_content(settings, sections=4)
    text = QwenText(_client(settings, handler), settings)
    with pytest.raises(BrflowError, match="遗漏来源"):
        text.batch_draft_objects(content_env["content"], [])


def test_batch_rejects_missing_image_ref(settings):
    def handler(_):
        return _response({"objects": [{"key": "o_noimg", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["blk_00000", "blk_00001"],
            "image_refs": [], "relations": []}]})

    content_env, _, _ = _batch_content(settings, with_image=True)
    text = QwenText(_client(settings, handler), settings)
    with pytest.raises(BrflowError, match="配图"):
        text.batch_draft_objects(content_env["content"], [])


def test_batch_rejects_cross_section_image_ref(settings):
    def handler(_):
        return _response({"objects": [{"key": "o_cross", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["blk_00000"],
            "image_refs": ["img_01.png"], "relations": []}]})

    # 图片在第2章，草稿来源在第1章 → 跨章节引用拒绝
    sec1 = _section(1, ["第1章"], ["第一段。"])
    sec2 = _section(2, ["第2章"], ["第二段。"])
    sec2["image_refs"] = ["img_01.png"]
    parsed = _parsed([sec1, sec2], images=[_image("img_01.png", "sec_002", 2, ["第2章"])])
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget(target_chars=100000,
                            hard_input_chars=settings.qwen_max_input_chars)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            model_identifier="qwen3.8-max-0902", budget=budget,
                            source_sha256="b" * 64)
    batch = next(b for b in manifest["batches"]
                 if any(r.start_block == 0 for r in b.ranges))
    assembled = assemble_batch_payload(batch, blocks, [])
    keys = [e["key"] for e in assembled["content"]["source_evidence"]]
    # 动态引用第一批首个文本块，图片属于第2章块
    def handler_dyn(_):
        return _response({"objects": [{"key": "o_cross", "otype": "section",
            "title": "t", "body": "b", "source_keys": [keys[0]],
            "image_refs": ["img_01.png"], "relations": []}]})

    text = QwenText(_client(settings, handler_dyn), settings)
    with pytest.raises(BrflowError, match="章节"):
        text.batch_draft_objects(assembled["content"], [])


def test_batch_input_over_limit_rejected_not_truncated(settings, monkeypatch):
    content_env, _, _ = _batch_content(settings)
    # 防御性双查：规划器已限制单批尺寸，此处对绕过规划的组装内容兜底拒绝
    monkeypatch.setattr(settings, "qwen_max_input_chars", 10)
    text = QwenText(_client(settings, lambda _: _response({"objects": []})), settings)
    with pytest.raises(BrflowError, match="上限"):
        text.batch_draft_objects(content_env["content"], [])


# ---------------------------------------------------------------------------
# OBS-A-013：调用元数据按本次实际调用返回提示词版本（单文档 / 批次各自正确）
# ---------------------------------------------------------------------------


def test_single_document_call_metadata_reports_grounded_version(settings):
    parsed = _parsed([_section(1, ["第1章"], ["单文档段落。（虚构演示）"])])

    def handler(_):
        return _response({"objects": [{"key": "o_doc", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["C1"],
            "image_refs": [], "relations": []}]})

    text = QwenText(_client(settings, handler), settings)
    text.draft_objects(parsed, [])
    assert text.call_metadata()["prompt_version"] == "qwen-grounded-text-v2"


def test_batch_call_metadata_reports_p2_prompt_version(settings):
    content_env, _, _ = _batch_content(settings)

    def handler(_):
        return _response({"objects": [{"key": "o_sec", "otype": "section",
            "title": "t", "body": "b", "source_keys": ["blk_00000", "blk_00001"],
            "image_refs": [], "relations": []}]})

    text = QwenText(_client(settings, handler), settings)
    text.batch_draft_objects(content_env["content"], [])
    assert text.call_metadata()["prompt_version"] == "p2-prompt-v1", \
        "批次调用元数据不得错标为单文档提示词版本"


# ---------------------------------------------------------------------------
# OBS-A-012：仅 length 截断可重切；过滤/未知结束原因明确失败，不派生子批
# ---------------------------------------------------------------------------


def _finish_response(finish):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish,
        "message": {"content": "{}", "reasoning_content": "DO NOT STORE"}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 1}})


def test_length_finish_is_resplittable_truncation(settings):
    content_env, _, _ = _batch_content(settings)
    text = QwenText(_client(settings, lambda _: _finish_response("length")), settings)
    with pytest.raises(QwenOutputTruncatedError, match="截断"):
        text.batch_draft_objects(content_env["content"], [])


def test_content_filter_finish_is_failure_not_resplit_truncation(settings):
    content_env, _, _ = _batch_content(settings)
    text = QwenText(_client(settings, lambda _: _finish_response("content_filter")),
                    settings)
    with pytest.raises(BrflowError, match="未正常完成") as exc:
        text.batch_draft_objects(content_env["content"], [])
    assert not isinstance(exc.value, QwenOutputTruncatedError), \
        "过滤结束原因不得归入可重切截断（否则会派生额外子批调用）"
