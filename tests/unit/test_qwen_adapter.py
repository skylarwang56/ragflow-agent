"""No live endpoint or business data: validate the real HTTP client with MockTransport."""
import json
from pydantic import SecretStr

import httpx
import pytest

from brflow.adapters.qwen import QwenClient, QwenText, QwenVision, configured_adapters
from brflow.config import Settings
from brflow.errors import BrflowError
from brflow.hashing import sha256_hex
from brflow.models.assets import Asset
from brflow.models.enums import AssetOrigin


def _client(settings, handler):
    settings.qwen_api_key = SecretStr("fictional-key-for-tests")
    return QwenClient(settings, transport=httpx.MockTransport(handler), sleep=lambda _: None)


def _response(payload, usage=None, finish="stop"):
    return httpx.Response(200, json={"choices": [{"finish_reason": finish,
        "message": {"content": json.dumps(payload), "reasoning_content": "DO NOT STORE"}}],
        **({"usage": usage} if usage is not None else {})})


def test_client_uses_exact_model_and_resets_usage(settings):
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return _response({"ok": True}, {"prompt_tokens": 3, "completion_tokens": 2}) if len(requests) == 1 else _response({"ok": True})
    client = _client(settings, handler)
    assert client.complete("JSON", "fictional", settings.qwen_text_model) == {"ok": True}
    assert client.usage["prompt_tokens"] == 3
    client.complete("JSON", "fictional", settings.qwen_text_model)
    assert client.usage == {"status": "unknown"}
    assert requests[0]["model"] == "qwen3.8-max-0902"
    assert requests[0]["enable_thinking"] is False
    assert requests[0]["response_format"] == {"type": "json_object"}


def test_transient_retry_and_sanitized_auth_error(settings):
    attempts = []
    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429, text="fictional-key-for-tests raw input")
        return _response({"ok": True})
    client = _client(settings, handler)
    assert client.complete("JSON", "fictional", settings.qwen_text_model)["ok"]
    assert client.attempts == 2
    client = _client(settings, lambda _: httpx.Response(401, text="fictional-key-for-tests"))
    with pytest.raises(BrflowError, match="401") as error:
        client.complete("JSON", "fictional", settings.qwen_text_model)
    assert "fictional-key" not in str(error.value)
    assert client.attempts == 1


def test_truncated_output_fails_instead_of_falling_back(settings):
    client = _client(settings, lambda _: _response({"objects": []}, finish="length"))
    with pytest.raises(BrflowError, match="截断"):
        client.complete("JSON", "fictional", settings.qwen_text_model)


def test_vision_sends_image_bytes_and_retains_uncertainty(settings):
    data = b"\x89PNG\r\n\x1a\nfictional"
    path = settings.assets_dir / "fictional.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    asset = Asset(asset_id="ast_test", rel_path=str(path), sha256=sha256_hex(data),
                  byte_size=len(data), origin=AssetOrigin.REAL, access_labels=["general"])
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return _response({"description": "虚构界面", "ocr_text": "", "uncertainties": ["按钮文字不清"], "conflict_detected": False})
    vision = QwenVision(_client(settings, handler), settings)
    result = vision.understand(asset, {"task_id": "task_test", "document_id": "doc_test", "section_context": "虚构流程"},
                               {"asset_ref": "img_01.png", "section_id": "sec1", "source_locator": {}})
    assert requests[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert result.context_ref["document_id"] == "doc_test"
    assert result.context_ref["uncertainties"] == ["按钮文字不清"]
    assert "不确定" in result.description


def _parsed():
    return {"sections": [{"id": "sec1", "text": "虚构来源"}], "images": [], "asset_bindings": {},
        "proposed_objects": [{"key": "S1", "otype": "step", "title": "原标题", "body": "虚构内容",
          "source": {"section_id": "sec1", "locator": {"paragraph_index": 1}},
          "access_labels": ["general"], "applicability": {}, "image_refs": []}]}


def test_text_real_output_is_source_bound_and_unknown_source_refused(settings):
    output = {"objects": [{"key": "A", "otype": "step", "title": "模型整理标题", "body": "模型整理的虚构说明",
                           "source_keys": ["S1"], "image_refs": [], "relations": []}]}
    text = QwenText(_client(settings, lambda _: _response(output)), settings)
    drafts = text.draft_objects(_parsed(), [])
    assert drafts[0]["title"] == "模型整理标题"
    assert drafts[0]["access_labels"] == ["general"]
    assert drafts[0]["source"]["locator"]["evidence_keys"] == ["S1"]
    output["objects"][0]["source_keys"] = ["invented"]
    with pytest.raises(BrflowError, match="来源"):
        text.draft_objects(_parsed(), [])


def test_qwen_mode_requires_key_and_default_stays_rules(settings):
    assert configured_adapters(settings) is None
    settings.model_mode = "qwen"
    with pytest.raises(BrflowError, match="API Key"):
        configured_adapters(settings)


def test_http_400_reports_parameter_and_safe_provider_code(settings):
    client = _client(settings, lambda _: httpx.Response(400, json={"error": {
        "code": "InvalidParameter", "message": "response_format json_object is not supported for image input; fictional-key-for-tests"},
        "request_id": "fictional-request-01"}))
    with pytest.raises(BrflowError) as error:
        client.complete("JSON", "fictional", settings.qwen_text_model)
    message = str(error.value)
    assert "InvalidParameter" in message
    assert "response_format" in message
    assert "fictional-request-01" in message
    assert "fictional-key-for-tests" not in message
    assert "权限、地域、额度和配置" not in message


def test_http_400_does_not_echo_input_or_key_into_task_error(settings):
    client = _client(settings, lambda _: httpx.Response(400, json={"error": {
        "code": "InvalidParameter", "message": "unknown input PRIVATE_DOCUMENT_TEXT fictional-key-for-tests"}}))
    with pytest.raises(BrflowError) as error:
        client.complete("JSON", "fictional", settings.qwen_text_model)
    assert "PRIVATE_DOCUMENT_TEXT" not in str(error.value)
    assert "fictional-key-for-tests" not in str(error.value)


def test_synthetic_probe_isolates_vision_json_failure_and_redacts_key(settings, tmp_path, capsys):
    from brflow.diagnostics.qwen_probe import probe

    settings.qwen_api_key = SecretStr("fictional-key-for-tests")
    sent = []
    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if isinstance(body["messages"][1]["content"], list):
            return httpx.Response(400, json={"error": {"code": "InvalidParameter",
                "message": "response_format unsupported fictional-key-for-tests"}})
        return _response({"ok": True})
    output = tmp_path / "probe.json"
    assert probe(settings, output=output, transport=httpx.MockTransport(handler)) == 1
    result = json.loads(output.read_text(encoding="utf-8"))
    assert [case["ok"] for case in result["cases"]] == [True, True, True, False]
    assert "response_format" not in sent[0]
    assert "enable_thinking" not in sent[0]
    assert sent[2]["response_format"] == {"type": "json_object"}
    assert "provider_message" in result["cases"][3]
    assert "fictional-key-for-tests" not in output.read_text(encoding="utf-8")
    assert "fictional-key-for-tests" not in capsys.readouterr().out
    assert settings.qwen_max_retries == 2


@pytest.mark.parametrize("headers,body,expected", [
    ({"content-type": "text/html", "server": "synthetic-gateway"}, "<html>synthetic proxy failure fictional-key-for-tests</html>", "synthetic proxy failure"),
    ({"content-type": "application/json"}, '{"detail":"max_tokens unsupported fictional-key-for-tests"}', "max_tokens unsupported"),
    ({"content-type": "application/json"}, '{"error":"model is not available fictional-key-for-tests"}', "model is not available"),
])
def test_nonstandard_error_is_visible_to_synthetic_probe_but_not_task_log(settings, headers, body, expected):
    client = _client(settings, lambda _: httpx.Response(400, headers=headers, text=body))
    with pytest.raises(BrflowError) as caught:
        client.complete("JSON", "fictional", settings.qwen_text_model)
    error = caught.value
    assert expected in error.provider_message
    assert error.response_metadata["body_bytes"] > 0
    assert "fictional-key-for-tests" not in error.provider_message
    assert "fictional-key-for-tests" not in str(error)
    assert "synthetic proxy failure" not in str(error)


def test_key_outer_whitespace_is_normalized_without_echo(settings):
    settings.qwen_api_key = SecretStr("  fictional-key-for-tests\r\n")
    def handler(request):
        assert request.headers["authorization"] == "Bearer fictional-key-for-tests"
        return _response({"ok": True})
    client = QwenClient(settings, transport=httpx.MockTransport(handler))
    assert client.complete("JSON", "fictional", settings.qwen_text_model)["ok"]


def test_bad_credential_shape_produces_fresh_probe_report_without_network(settings, tmp_path, capsys):
    from brflow.diagnostics.qwen_probe import probe

    settings.qwen_api_key = SecretStr("Bearer fictional-key-for-tests")
    def handler(_):
        pytest.fail("Malformed credential must be rejected before any network call")
    output = tmp_path / "probe.json"
    assert probe(settings, output=output, transport=httpx.MockTransport(handler)) == 1
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["complete"] is True and result["ok"] is False
    assert result["credential_checks"]["bearer_prefix_entered"] is True
    assert "configuration_error" in result
    assert "fictional-key-for-tests" not in capsys.readouterr().out


@pytest.mark.parametrize("credential,category", [
    ("fictional\u200b-key", "non_ascii"),
    ("fictional\tkey", "control_character"),
    ("fictional key", "internal_whitespace"),
    ('"fictional-key"', "wrapped_in_quotes"),
])
def test_probe_identifies_bad_key_category_without_network_or_echo(settings, tmp_path, capsys, credential, category):
    from brflow.diagnostics.qwen_probe import probe

    settings.qwen_api_key = SecretStr(credential)
    def handler(_):
        pytest.fail("Invalid key format must not reach the network")
    output = tmp_path / "probe.json"
    assert probe(settings, output=output, transport=httpx.MockTransport(handler)) == 1
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["credential_checks"][category] is True
    assert result["cases"] == []
    assert "fictional" not in output.read_text(encoding="utf-8")
    assert "fictional" not in capsys.readouterr().out
