"""Schema diagnostics expose paths and expected types, never model values or arbitrary keys."""
import copy
import json

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenText, QwenVision
from brflow.errors import BrflowError
from test_qwen_adapter import _client, _parsed, _response
from test_web_api import web, _upload_manual, _create_and_poll  # noqa: F401


@pytest.mark.parametrize("change,expected", [
    ({"image_refs": None}, "objects[0].image_refs：应为数组"),
    ({"relations": [{"step_key": "S1", "position": 1, "conditions": "PRIVATE_CONTENT"}]},
     "objects[0].relations[0].conditions：应为字典"),
    ({"PRIVATE_FIELD_sk-fictional-secret": "PRIVATE_CONTENT"}, "未约定字段"),
    ({"otype": "PRIVATE_CONTENT"}, "objects[0].otype：取值不在允许范围"),
])
def test_text_schema_failure_identifies_path_without_exposing_response(settings, change, expected):
    draft = {"key": "S1", "otype": "step", "title": "PRIVATE_TITLE", "body": "PRIVATE_BODY",
             "source_keys": ["S1"], "image_refs": [], "relations": []}
    draft.update(copy.deepcopy(change))
    adapter = QwenText(_client(settings, lambda _: _response({"objects": [draft]})), settings)
    with pytest.raises(BrflowError) as caught:
        adapter.draft_objects(_parsed(), [])
    message = str(caught.value)
    assert expected in message
    assert "未生成模拟替代对象" in message
    assert "PRIVATE" not in message
    assert "sk-fictional-secret" not in message


def test_missing_required_field_is_named(settings):
    adapter = QwenText(_client(settings, lambda _: _response({"objects": [{
        "key": "S1", "otype": "step", "title": "虚构", "source_keys": ["S1"], "image_refs": []}]})), settings)
    with pytest.raises(BrflowError, match=r"objects\[0\].body：缺少必填字段"):
        adapter.draft_objects(_parsed(), [])


def test_schema_diagnostic_reaches_task_and_call_record_without_model_values(web, monkeypatch):
    client, store, settings, _ = web
    settings.model_mode = "qwen"
    settings.qwen_api_key = SecretStr("fictional-test-key")
    def handler(request):
        if isinstance(json.loads(request.content)["messages"][1]["content"], list):
            return _response({"description": "虚构图片", "ocr_text": None,
                              "uncertainties": [], "conflict_detected": False})
        return _response({"objects": [{"key": "S1", "otype": "step", "title": "PRIVATE_TITLE",
            "body": "PRIVATE_BODY", "source_keys": ["S1"], "image_refs": None}]})
    def adapters(_):
        return {"vision": QwenVision(QwenClient(settings, transport=httpx.MockTransport(handler)), settings),
                "text": QwenText(QwenClient(settings, transport=httpx.MockTransport(handler)), settings)}
    monkeypatch.setattr("brflow.pipeline.runner.configured_adapters", adapters)
    document = _upload_manual(client)
    info = _create_and_poll(client, document["doc_id"])
    assert info["status"] == "failed" and info["stage"] == "text"
    call = store.list_adapter_calls(info["task_id"])[-1]
    for message in (info["failure_reason"], call.error):
        assert "objects[0].image_refs：应为数组" in message
        assert "PRIVATE" not in message and "fictional-test-key" not in message
