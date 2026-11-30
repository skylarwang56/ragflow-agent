"""Live endpoint diagnostics using only fixed synthetic text and generated PNG bytes."""
import base64
import json
import struct
import zlib
from pathlib import Path

import httpx
from ..adapters.qwen import QwenClient, QwenHTTPError, credential_checks
from ..errors import BrflowError


def _synthetic_png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00\x00\xff" * 512) * 512))
        + chunk(b"IEND", b""))


def probe(settings, *, output: Path | None = None, transport=None):
    configured = settings.model_copy(update={"qwen_max_retries": 0})
    image = "data:image/png;base64," + base64.b64encode(_synthetic_png()).decode("ascii")
    cases = [
        ("text_plain", settings.qwen_text_model, "Return JSON {\"ok\":true}.", False),
        ("text_json", settings.qwen_text_model, "Return JSON {\"ok\":true}.", True),
        ("vision_json", settings.qwen_vision_model, [
            {"type": "text", "text": "Synthetic image only. Return JSON with dominant_color."},
            {"type": "image_url", "image_url": {"url": image}}], True),
    ]
    result = {"input": "fixed_synthetic_text_and_generated_blue_png",
              "complete": False, "cases": []}
    credential = settings.qwen_api_key.get_secret_value() if settings.qwen_api_key else ""
    result["credential_checks"] = credential_checks(credential)
    def save():
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    save()
    try:
        client = QwenClient(configured, transport=transport)
    except BrflowError as exc:
        result.update(complete=True, ok=False, configuration_error=str(exc))
        save()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    result["endpoint"] = client.base_url
    # Diagnose the account/model with standard parameters only, independently of app JSON/vision settings.
    print(f"Probe text_minimal: {settings.qwen_text_model}", flush=True)
    minimal = {"case": "text_minimal", "model": settings.qwen_text_model}
    try:
        with httpx.Client(timeout=configured.qwen_timeout_seconds, follow_redirects=False,
                          transport=transport, trust_env=False) as raw:
            response = raw.post(client.base_url + "/chat/completions",
                headers={"Authorization": "Bearer " + credential.strip()}, json={
                    "model": settings.qwen_text_model,
                    "messages": [{"role": "system", "content": "Synthetic connectivity test."},
                                 {"role": "user", "content": "Reply OK."}], "max_tokens": 32})
            if response.status_code != 200:
                raise QwenHTTPError(response, credential.strip())
            minimal.update(ok=True, http_status=200, note="HTTP accepted; content quality not assessed")
    except QwenHTTPError as exc:
        minimal.update(ok=False, http_status=exc.status_code, provider_code=exc.provider_code,
            provider_message=exc.provider_message, request_id=exc.request_id,
            response_metadata=exc.response_metadata)
    except httpx.RequestError as exc:
        minimal.update(ok=False, error_type=type(exc).__name__)
    result["cases"].append(minimal)
    save()
    for name, model, content, json_mode in cases:
        print(f"Probe {name}: {model}", flush=True)
        item = {"case": name, "model": model}
        try:
            client.complete("Only return a JSON object. This is a synthetic connectivity test.",
                            content, model, json_mode=json_mode)
            item.update(ok=True, usage=client.usage)
        except QwenHTTPError as exc:
            # Only this probe prints the provider message: the request contains no user files.
            item.update(ok=False, http_status=exc.status_code, provider_code=exc.provider_code,
                        parameter=exc.parameter, provider_message=exc.provider_message,
                        request_id=exc.request_id, response_metadata=exc.response_metadata)
        except BrflowError as exc:
            item.update(ok=False, error=str(exc))
        result["cases"].append(item)
        save()
    result["ok"] = all(item["ok"] for item in result["cases"])
    result["complete"] = True
    save()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1
