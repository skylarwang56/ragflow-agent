"""P2-C：RagFlowClient 分页完整性（验收 P08：对账基于完整范围）。

边界：
- ``list_documents`` / ``list_chunks`` 按页取全，直到覆盖 total；
- 缺页/无进展/总数不符 → ``RagFlowTransportError``——不完整清单绝不作为
  "远端未写入"的判定依据（P1 语义保持，P08 固化）；
- 服务端谎报 total（每页返回相同内容）→ 有限页内发现总数不符/无进展，明确失败。
"""
from __future__ import annotations

import json

import httpx
import pytest

from brflow.adapters.ragflow import RagFlowClient, RagFlowTransportError

BASE = "https://ragflow.example.invalid"
DATASET = "demo-dataset-0000"
KEY = "fictional-key-xyz"


class StaticCredentials:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {KEY}"}


def make_client(handler) -> RagFlowClient:
    return RagFlowClient(BASE, StaticCredentials(), dataset_id=DATASET,
                         transport=httpx.MockTransport(handler))


def envelope(data) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "data": data})


def _paged_docs(total: int, page_size: int = 100):
    """构造按 page 参数真实分页的文档清单 handler。"""
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        assert int(request.url.params["page_size"]) == page_size
        docs = [{"id": f"doc_{i:04d}", "name": f"n{i:04d}"}
                for i in range((page - 1) * page_size, min(page * page_size, total))]
        return envelope({"docs": docs, "total": total})
    return handler


def test_list_documents_paginates_all_pages():
    seen_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_pages.append(int(request.url.params["page"]))
        return _paged_docs(250)(request)

    client = make_client(handler)
    docs, total = client.list_documents()
    assert total == 250
    assert len(docs) == 250
    assert seen_pages == [1, 2, 3]


def test_list_documents_custom_page_size():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.query.decode())
        return _paged_docs(25, page_size=10)(request)

    client = make_client(handler)
    docs, total = client.list_documents(page_size=10)
    assert total == 25 and len(docs) == 25
    assert len(seen) == 3


def test_list_chunks_paginates_all_pages():
    def handler(request: httpx.Request) -> httpx.Response:
        total = 150
        page = int(request.url.params["page"])
        page_size = int(request.url.params["page_size"])
        chunks = [{"id": f"chk_{i:04d}", "content": f"c{i:04d}", "available": True}
                  for i in range((page - 1) * page_size, min(page * page_size, total))]
        return envelope({"chunks": chunks, "total": total})

    client = make_client(handler)
    chunks = client.list_chunks("docA")
    assert len(chunks) == 150


def test_stale_total_never_establishes_absence():
    """服务端每页返回同一页（total 恒 250 不减）→ 有限页内判总数不符，拒绝。"""
    docs_page = [{"id": f"doc_{i:04d}", "name": f"n{i:04d}"} for i in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        return envelope({"docs": list(docs_page), "total": 250})

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_documents()


def test_missing_total_falls_back_to_returned_page():
    """无 total 字段：按返回页即全集处理（P1 语义），不发明总数。"""
    docs = [{"id": "one"}]

    def handler(request: httpx.Request) -> httpx.Response:
        return envelope({"docs": docs})

    client = make_client(handler)
    got, total = client.list_documents()
    assert [d["id"] for d in got] == ["one"]
    assert total == 1


# ---------------------------------------------------------------------------
# OBS-C-001：重复页/总数漂移不得被误认成完整清单（对账范围必须可证明完整）
# ---------------------------------------------------------------------------


def test_duplicate_pages_never_establish_completeness():
    """total=200 但每页都返回相同前 100 条：凑满总数也不得当完整清单（拒绝）。"""
    docs_page = [{"id": f"doc_{i:04d}", "name": f"n{i:04d}"} for i in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        return envelope({"docs": list(docs_page), "total": 200})

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_documents()


def test_duplicate_chunk_pages_never_establish_completeness():
    """chunk 清单同样拒绝重复页：不完整清单绝不作为"未产出 image_id"判定依据。"""
    chunks_page = [{"id": f"chk_{i:04d}", "content": f"c{i:04d}"} for i in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        return envelope({"chunks": list(chunks_page), "total": 200})

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_chunks("docA")


def test_total_shrink_drift_is_refused():
    """total 收缩到恰等于已累计数（250→200）也不得静默"完整"；总数漂移即拒绝。"""
    page1 = [{"id": f"doc_{i:04d}", "name": f"n{i:04d}"} for i in range(100)]
    page2 = [{"id": f"doc_{i:04d}", "name": f"n{i:04d}"} for i in range(100, 200)]

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 1:
            return envelope({"docs": page1, "total": 250})
        return envelope({"docs": page2, "total": 200})

    client = make_client(handler)
    with pytest.raises(RagFlowTransportError):
        client.list_documents()
