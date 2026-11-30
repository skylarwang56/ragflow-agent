"""P2-A 限制语义锁定：100000 是组装 JSON 字符数限制、8192 是应用输出 Token 上限。

两者都是应用侧限制（config.py 注释："应用侧上限，非模型上下文/输出能力声明"），
不是 Qwen 模型上下文窗口。长文分批在这两个限制之内工作；不允许删除限制，
也不允许把 stream=True 称为滚动处理（客户端恒 stream=False，分批=多批独立调用）。
"""
import json

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenText
from brflow.config import Settings
from brflow.errors import BrflowError
from brflow.pipeline.longtext import (
    LongtextBudget,
    assemble_batch_payload,
    build_source_blocks,
    plan_batches,
)


def _draft_result(source_key: str = "blk_00000") -> str:
    return json.dumps({"objects": [{"key": "o1", "otype": "section", "title": "（虚构演示）",
                                    "body": "（虚构演示正文）", "source_keys": [source_key],
                                    "image_refs": [], "relations": []}]}, ensure_ascii=False)


def _payload_response(content: str | None = None, usage=None):
    body = {"choices": [{"finish_reason": "stop",
                         "message": {"content": content or _draft_result()}}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def _qwen_text(settings, requests):
    settings.qwen_api_key = SecretStr("fictional-key-for-tests")
    def handler(request):
        requests.append(json.loads(request.content))
        return _payload_response()
    client = QwenClient(settings, transport=httpx.MockTransport(handler), sleep=lambda _: None)
    return QwenText(client, settings)


# ---------------------------------------------------------------------------
# 语义锁定：两个数字都是应用限制，不是模型上下文
# ---------------------------------------------------------------------------


def test_app_limits_are_defaults_in_settings():
    """100000/8192 是应用配置默认值；长文模块不得删除或绕过它们。"""
    s = Settings()
    assert s.qwen_max_input_chars == 100000
    assert s.qwen_max_output_tokens == 8192


def test_input_limit_applies_to_assembled_json_chars(settings):
    """qwen_max_input_chars 检查的是组装后 JSON 的字符数（len），不是模型能力。

    构造：组装 JSON 总长为 L；上限 = L 时放行、上限 = L-1 时拒绝——
    证明限制精确作用在组装 JSON 字符数上。
    """
    evidence = [{"key": "blk_00000", "body": "（虚构演示）" * 20,
                 "access_labels": ["general"], "applicability": {},
                 "source": {"locator": {"type": "docx_paragraph"}}}]
    parsed = {"proposed_objects": evidence, "sections": [], "images": []}
    assembled_len = len(json.dumps(
        {"source_evidence": evidence, "sections": [], "images": [], "vision": []},
        ensure_ascii=False))

    requests = []
    settings.qwen_max_input_chars = assembled_len
    text = _qwen_text(settings, requests)
    text.draft_objects(parsed, [])
    assert requests, "未超上限时必须正常调用"

    requests.clear()
    settings.qwen_max_input_chars = assembled_len - 1
    text = _qwen_text(settings, requests)
    with pytest.raises(BrflowError, match="上限"):
        text.draft_objects(parsed, [])
    assert requests == [], "超限必须拒绝且不发出任何模型请求"


def test_output_token_cap_sent_as_max_tokens_and_stream_stays_false(settings):
    """8192 以 max_tokens 参数生效；stream 恒为 False——分批不等于流式。"""
    requests = []
    _qwen_text(settings, requests).draft_objects(
        {"proposed_objects": [{"key": "blk_00000", "body": "（虚构演示）",
                               "access_labels": ["general"], "applicability": {},
                               "source": {"locator": {}}}], "sections": [], "images": []}, [])
    assert requests[0]["max_tokens"] == settings.qwen_max_output_tokens == 8192
    assert requests[0]["stream"] is False


def test_longtext_budget_derives_hard_limit_from_settings(settings):
    """长文预算的硬上限来自应用设置；不新增绕过 10 万字符限制的路径。"""
    budget = LongtextBudget.from_settings(settings)
    assert budget.hard_input_chars == settings.qwen_max_input_chars == 100000
    # 预算参数是实验调节项：默认起步批次目标 6千—1万字符（计划 §4.2），
    # 远小于组装硬上限；字符数不是精确 Token，仅作应用侧预算。
    assert 6000 <= budget.target_chars <= 10000


def test_planner_never_exceeds_hard_input_chars(settings):
    """对超过 10 万字符的长文：产多批，每批组装输入都不超应用硬上限。"""
    from tests.unit.delivery_samples import fictional_p2_longtext_sections

    sections = fictional_p2_longtext_sections(100_001)
    parsed = _payload_from_sections(sections)
    blocks = build_source_blocks(parsed)
    budget = LongtextBudget.from_settings(settings)
    manifest = plan_batches(blocks, task_id="task_a", document_id="doc_a",
                            strategy_version="p2-longtext-v1",
                            prompt_version="p2-prompt-v1",
                            model_identifier="qwen3.8-max-0902",
                            budget=budget, source_sha256="a" * 64)
    assert len(manifest["batches"]) > 1
    for batch in manifest["batches"]:
        assembled = assemble_batch_payload(batch, blocks, [])
        chars = len(json.dumps(assembled["content"], ensure_ascii=False))
        assert chars <= budget.hard_input_chars
        assert assembled["input_sha256"] == batch.input_sha256


# ---------------------------------------------------------------------------
# 测试夹具：与 docx_parser 载荷同构的最小构造器
# ---------------------------------------------------------------------------


def _payload_from_sections(sections):
    parsed_sections, proposed, images = [], [], []
    for i, sec in enumerate(sections, start=1):
        sid = f"sec_{i:03d}"
        heading_path = sec["heading_path"]
        parsed_sections.append({"id": sid, "heading": heading_path[-1],
                                "level": len(heading_path), "text": sec["text"],
                                "context": ""})
        proposed.append({
            "otype": "section", "key": f"C{i}", "title": heading_path[-1],
            "body": sec["text"], "image_refs": [], "applicability": {},
            "access_labels": ["general"],
            "source": {"locator": {"type": "docx_paragraph", "paragraph_index": i - 1,
                                   "heading_path": list(heading_path)},
                       "section_id": sid}})
    return {"sections": parsed_sections, "proposed_objects": proposed, "images": images}
