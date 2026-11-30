"""C 测试夹具：内存态虚构 RAGFlow（httpx.MockTransport 驱动）。

仅实现 brflow.adapters.ragflow.RagFlowClient 用到的端点语义，全部虚构数据，
用于发布服务的协议与故障路径测试（执行单 §9/§14.6）。不是产品代码。
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import PurePosixPath

import httpx


def _envelope(data) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "data": data})


def _parse_multipart(body: bytes) -> tuple[str, bytes]:
    """宽容解析单文件 multipart：返回 (filename, bytes)。"""
    m = re.search(rb'filename="([^"]+)"', body)
    if not m:
        raise AssertionError("multipart 缺少 filename")
    filename = m.group(1).decode()
    start = body.find(b"\r\n\r\n", m.end()) + 4
    end = body.rfind(b"\r\n--")
    return filename, body[start:end]


class FakeRagFlow:
    """内存态虚构服务端。dataset 级隔离；记录全部请求供断言。"""

    def __init__(self, dataset_id: str = "demo-dataset-0000", base: str = "https://ragflow.example.invalid"):
        self.dataset_id = dataset_id
        self.base = base
        self.documents: dict[str, dict] = {}
        self.chunks: dict[str, list[dict]] = {}
        self.blobs: dict[str, bytes] = {}
        self.images: dict[str, bytes] = {}
        self.request_log: list[tuple[str, str]] = []
        self.parse_mode = "normal"  # normal | no_image | never | fail_with_image | running_image
        self.parse_delay_polls = 0
        # 单文档（native_docx）路径的缺陷注入：
        #   image_endpoint_404：图片端点读回 404（视觉不可读）；
        #   native_mutation: none | transcode（读回字节与嵌入不符）|
        #                    drop_last（解析少产出一张图）| extra（多产出未知图）
        self.image_endpoint_404 = False
        self.native_mutation = "none"
        self._poll_counts: dict[str, int] = {}
        self._parse_requested: set[str] = set()
        # 写后延迟可见性：队列每项为"下一个新建对象对清单的隐藏读数"。
        # 模拟远端最终一致（写成功但清单延迟可见）；文档与 chunk 独立计数。
        self.delay_doc_visibility_queue: list[int] = []
        self.delay_chunk_visibility_queue: list[int] = []
        self._hidden_docs: dict[str, int] = {}
        self._hidden_chunks: dict[tuple[str, str], int] = {}
        # 故障队列：每项 (路径子串, 异常, after_apply)。after_apply=True 表示
        # 先照常处理（远端已生效）再抛出——模拟"写后响应丢失"。
        self.fail_queue: list[tuple[str, Exception, bool]] = []

    # ------------------------------------------------------------------ helpers
    def add_preexisting_document(self, name: str, blob: bytes, doc_id: str | None = None) -> str:
        doc_id = doc_id or f"pre_{uuid.uuid4().hex[:8]}"
        chunk_method = "picture" if name.lower().endswith((".png", ".jpg", ".jpeg")) else "naive"
        self.documents[doc_id] = {"id": doc_id, "name": name, "run": "0", "chunk_count": 0,
                                  "chunk_method": chunk_method,
                                  "parser_config": {"chunk_method": chunk_method}}
        self.blobs[doc_id] = blob
        self.chunks[doc_id] = []
        return doc_id

    def fail_once_on(self, path_substring: str, exc: Exception, after_apply: bool = False) -> None:
        self.fail_queue.append((path_substring, exc, after_apply))

    def editable_chunks(self, doc_id: str) -> list[dict]:
        return self.chunks[doc_id]

    def retrievable_chunks(self, document_ids: list[str]) -> list[dict]:
        out = []
        for d in document_ids:
            for c in self.chunks.get(d, []):
                if c.get("available", True):
                    out.append({"id": c["id"], "document_id": d, "content": c.get("content", ""),
                                "image_id": c.get("image_id"), "similarity": 0.9})
        return out

    def uploads_by_name(self, name: str) -> list[str]:
        return [d for d, doc in self.documents.items() if doc["name"] == name]

    # ------------------------------------------------------------------ routing
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        pending = self.fail_queue[0] if self.fail_queue else None
        if pending and pending[0] in path:
            self.fail_queue.pop(0)
            if not pending[2]:
                raise pending[1]  # 请求未到达服务端：不记入 request_log
        self.request_log.append((request.method, path))
        response = self._dispatch(request, path)
        if pending and pending[2] and pending[0] in path:
            raise pending[1]  # 远端已生效，但响应丢失
        return response

    def _dispatch(self, request: httpx.Request, path: str) -> httpx.Response:
        ds = f"/api/v1/datasets/{self.dataset_id}"
        if request.method == "GET" and path == "/api/v1/datasets":
            return _envelope([{"id": self.dataset_id, "parser_config": {"chunk_token_num": 512},
                               "chunk_method": "naive"}])
        if request.method == "GET" and path == f"{ds}/documents":
            docs = [d for d in self.documents.values()
                    if self._hidden_docs.get(d["id"], 0) <= 0]
            for key in [k for k, v in self._hidden_docs.items() if v > 0]:
                self._hidden_docs[key] -= 1  # 每次清单读消耗一格可见延迟
            return _envelope({"docs": docs, "total": len(docs)})
        if request.method == "POST" and path == f"{ds}/documents":
            name, blob = _parse_multipart(request.content)
            doc_id = f"doc_{uuid.uuid4().hex[:8]}"
            chunk_method = "picture" if name.lower().endswith((".png", ".jpg", ".jpeg")) else "naive"
            self.documents[doc_id] = {"id": doc_id, "name": name, "run": "0", "chunk_count": 0,
                                      "chunk_method": chunk_method,
                                      "parser_config": {"chunk_method": chunk_method}}
            self.blobs[doc_id] = blob
            self.chunks[doc_id] = []
            if self.delay_doc_visibility_queue:
                self._hidden_docs[doc_id] = self.delay_doc_visibility_queue.pop(0)
            return _envelope([{"id": doc_id, "name": name}])
        m = re.fullmatch(rf"{ds}/documents/([^/]+)", path)
        if request.method == "GET" and m:
            doc_id = m.group(1)
            blob = self.blobs.get(doc_id)
            if blob is None:
                return httpx.Response(404, json={"code": 102, "message": "document not found"})
            return httpx.Response(200, content=blob,
                                  headers={"Content-Type": "application/octet-stream"})
        if request.method == "PUT" and m:
            doc = self.documents[m.group(1)]
            payload = json.loads(request.content)
            doc.setdefault("parser_config", {}).update(payload.get("parser_config", {}))
            return _envelope(dict(doc))
        m = re.fullmatch(rf"{ds}/documents/([^/]+)/chunks", path)
        if m:
            doc_id = m.group(1)
            if request.method == "GET":
                return _envelope(self._list_chunks(doc_id))
            if request.method == "POST":
                payload = json.loads(request.content)
                chunk = {"id": f"chk_{uuid.uuid4().hex[:8]}", "content": payload["content"],
                         "available": True, "important_keywords": payload.get("important_keywords", [])}
                self.chunks.setdefault(doc_id, []).append(chunk)
                doc = self.documents[doc_id]
                doc["chunk_count"] = len(self.chunks[doc_id])
                if self.delay_chunk_visibility_queue:
                    self._hidden_chunks[(doc_id, chunk["id"])] = self.delay_chunk_visibility_queue.pop(0)
                inner = {"chunk": dict(chunk)}
                return _envelope(inner)
        if request.method == "POST" and path == f"{ds}/chunks":
            payload = json.loads(request.content)
            for doc_id in payload["document_ids"]:
                self._parse_requested.add(doc_id)
                self.documents[doc_id]["run"] = "RUNNING"
                self._poll_counts[doc_id] = 0
            return _envelope({})
        m = re.fullmatch(rf"{ds}/documents/([^/]+)/chunks/([^/]+)", path)
        if request.method == "PUT" and m:
            doc_id, chunk_id = m.group(1), m.group(2)
            payload = json.loads(request.content)
            chunk = next(c for c in self.chunks[doc_id] if c["id"] == chunk_id)
            chunk.update({k: v for k, v in payload.items()})
            return _envelope(dict(chunk))
        if request.method == "POST" and path == "/api/v1/retrieval":
            payload = json.loads(request.content)
            return _envelope({"chunks": self.retrievable_chunks(payload.get("document_ids", []))})
        m = re.fullmatch(r"/v1/document/image/(.+)", path)
        if request.method == "GET" and m:
            if self.image_endpoint_404:
                return httpx.Response(404, json={"code": 102, "message": "image not found"})
            blob = self.images.get(m.group(1))
            if blob is None:
                return httpx.Response(404, json={"code": 102, "message": "image not found"})
            return httpx.Response(200, content=blob, headers={"Content-Type": "image/png"})
        raise AssertionError(f"FakeRagFlow 未实现的请求：{request.method} {path}")

    # ------------------------------------------------------------------ parse simulation
    def _list_chunks(self, doc_id: str) -> dict:
        if doc_id in self._parse_requested:
            count = self._poll_counts.get(doc_id, 0)
            if count >= self.parse_delay_polls and self.documents[doc_id]["run"] == "RUNNING":
                self._materialize_parse(doc_id)
            self._poll_counts[doc_id] = count + 1
        items = [c for c in self.chunks.setdefault(doc_id, [])
                 if self._hidden_chunks.get((doc_id, c["id"]), 0) <= 0]
        for key in [k for k, v in self._hidden_chunks.items()
                    if k[0] == doc_id and v > 0]:
            self._hidden_chunks[key] -= 1  # 每次清单读消耗一格可见延迟
        return {"chunks": [dict(c) for c in items], "total": len(items)}

    def _materialize_parse(self, doc_id: str) -> None:
        doc = self.documents[doc_id]
        if self.parse_mode == "never":
            return  # 保持 RUNNING
        blob = self.blobs.get(doc_id, b"")
        if blob.startswith(b"PK") and self.parse_mode == "normal":
            # DOCX 载体（单文档路线）：按嵌入媒体模拟原生解析——
            # 每张图一个 image chunk + 若干无 image_id 的 OCR 残片，run=DONE。
            self._materialize_docx_parse(doc_id, blob)
            return
        if self.parse_mode == "running_image":
            # 解析仍在进行（run 保持 RUNNING），但图片碎片已提前可见（部分产物）；
            # 只物化一次，后续轮询保持原样（OBS-C-002：不得提前采用/改动）。
            if self.chunks.get(doc_id):
                return
            image_id = f"img_{uuid.uuid4().hex[:12]}"
            self.images[image_id] = blob
            self.chunks[doc_id] = [{"id": f"chk_{uuid.uuid4().hex[:8]}",
                                    "content": "（虚构OCR）解析中提前可见的碎片",
                                    "image_id": image_id, "available": True}]
            return
        if self.parse_mode == "fail_with_image":
            # 解析失败（run=FAIL），但残留早前解析留下的有效 image_id 碎片
            # （OBS-C-002：失败不得被残留图片绕过）。
            image_id = f"img_{uuid.uuid4().hex[:12]}"
            self.images[image_id] = blob
            self.chunks[doc_id] = [{"id": f"chk_{uuid.uuid4().hex[:8]}",
                                    "content": "（虚构OCR）失败前残留的碎片",
                                    "image_id": image_id, "available": True}]
            doc["run"] = "FAIL"
            return
        if self.parse_mode == "no_image":
            self.chunks[doc_id] = [{"id": f"chk_{uuid.uuid4().hex[:8]}",
                                    "content": "（虚构OCR，无image_id）演示残片", "available": True}]
        elif blob.startswith(b"\x89PNG"):
            image_id = f"img_{uuid.uuid4().hex[:12]}"
            self.images[image_id] = blob
            self.chunks[doc_id] = [{"id": f"chk_{uuid.uuid4().hex[:8]}",
                                    "content": "（虚构OCR）演示系统模板下载页截图中的文字",
                                    "image_id": image_id, "available": True}]
        else:
            self.chunks[doc_id] = [{"id": f"chk_{uuid.uuid4().hex[:8]}", "content": "占位容器（未被解析流程产生）",
                                    "available": True}]
        doc["run"] = "DONE"
        doc["chunk_count"] = len(self.chunks[doc_id])

    def _materialize_docx_parse(self, doc_id: str, blob: bytes) -> None:
        """DOCX 原生解析模拟：word/media/ 每个嵌入图片一个 image chunk，
        另产出无 image_id 的 OCR 文本残片（默认可检索——由被测方负责隔离）。"""
        import io
        import zipfile

        media: list[tuple[str, bytes]] = []
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for name in zf.namelist():
                if name.startswith("word/media/"):
                    media.append((name, zf.read(name)))
        media.sort()
        if self.native_mutation == "drop_last" and media:
            media = media[:-1]  # 解析少产出一张图（缺图场景）
        mutation_extra: bytes | None = None
        if self.native_mutation == "extra":
            from tests.unit.delivery_samples import fictional_png_bytes

            mutation_extra = fictional_png_bytes(variant=200)  # bundle 中不存在的未知图

        chunks: list[dict] = []
        for _name, data in media:
            stored = data
            if self.native_mutation == "transcode":
                mid = len(data) // 2  # 读回字节与嵌入不符（转码场景）
                stored = data[:mid] + bytes([data[mid] ^ 0xFF]) + data[mid + 1:]
            image_id = f"img_{uuid.uuid4().hex[:12]}"
            self.images[image_id] = stored
            chunks.append({"id": f"chk_{uuid.uuid4().hex[:8]}",
                           "content": "（虚构OCR）演示界面截图中的文字",
                           "image_id": image_id, "available": True})
        if mutation_extra is not None:
            image_id = f"img_{uuid.uuid4().hex[:12]}"
            self.images[image_id] = mutation_extra
            chunks.append({"id": f"chk_{uuid.uuid4().hex[:8]}",
                           "content": "（虚构OCR）未知来源截图", "image_id": image_id,
                           "available": True})
        chunks.append({"id": f"chk_{uuid.uuid4().hex[:8]}",
                       "content": "（虚构OCR）正文残片：演示手册段落文字（无 image_id）",
                       "available": True})
        chunks.append({"id": f"chk_{uuid.uuid4().hex[:8]}",
                       "content": "（虚构OCR）页眉页脚残片（无 image_id）",
                       "available": True})
        self.chunks[doc_id] = chunks
        self.documents[doc_id]["run"] = "DONE"
        self.documents[doc_id]["chunk_count"] = len(chunks)
