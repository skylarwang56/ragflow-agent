"""RAGFlow v0.24 兼容 HTTP 客户端（产品实现，会话C所有）。

接口结构依据 .review-work/irton-ragflow-validation-20261029 的实测回执
（信封 ``{"code":0,"data":...}``、multipart 上传、``/v1/document/image/{id}``
原图端点、``/api/v1/retrieval``），不复刻一次性脚本的凭据处理（执行单 §9）。

安全边界：
- 凭据只经 ``CredentialsProvider.auth_headers()`` 注入，本模块不读环境/文件；
- ``follow_redirects=False``：3xx 一律拒绝，禁止跨域重定向带凭据（AGENTS.md §6）；
- 写操作仅限 dataset 作用域路由（方法内部拼路径，不收任意路径）；
- 错误消息统一脱敏，日志/异常不携带凭据。
"""
from __future__ import annotations

import json
import re
from typing import Protocol

import httpx

from .errors import RagFlowApiError, RagFlowProtocolError, RagFlowTransportError

_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# 分页守卫：期望页数之外再给的宽限页数（服务端抖动/并发增删的余量）
_PAGINATION_GRACE_PAGES = 2


class _Credentials(Protocol):
    def auth_headers(self) -> dict[str, str]: ...


class RagFlowClient:
    """最小 RAGFlow HTTP 适配：仅实现发布主路径所需端点。"""

    def __init__(
        self,
        base_url: str,
        credentials: _Credentials,
        *,
        dataset_id: str,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._credentials = credentials
        self._dataset_id = dataset_id
        self._timeout = timeout
        self._transport = transport
        raw_values = [v for v in credentials.auth_headers().values() if v]
        secrets: set[str] = set(raw_values)
        for value in raw_values:  # Bearer <token> 形式：裸 token 也要脱敏
            if value.lower().startswith("bearer "):
                secrets.add(value[7:].strip())
        self._secrets = [s for s in secrets if s]

    # ------------------------------------------------------------------ 基础
    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text

    def _headers(self) -> dict[str, str]:
        return dict(self._credentials.auth_headers())

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        files: tuple[str, bytes, str] | None = None,
        raw: bool = False,
    ) -> dict | bytes:
        headers = self._headers()
        headers["Accept"] = "application/json"
        content: bytes | None = None
        if files is not None:
            filename, blob, mime = files
            files_kw = {"file": (filename, blob, mime)}  # Content-Type 由 httpx 生成边界
        else:
            files_kw = None
            if json_body is not None:
                content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        try:
            with httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                follow_redirects=False,
                transport=self._transport,
                auth=None,
            ) as client:
                response = client.request(
                    method, path, headers=headers, content=content, files=files_kw
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise RagFlowTransportError(self._redact(f"RAGFlow 网络传输失败：{exc}")) from exc
        if 300 <= response.status_code < 400:
            raise RagFlowProtocolError(
                self._redact(f"RAGFlow 返回重定向 {response.status_code}，已拒绝跟随（防凭据外带）"))
        if response.status_code >= 500:
            raise RagFlowTransportError(
                self._redact(f"RAGFlow 服务端错误 HTTP {response.status_code}（远端状态未知，写后须对账）"))
        if response.status_code >= 400:
            message = self._safe_message(response)
            raise RagFlowApiError(
                self._redact(f"RAGFlow 拒绝请求 HTTP {response.status_code}：{message}"),
                status_code=response.status_code)
        if raw:
            return response.content
        try:
            envelope = response.json()
        except ValueError as exc:
            raise RagFlowProtocolError("RAGFlow 响应不是 JSON 信封") from exc
        code = envelope.get("code")
        if code not in (0, "0", None):
            raise RagFlowApiError(
                self._redact(f"RAGFlow 业务错误 {code}：{envelope.get('message', 'unknown')}"),
                status_code=response.status_code, api_code=code)
        return envelope.get("data")

    def _safe_message(self, response: httpx.Response) -> str:
        try:
            body = response.json()
            return str(body.get("message", ""))[:300]
        except ValueError:
            return response.text[:200]

    # ------------------------------------------------------------------ 只读
    def get_dataset(self) -> dict:
        data = self._request("GET", f"/api/v1/datasets?id={self._dataset_id}")
        if isinstance(data, list):
            for entry in data:
                if entry.get("id") == self._dataset_id:
                    return entry
            raise RagFlowApiError("目标 dataset 未返回（拒绝在未核实目标上操作）",
                                  status_code=200, api_code="dataset_missing")
        if isinstance(data, dict):
            return data
        raise RagFlowProtocolError("dataset 查询响应形状不符合预期")

    def list_documents(self, page_size: int = 100) -> tuple[list[dict], int]:
        """按页取全的文档清单（P08：对账基于完整范围，缺页不得当"未写入"）。

        返回 (全部文档, total)。total 与实收数不符、或有限页内无进展 →
        ``RagFlowTransportError``——不完整清单绝不作为判定依据（P1 语义保持）。
        """
        def path(page: int, size: int) -> str:
            return (f"/api/v1/datasets/{self._dataset_id}/documents"
                    f"?page={page}&page_size={size}")

        def extract(data) -> tuple[list[dict], int]:
            if isinstance(data, list):
                return data, len(data)
            body = data if isinstance(data, dict) else {}
            docs = body.get("docs", body.get("documents", [])) or []
            return docs, int(body.get("total", len(docs)))

        return self._paginate(path, extract, page_size=page_size)

    def list_chunks(self, document_id: str) -> list[dict]:
        """按页取全的 chunk 清单（P08）；原生解析碎片可能超过单页，禁止截断对账。"""
        def path(page: int, size: int) -> str:
            return (f"/api/v1/datasets/{self._dataset_id}/documents/{document_id}"
                    f"/chunks?page={page}&page_size={size}")

        def extract(data) -> tuple[list[dict], int]:
            if isinstance(data, dict):
                chunks = data.get("chunks", []) or []
                return chunks, int(data.get("total", len(chunks)))
            chunks = data or []
            return chunks, len(chunks)

        chunks, _total = self._paginate(path, extract, page_size=100)
        return chunks

    def _paginate(self, path_builder, extract, *, page_size: int) -> tuple[list[dict], int]:
        """有限页循环取全：覆盖 total 为止；无进展/重复页/总数漂移/页数超限即拒绝。

        对账范围必须可证明完整（P08/OBS-C-001）：条目按唯一键去重计数，
        重复页（零新增）、跨页 total 漂移、去重后计数与 total 不符一律
        ``RagFlowTransportError``——不完整清单绝不作为"未写入/已写入"判定依据。
        """
        items: list[dict] = []
        seen: set[str] = set()
        page = 1
        total: int | None = None
        while True:
            data = self._request("GET", path_builder(page, page_size))
            page_items, page_total = extract(data)
            if total is not None and page_total != total:
                raise RagFlowTransportError(
                    f"清单分页 total 漂移（第 1 页 {total} → 第 {page} 页 {page_total}）："
                    "服务端清单不稳定；对账范围不可证明完整，"
                    "禁止据此判定未写入或已写入")
            total = page_total
            new_count = 0
            for item in page_items:
                key = self._item_key(item)
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
                new_count += 1
            if page > 1 and new_count == 0:
                raise RagFlowTransportError(
                    f"清单分页第 {page} 页无新增条目（重复页，累计唯一 {len(items)} 条）："
                    "服务端分页异常；对账范围不完整，禁止据此判定未写入")
            if total is None or len(items) >= total:
                break
            # 期望页数：ceil(total/page_size)；超过仍不足 → 服务端缺页/无进展
            expected_pages = -(-total // max(page_size, 1))
            if page >= max(expected_pages, 1) + _PAGINATION_GRACE_PAGES:
                raise RagFlowTransportError(
                    f"清单分页在 {page} 页后仍未覆盖 total={total}（实收 {len(items)}）："
                    "缺页或服务端无进展；对账范围不完整，禁止据此判定未写入")
            page += 1
        if total is not None and len(items) != total:
            raise RagFlowTransportError(
                f"清单分页总数不符（total={total}，实收唯一 {len(items)} 条）："
                "服务端返回异常；对账范围不完整，禁止据此判定未写入或已写入")
        return items, total

    @staticmethod
    def _item_key(item) -> str:
        """分页去重键：优先远端 id；无 id 的条目退化为规范化 JSON 指纹。"""
        if isinstance(item, dict) and item.get("id") is not None:
            return f"id:{item['id']}"
        return "blob:" + json.dumps(item, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False, default=str)

    def download_document(self, document_id: str) -> bytes:
        """取回载体文档原始字节（重复上传判定用；实测端点返回文件内容）。"""
        return self._request(
            "GET", f"/api/v1/datasets/{self._dataset_id}/documents/{document_id}", raw=True)  # type: ignore[return-value]

    def read_image(self, image_id: str) -> tuple[bytes, str]:
        """读原生图片端点：返回 (字节, Content-Type)。核验 URL 可读性的依据。"""
        if not _IMAGE_ID_RE.fullmatch(image_id or ""):
            raise RagFlowProtocolError("非法 image_id，拒绝请求")
        headers = self._headers()
        try:
            with httpx.Client(
                base_url=self._base_url,
                timeout=self._timeout,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                response = client.get(f"/v1/document/image/{image_id}", headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise RagFlowTransportError(self._redact(f"图片端点网络失败：{exc}")) from exc
        if 300 <= response.status_code < 400:
            raise RagFlowProtocolError("图片端点返回重定向，已拒绝跟随")
        if response.status_code >= 500:
            raise RagFlowTransportError(f"图片端点服务端错误 HTTP {response.status_code}")
        if response.status_code >= 400:
            raise RagFlowApiError(
                f"图片端点不可读 HTTP {response.status_code}", status_code=response.status_code)
        return response.content, response.headers.get("Content-Type", "")

    def retrieve(
        self,
        question: str,
        *,
        document_ids: list[str] | None = None,
        similarity_threshold: float = 0.0,
        top_k: int = 1024,
        page_size: int = 5,
    ) -> list[dict]:
        payload = {
            "question": question,
            "dataset_ids": [self._dataset_id],
            "page": 1,
            "page_size": page_size,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": 0.3,
            "top_k": top_k,
            "highlight": False,
        }
        if document_ids:
            payload["document_ids"] = document_ids
        data = self._request("POST", "/api/v1/retrieval", json_body=payload)
        chunks = data.get("chunks", []) if isinstance(data, dict) else (data or [])
        return chunks or []

    # ------------------------------------------------------------------ 写入
    def upload_document(self, filename: str, blob: bytes, mime: str) -> dict:
        data = self._request(
            "POST",
            f"/api/v1/datasets/{self._dataset_id}/documents",
            files=(filename, blob, mime),
        )
        if isinstance(data, list):
            return data[0]
        if isinstance(data, dict):
            return data
        raise RagFlowProtocolError("上传响应缺少文档信息")

    def update_document(self, document_id: str, payload: dict) -> dict:
        data = self._request(
            "PUT", f"/api/v1/datasets/{self._dataset_id}/documents/{document_id}", json_body=payload)
        return data if isinstance(data, dict) else {}

    def trigger_parse(self, document_ids: list[str]) -> None:
        self._request(
            "POST", f"/api/v1/datasets/{self._dataset_id}/chunks",
            json_body={"document_ids": list(document_ids)})

    def add_chunk(self, document_id: str, content: str,
                  important_keywords: list[str] | None = None) -> dict:
        """公共文本 chunk 新增路径（探针项①：未经在线实测，apply 前须由 M 核验）。"""
        body: dict = {"content": content}
        if important_keywords:
            body["important_keywords"] = important_keywords
        data = self._request(
            "POST",
            f"/api/v1/datasets/{self._dataset_id}/documents/{document_id}/chunks",
            json_body=body,
        )
        if isinstance(data, dict) and "chunk" in data:
            return data["chunk"]
        if isinstance(data, dict):
            return data
        raise RagFlowProtocolError("add_chunk 响应形状不符合预期")

    def update_chunk(self, document_id: str, chunk_id: str, payload: dict) -> dict:
        data = self._request(
            "PUT",
            f"/api/v1/datasets/{self._dataset_id}/documents/{document_id}/chunks/{chunk_id}",
            json_body=payload,
        )
        return data if isinstance(data, dict) else {}
