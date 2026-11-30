"""Mock 兼容性探针入口（会话C所有；M 可审查、可在线复用同一路径）。

``run_probe`` 用虚构 Bundle 驱动一次完整发布 + 一次重复执行，产出结构化报告，
覆盖两项"未经在线实测"的核验点（执行单 §14.6/§15）：

- 检查①：完整主题写入 + **独立核验**——探针另起客户端读取远端，不信任服务
  自报证据：
  · 逐 ACTIVE unit：正文独立读取（哈希须与提交负载一致、available）、
    图片端点读取（非空 + image/*）、按 unit 标题+0 阈值的定向召回命中主题 chunk；
  · 逐本批映射文档（全部图片载体 + 主题容器）：完整 chunk 清单按 available
    状态核验——存在 available=true 且不属于主题映射的 chunk 即"未隔离碎片"；
  · 聚合受限召回：有效业务 chunk 数量与预期映射一致、无重复、无泄漏
    （检索返回非主题/已隔离项即失败）。
  仅"命中主题"不足以通过：主题命中但碎片泄漏必须整体失败。
- 检查②：同计划重复执行幂等（重复保护，不产生重复有效内容）。

失败语义：任一独立检查或重复执行失败，整体 ``finished`` 必须为 false；检查①
失败即停，不进入重复执行。apply/gate 异常（如闸门拒绝）转换为报告错误而非向
外抛出。失败保持失败，不降级为纯文字成功。M 在线核验时以真实 transport/target
复用本函数（见 ``src/brflow/publish/probe_compat.py``）。
"""  # noqa: D205
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from brflow.adapters.ragflow import RagFlowClient
from brflow.adapters.ragflow.errors import (
    RagFlowApiError,
    RagFlowProtocolError,
    RagFlowTransportError,
)
from brflow.knowledge.contracts import UnitPublishStatus

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注
    from brflow.knowledge.contracts import (
        BatchAuthorization,
        KnowledgeBundle,
        PublicationGate,
        PublishPlan,
        PublishResult,
    )

__all__ = ["run_probe"]

_READ_ERRORS = (RagFlowTransportError, RagFlowApiError, RagFlowProtocolError)


def run_probe(service, plan: "PublishPlan", authorization: "BatchAuthorization",
              bundle: "KnowledgeBundle", credentials, gate: "PublicationGate",
              *, transport=None) -> dict:
    """执行 ①完整主题+独立核验 ②重复幂等 两项检查，返回可审查报告。

    任何阶段失败即停：报告 ``finished=False``、``errors`` 非空；
    ``checks`` 只包含已通过的检查项。
    """
    try:
        result: "PublishResult" = service.apply(plan, authorization, bundle,
                                                credentials, gate)
    except Exception as exc:  # noqa: BLE001 - 探针边界：异常转报告，finished=false
        return {"finished": False, "repeat_finished": None, "checks": [],
                "errors": [f"apply 异常：{exc}"]}
    if not result.finished:
        return {"finished": False, "repeat_finished": None,
                "checks": [], "errors": list(result.errors)}

    evidence, indep_errors = _verify_independent(plan, bundle, result,
                                                 credentials, transport)
    if indep_errors:
        return {"finished": False, "repeat_finished": None, "checks": [],
                "errors": list(result.errors) + indep_errors}
    checks = [_check1_report(result, evidence)]

    try:
        repeat = service.apply(plan, authorization, bundle, credentials, gate)
        repeat_finished = bool(repeat.finished)
        repeat_errors = list(repeat.errors)
    except Exception as exc:  # noqa: BLE001 - 重复执行失败同样转报告
        repeat_finished, repeat_errors = False, [f"repeat apply 异常：{exc}"]
    errors = [f"repeat: {e}" for e in repeat_errors]
    if repeat_finished:
        checks.append({
            "name": "check-2 重复执行幂等（同计划重复 apply：采用既有远端内容，不重复发布）",
            "repeat_finished": True,
        })
    return {"finished": bool(repeat_finished and not errors),
            "repeat_finished": repeat_finished,
            "checks": checks, "errors": errors}


# ---------------------------------------------------------------------- 独立核验
def _verify_independent(plan, bundle, result: "PublishResult", credentials,
                        transport) -> tuple[dict, list[str]]:
    """另起客户端独立读取远端；返回 (证据, 错误列表)。

    覆盖：①逐 ACTIVE unit 正文/图片/定向召回；②全部本批映射文档（图片载体+
    主题容器）的完整 chunk 清单 available 状态；③聚合受限召回的数量映射与泄漏。
    """
    client = RagFlowClient(plan.target.base_url, credentials,
                           dataset_id=plan.target.dataset_id, transport=transport)
    active = [st for st in result.units.values()
              if st.status == UnitPublishStatus.ACTIVE]
    expected = {st.chunk_id: st.unit_id for st in active if st.chunk_id}
    unit_by_id = {u.unit_id: u for u in bundle.units}
    errors: list[str] = []

    # 本批映射文档全集：主题所在文档 ∪ 全部资产载体文档（含共享资产回退场景）
    mapped_docs: dict[str, str] = {}
    for st in result.units.values():
        if st.document_id:
            mapped_docs.setdefault(st.document_id, "主题文档")
        for asset in st.assets.values():
            if asset.carrier_document_id:
                mapped_docs.setdefault(asset.carrier_document_id, "图片载体")

    # ② 逐文档完整清单：available 状态核验（清单证据 + 未隔离碎片检测）
    documents_evidence: dict[str, dict] = {}
    for doc_id, kind in sorted(mapped_docs.items()):
        try:
            chunks = client.list_chunks(doc_id)
        except _READ_ERRORS as exc:
            errors.append(f"{kind} {doc_id} 完整清单读取失败：{exc}")
            continue
        unexpected_active = sorted(
            c.get("id") for c in chunks
            if c.get("available", True) and c.get("id") not in expected)
        isolated_ids = sorted(
            c.get("id") for c in chunks if not c.get("available", True))
        documents_evidence[doc_id] = {
            "kind": kind,
            "chunks_total": len(chunks),
            "isolated_ids": isolated_ids,
            "unexpected_active": unexpected_active,
        }
        if unexpected_active:
            errors.append(
                f"{kind} {doc_id} 存在未隔离的有效碎片（available=true 且非主题映射）："
                f"{unexpected_active}")

    # ① 逐 ACTIVE unit：正文独立读取 + 哈希比对 + 图片端点 + 定向召回
    units_evidence: dict[str, dict] = {}
    for st in active:
        item: dict = {"body": None, "images": {}, "recall": None}
        try:
            chunks = client.list_chunks(st.document_id) if st.document_id else []
        except _READ_ERRORS as exc:
            errors.append(f"{st.unit_id}: 远端正文读取失败：{exc}")
            chunks = []
        chunk = next((c for c in chunks if c.get("id") == st.chunk_id), None)
        if chunk is None:
            errors.append(f"{st.unit_id}: 远端未找到主题 chunk {st.chunk_id}")
        else:
            body_sha = hashlib.sha256(
                (chunk.get("content") or "").encode("utf-8")).hexdigest()
            item["body"] = {"available": bool(chunk.get("available", True)),
                            "sha256": body_sha,
                            "matches_payload": st.payload_sha256 == body_sha}
            if not chunk.get("available", True):
                errors.append(f"{st.unit_id}: 主题 chunk 在远端不可用（available=false）")
            if st.payload_sha256 and body_sha != st.payload_sha256:
                errors.append(
                    f"{st.unit_id}: 远端正文哈希与提交负载不一致"
                    f"（{body_sha[:12]}…≠{st.payload_sha256[:12]}…）")
        for aid, asset in st.assets.items():
            if not asset.image_id:
                continue
            try:
                blob, ctype = client.read_image(asset.image_id)
            except _READ_ERRORS as exc:
                errors.append(f"{st.unit_id}/{aid}: 图片读取失败：{exc}")
                continue
            item["images"][aid] = {"image_id": asset.image_id, "bytes": len(blob),
                                   "content_type": ctype, "url": asset.url}
            if not blob:
                errors.append(f"{st.unit_id}/{aid}: 图片端点返回空字节")
            elif not ctype.startswith("image/"):
                errors.append(
                    f"{st.unit_id}/{aid}: 图片 Content-Type 非图像（{ctype or '缺失'}）")
        unit = unit_by_id.get(st.unit_id)
        if unit is not None and st.document_id and st.chunk_id:
            try:
                results = client.retrieve(unit.title,
                                          document_ids=[st.document_id],
                                          similarity_threshold=0.0)
            except _READ_ERRORS as exc:
                errors.append(f"{st.unit_id}: 召回核验失败：{exc}")
            else:
                ids = [c.get("id") for c in results]
                item["recall"] = {"question": unit.title,
                                  "document_ids": [st.document_id],
                                  "returned": ids, "hit": st.chunk_id in ids}
                if st.chunk_id not in ids:
                    errors.append(
                        f"{st.unit_id}: 独立召回未命中主题 chunk（按标题+0阈值，"
                        f"返回 {len(ids)} 条）")
        units_evidence[st.unit_id] = item

    # ③ 聚合受限召回：数量映射一致 + 无泄漏（主题命中不能掩盖碎片召回）
    aggregate_evidence: dict = {}
    all_docs = sorted(mapped_docs)
    if expected and all_docs:
        question = next((unit_by_id[st.unit_id].title for st in active
                         if st.unit_id in unit_by_id), "虚构探针聚合核验")
        try:
            results = client.retrieve(
                question, document_ids=all_docs, similarity_threshold=0.0,
                page_size=max(10, 2 * len(expected) + len(all_docs)))
        except _READ_ERRORS as exc:
            errors.append(f"聚合召回核验失败：{exc}")
        else:
            returned = [c.get("id") for c in results]
            leaked = sorted({i for i in returned
                             if i is None or i not in expected})
            count_matches = len(set(returned)) == len(expected)
            aggregate_evidence = {
                "question": question,
                "document_ids": all_docs,
                "expected_chunks": len(expected),
                "returned": returned,
                "count_matches": count_matches,
                "leaked": leaked,
            }
            if leaked:
                errors.append(
                    f"检索召回出现非主题/已隔离碎片（泄漏）：{leaked}"
                    f"（预期仅 {sorted(expected)}）")
            if not count_matches:
                errors.append(
                    f"有效业务 chunk 数量与预期映射不一致"
                    f"（预期 {len(expected)} / 召回 {len(set(returned))}）")

    return {"units": units_evidence, "documents": documents_evidence,
            "aggregate": aggregate_evidence}, errors


def _check1_report(result: "PublishResult", evidence: dict) -> dict:
    image_urls: dict[str, str] = {}
    units_report: dict[str, dict] = {}
    for st in result.units.values():
        for aid, asset in st.assets.items():
            if asset.url_verified and asset.url:
                image_urls[aid] = asset.url
        units_report[st.unit_id] = {
            "status": st.status.value,
            "document_id": st.document_id,
            "chunk_id": st.chunk_id,
            "payload_sha256": st.payload_sha256,
            "readback_sha256": st.readback_sha256,
            "retrievable": st.retrievable,
        }
    return {
        "name": "check-1 完整主题一有效chunk+已核验图链+载体隔离+容器可见（含独立核验）",
        "image_urls": image_urls,
        "units": units_report,
        "independent": evidence,
    }
