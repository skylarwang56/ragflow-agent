"""C：RagFlowClient（httpx 适配）协议测试 — 全部 MockTransport，无真实网络。

契约依据：.review-work/irton-ragflow-validation-20261029 实测回执的接口结构
（信封 {"code":0,"data":...}、multipart 上传、/v1/document/image/{id} 原图端点、
retrieval 请求体），不照搬一次性脚本与凭据处理（执行单 §9/§14.6）。
"""
from __future__ import annotations

import json

import httpx
import pytest

from brflow.adapters.ragflow import (
    RagFlowApiError,
    RagFlowClient,
    RagFlowProtocolError,
    RagFlowTransportError,
)

BASE = "https://ragflow.example.invalid"
DATASET = "demo-dataset-0000"
KEY = "fictional-key-xyz"


class StaticCredentials:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {KEY}"}


def make_client(handler, **kwargs) -> RagFlowClient:
    transport = httpx.MockTransport(handler)
    return RagFlowClient(BASE, StaticCredentials(), dataset_id=DATASET, transport=transport, **kwargs)


def envelope_ok(data) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "data": data})


def test_envelope_code_nonzero_raises_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 102, "message": "You don't own the dataset " + DATASET})

    client = make_client(handler)
    with pytest.raises(RagFlowApiError) as ei:
        client.list_documents()
    assert "102" in str(ei.value)


def test_auth_headers_attached_and_no_key_in_errors():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"code": 5, "message": "boom " + KEY})

    client = make_client(handler)
    with pytest.raises(RagFlowApiError) as ei:
        client.list_documents()
    assert seen["auth"] == f"Bearer {KEY}"
    assert KEY not in str(ei.value)  # 错误信息脱敏


def test_http_5xx_is_transport_class_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_documents()


def test_redirect_is_refused_not_followed():
    """AGENTS §6/执行单 §9：HTTP 客户端禁止跨域重定向带凭据。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("hosts", []).append(request.url.host)
        if request.url.path.startswith("/api/v1/datasets"):
            return httpx.Response(302, headers={"Location": "https://evil.example.invalid/steal"})
        return httpx.Response(200, json={"code": 0, "data": {}})

    client = make_client(handler)
    with pytest.raises(RagFlowProtocolError):
        client.list_documents()
    assert seen["hosts"] == ["ragflow.example.invalid"]  # 未跟随，凭据未外带


def test_list_documents_parses_docs_and_total():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/v1/datasets/{DATASET}/documents"
        assert request.url.params["page"] == "1"
        return envelope_ok({"docs": [{"id": "doc1", "name": "a.png"}], "total": 1})

    docs, total = make_client(handler).list_documents()
    assert total == 1 and docs[0]["id"] == "doc1"


@pytest.mark.parametrize("resource", ["documents", "chunks"])
def test_truncated_lists_never_establish_remote_absence(resource):
    def handler(request):
        key = "docs" if resource == "documents" else "chunks"
        return envelope_ok({key: [{"id": "one"}], "total": 101})

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_documents() if resource == "documents" else client.list_chunks("doc1")


def test_upload_document_multipart_shape():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/api/v1/datasets/{DATASET}/documents"
        assert "multipart/form-data" in request.headers["Content-Type"]
        body = request.content.decode("utf-8", errors="replace")
        assert 'filename="BRFLOW_ASSET_image_01_abcdef123456.png"' in body
        return envelope_ok([{"id": "doc9", "name": "BRFLOW_ASSET_image_01_abcdef123456.png"}])

    doc = make_client(handler).upload_document(
        "BRFLOW_ASSET_image_01_abcdef123456.png", b"pngbytes", "image/png"
    )
    assert doc["id"] == "doc9"


def test_add_chunk_posts_to_document_chunks():
    """探针项①：公共文本 chunk 新增路径（POST .../documents/{id}/chunks）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/api/v1/datasets/{DATASET}/documents/docC/chunks"
        payload = json.loads(request.content)
        assert payload["content"].startswith("完整主题")
        return envelope_ok({"chunk": {"id": "chk1", "content": payload["content"]}})

    chunk = make_client(handler).add_chunk("docC", "完整主题正文", important_keywords=["k1"])
    assert chunk["id"] == "chk1"


def test_update_chunk_put_and_read_image_raw():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.method == "PUT":
            assert request.url.path == f"/api/v1/datasets/{DATASET}/documents/docH/chunks/chkH"
            assert json.loads(request.content)["available"] is False
            return envelope_ok({})
        if request.url.path == "/v1/document/image/img_x":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfakepng", headers={"Content-Type": "image/png"})
        raise AssertionError(request.url.path)

    client = make_client(handler)
    client.update_chunk("docH", "chkH", {"available": False})
    blob, ctype = client.read_image("img_x")
    assert blob.startswith(b"\x89PNG") and ctype == "image/png"
    assert calls[-1] == "/v1/document/image/img_x"


def test_trigger_parse_only_via_dataset_chunks_route():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/api/v1/datasets/{DATASET}/chunks"
        assert json.loads(request.content) == {"document_ids": ["docP"]}
        return envelope_ok({})

    make_client(handler).trigger_parse(["docP"])


def test_timeout_raises_transport_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    client = make_client(handler, timeout=0.01)
    with pytest.raises(RagFlowTransportError):
        client.list_documents()


def test_retrieve_payload_contract():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/retrieval"
        payload = json.loads(request.content)
        assert payload["dataset_ids"] == [DATASET]
        assert payload["document_ids"] == ["docA"]
        assert "question" in payload
        return envelope_ok({"chunks": [{"id": "c1"}]})

    chunks = make_client(handler).retrieve("怎么账号申请", document_ids=["docA"])
    assert chunks[0]["id"] == "c1"


def test_get_dataset_read_only():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/v1/datasets"
        assert request.url.params["id"] == DATASET
        return envelope_ok([{"id": DATASET, "parser_config": {"chunk_token_num": 512}}])

    ds = make_client(handler).get_dataset()
    assert ds["parser_config"]["chunk_token_num"] == 512
