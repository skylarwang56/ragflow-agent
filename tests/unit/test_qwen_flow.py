"""Fictional Word -> mocked real client -> source-bound objects -> DOCX download."""
import json
import copy

import httpx
import pytest
from pydantic import SecretStr

from brflow.adapters.qwen import QwenClient, QwenText, QwenVision
from brflow.adapters.simulated.adapters import SimulatedParser, SimulatedPublisher
from brflow.errors import StateTransitionError
from brflow.pipeline.runner import task_execution_adapters
from test_web_api import web, _upload_manual, _create_and_poll  # noqa: F401


def test_qwen_http_pipeline_and_browser_result(web, monkeypatch):
    client, store, settings, _ = web
    settings.model_mode = "qwen"
    settings.qwen_api_key = SecretStr("fictional-test-key")
    sent = []
    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        content = body["messages"][1]["content"]
        if isinstance(content, list):
            result = {"description": "模型看到的虚构界面", "ocr_text": "虚构按钮",
                      "uncertainties": ["用途需人工核对"], "conflict_detected": False}
        else:
            evidence = json.loads(content)["source_evidence"]
            result = {"objects": [{"key": d["key"], "otype": d["otype"],
                "title": "模型整理：" + d["title"], "body": d["body"], "source_keys": [d["key"]],
                "image_refs": d.get("image_refs", []), "relations": d.get("relations", [])} for d in evidence]}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(result), "reasoning_content": "MUST NOT PERSIST"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}})
    def adapters(_):
        return {"parse": SimulatedParser(), "publisher": SimulatedPublisher(),
            "vision": QwenVision(QwenClient(settings, transport=httpx.MockTransport(handler)), settings),
            "text": QwenText(QwenClient(settings, transport=httpx.MockTransport(handler)), settings)}
    monkeypatch.setattr("brflow.pipeline.runner.configured_adapters", adapters)
    doc = _upload_manual(client)
    info = _create_and_poll(client, doc["doc_id"])
    assert info["status"] == "pending_review", info
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    assert result["objects"][0]["title"].startswith("模型整理：")
    assert result["documents"][0]["images"][0]["ocr_text"] == "虚构按钮"
    assert result["documents"][0]["images"][0]["uncertainties"]
    assert result["processing_snapshot"]["text"]["model"] == "qwen3.8-max-0902"
    calls = [c for c in store.list_adapter_calls(info["task_id"]) if c.model_identifier]
    assert len(calls) == 3
    assert all(c.usage["total_tokens"] == 11 for c in calls)
    assert "MUST NOT PERSIST" not in json.dumps(store.get_task(info["task_id"]).model_dump())
    exported = client.post(f"/api/tasks/{info['task_id']}/export-docx")
    assert exported.status_code == 200, exported.text
    downloaded = client.get(exported.json()["download_url"])
    assert downloaded.status_code == 200 and downloaded.content.startswith(b"PK")
    settings.qwen_text_model = "fictional-different-model"
    with pytest.raises(StateTransitionError, match="模型或配置"):
        task_execution_adapters(store, store.get_task(info["task_id"]))
    settings.qwen_text_model = "qwen3.8-max-0902"
    source = store.get_document(doc["doc_id"])
    for suffix, mode in (("local", "authorized_real_local"), ("legacy", None)):
        payload = copy.deepcopy(source.parse_payload)
        if mode:
            payload["provenance"]["data_mode"] = mode
        else:
            payload.pop("provenance", None)
        denied_doc = source.model_copy(update={"doc_id": "doc_" + suffix, "parse_payload": payload})
        store.insert_document(denied_doc)
        created = client.post("/api/tasks", json={"doc_ids": [denied_doc.doc_id]}).json()
        before = len(sent)
        rejected = client.post(f"/api/tasks/{created['task_id']}/run")
        assert rejected.status_code == 403, rejected.text
        assert len(sent) == before
    before = len(sent)
    assert client.post("/api/demo/task").status_code == 200
    assert len(sent) == before  # 内置演示不调用 Qwen


def test_provider_400_reports_actual_failed_stage_without_leaking_input(web, monkeypatch):
    client, _, settings, _ = web
    settings.model_mode = "qwen"
    settings.qwen_api_key = SecretStr("fictional-test-key")
    def handler(_):
        return httpx.Response(400, json={"error": {"code": "InvalidParameter",
            "message": "response_format unsupported PRIVATE_SOURCE fictional-test-key"},
            "request_id": "req-fictional-stage"})
    def adapters(_):
        return {"vision": QwenVision(QwenClient(settings, transport=httpx.MockTransport(handler)), settings),
                "text": QwenText(QwenClient(settings, transport=httpx.MockTransport(handler)), settings)}
    monkeypatch.setattr("brflow.pipeline.runner.configured_adapters", adapters)
    doc = _upload_manual(client)
    info = _create_and_poll(client, doc["doc_id"])
    assert info["status"] == "failed"
    assert info["stage"] == "vision"
    assert "InvalidParameter" in info["failure_reason"]
    assert "response_format" in info["failure_reason"]
    assert "PRIVATE_SOURCE" not in info["failure_reason"]
    assert "fictional-test-key" not in info["failure_reason"]
