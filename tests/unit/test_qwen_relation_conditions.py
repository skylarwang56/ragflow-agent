"""Qwen 流程条件格式：无内容的空数组兼容，有条件内容时不静默丢弃。"""
import copy
import json

import pytest

from brflow.adapters.qwen import QwenText
from brflow.errors import BrflowError
from test_qwen_adapter import _client, _parsed, _response


def _drafts(conditions):
    return {"objects": [
        {"key": "S1", "otype": "step", "title": "虚构步骤", "body": "核对虚构模板。",
         "source_keys": ["S1"], "image_refs": [], "relations": []},
        {"key": "P1", "otype": "process", "title": "虚构流程", "body": "虚构流程说明。",
         "source_keys": ["S1"], "image_refs": [],
         "relations": [{"step_key": "S1", "position": 1, "conditions": conditions}]},
    ]}


def test_empty_conditions_array_is_losslessly_normalized(settings):
    result = _drafts([])
    adapter = QwenText(_client(settings, lambda _: _response(result)), settings)
    drafts = adapter.draft_objects(_parsed(), [])
    assert drafts[1]["relations"][0]["conditions"] == {}
    assert result["objects"][1]["relations"][0]["conditions"] == []


def test_dictionary_conditions_preserve_all_content(settings):
    conditions = {"note": "仅限虚构示例条件", "nested": {"values": ["甲", "乙"]}}
    expected = copy.deepcopy(conditions)
    adapter = QwenText(_client(settings, lambda _: _response(_drafts(conditions))), settings)
    drafts = adapter.draft_objects(_parsed(), [])
    assert drafts[1]["relations"][0]["conditions"] == expected


@pytest.mark.parametrize("invalid", ["PRIVATE_CONDITION", ["PRIVATE_CONDITION"], None, 1, False])
def test_nonempty_or_ambiguous_condition_types_still_fail_without_echo(settings, invalid):
    adapter = QwenText(_client(settings, lambda _: _response(_drafts(invalid))), settings)
    with pytest.raises(BrflowError) as caught:
        adapter.draft_objects(_parsed(), [])
    assert "objects[1].relations[0].conditions" in str(caught.value)
    assert "PRIVATE_CONDITION" not in str(caught.value)


def test_text_prompt_declares_conditions_type_and_full_schema(settings):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return _response(_drafts({}))

    adapter = QwenText(_client(settings, handler), settings)
    adapter.draft_objects(_parsed(), [])
    system = sent[0]["messages"][0]["content"]
    assert "conditions 必须是 JSON 对象" in system
    schema = json.loads(system.split("输出 JSON Schema：", 1)[1])
    assert schema["$defs"]["_Relation"]["properties"]["conditions"]["type"] == "object"
    assert schema["$defs"]["_Relation"]["additionalProperties"] is False
    assert adapter.prompt_version != "qwen-grounded-v1"
