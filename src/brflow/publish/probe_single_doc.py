"""单文档承载在线探针（路线2 native_parse；仅虚构资料；由主控 M 手动执行）。

入库位置：``src/brflow/publish/probe_single_doc.py``（会话C；沿用 probe_compat.py
的入口形态与执行副本纪律）。**真实执行由 M** 展示精确 plan/目标/批次并取得匹配
批准后进行；本探针只核验 RAGFlow 单文档链路接口兼容性。

验收目标（M.md §7，不能 Mock 假造）：
- 一份来源文档一个发布版本 → 远端**恰一个** document；不接受一图一文件；
- image_id↔asset 映射以读回字节 sha256 为证据；原生碎片隔离经检索核验；
- 图链（原图端点）独立可读；重复执行不增加有效内容；
- 任一检查失败 → 整体 finished=false（退出码 1），不把 Task done/1 chunk 当
  图文成功掩盖视觉失败（P05）。

执行副本纪律：
- plan 阶段一次性构建确定性 DOCX 并持久化【图片文件 + 承载 DOCX + Bundle 快照 +
  完整 PublishPlan（layout=single_document_v1）】，只读预检 dataset 与命名冲突；
- apply 阶段加载同一执行副本：校验批准绑定、精确目标、Bundle 业务哈希、图片与
  承载字节哈希——**不重新生成任何字节**；全部校验先于客户端构造与任何网络请求，
  拒绝返回 rc=2 且零请求（永久测试断言）；
- 报告独立核验远端 document 增量/正文/图片/隔离/重复；gate 为放行桩，批准与
  权限核验由 M 的 StorePublicationGate 在真实链路另行执行。

用法（PowerShell；密钥只经环境变量，勿写入任何文件/日志）：
  $env:BRFLOW_RAGFLOW_API_KEY = "<受控提供>"
  python -m brflow.publish.probe_single_doc ^
      --base-url https://<ragflow-host> --dataset-id <dataset_id> --phase plan
  # 人工审阅 plan-*.json 后，明确批准（batch_id 一致）才执行写路径：
  python -m brflow.publish.probe_single_doc ^
      --base-url https://<ragflow-host> --dataset-id <dataset_id> --phase apply ^
      --plan-file <plan输出的json> --approve-batch <其中的batch_id>

边界（AGENTS.md §2/§6/§12）：资料为代码内虚构 Bundle（tests.unit.delivery_samples
衍生，惰性导入），不读取任何本机业务资料；图片为脚本生成的虚构 PNG；仅写本题
``BRFLOW_DOC_*`` 命名空间远端对象，不删除、不改旧内容。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from brflow.adapters.ragflow import RagFlowClient
from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchAuthorization,
    BundleAsset,
    BundleUnit,
    ConsistencyStatus,
    KnowledgeBundle,
    ObjectRef,
    PublishPlan,
    PublishTarget,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    UnitPart,
    UnitPublishStatus,
    asset_url_token,
)
from brflow.publish.payloads import build_unit_payload, payload_sha256
from brflow.publish.single_doc import (
    SingleDocumentPublishService,
    build_single_document_docx,
    single_document_name,
)

PROBE_IMAGE_COUNT = 3
PROBE_UNIT_COUNT = 3
_DEFAULT_STORE_ROOT = ".review-work/p2-delivery/probe-single-doc"

__all__ = ["EnvKeyCredentials", "ProbeGate", "main", "probe_bundle"]


class EnvKeyCredentials:
    """API Key 只经调用方/env 传入；错误消息由 RagFlowClient 统一脱敏。"""

    def __init__(self, key: str):
        self._key = key

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}


class ProbeGate:
    """放行桩（仅探针）：批准/权限核验由 M 的 StorePublicationGate 另行执行。"""

    def verify_publishable(self, bundle, operator) -> None:
        print("[gate] 探针放行桩：跳过批准/权限核验（M 在真实链路另行执行）")


class _CopyRejected(Exception):
    """执行副本校验拒绝（main/phase_apply 统一转为 rc=2，零网络）。"""


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def probe_bundle() -> KnowledgeBundle:
    """虚构多图 Bundle（确定性）：unit1 带两张图（含末图），unit2 一张，unit3 纯文本。"""
    from tests.unit.delivery_samples import fictional_png_bytes  # 惰性：共享冻结虚构样例

    aids = [f"image_probe_{i:02d}" for i in range(1, PROBE_IMAGE_COUNT + 1)]
    assets = []
    bytes_by_asset: dict[str, bytes] = {}
    for idx, aid in enumerate(aids):
        data = fictional_png_bytes(variant=0x50 + idx)
        bytes_by_asset[aid] = data
        assets.append(BundleAsset(
            asset_id=aid, rel_path=f"probe/{aid}.png",
            sha256=hashlib.sha256(data).hexdigest(), byte_size=len(data), kind="image",
            source_caption=f"（虚构图注）单文档探针图{idx + 1}",
            consistency=ConsistencyStatus.SOURCE_CONFLICT, access_labels=["general"]))
    units = []
    approvals = []
    for i in range(PROBE_UNIT_COUNT):
        ref_ids = [aids[i]] if i < PROBE_UNIT_COUNT - 1 and i < PROBE_IMAGE_COUNT else []
        if i == 0 and PROBE_IMAGE_COUNT > 1:
            ref_ids = ref_ids + [aids[-1]]
        body = f"# 单文档探针主题{i + 1}（虚构演示）\n\n探针正文{i + 1}（虚构）。\n"
        for aid in ref_ids:
            body += f"\n![（虚构图注）{aid}]({asset_url_token(aid)})\n"
        units.append(BundleUnit(
            unit_id=f"unit_probe_{i + 1:02d}",
            title=f"单文档探针主题{i + 1}（虚构演示）",
            object_refs=[ObjectRef(object_id=f"sec_probe_{i + 1:02d}", version=1,
                                   otype="section")],
            parts=[UnitPart(position=1, title=f"单文档探针主题{i + 1}（虚构演示）",
                            body=f"探针正文{i + 1}（虚构）。", asset_refs=ref_ids,
                            applicability={}, source_refs=[])],
            body_text=body, applicability={}, access_labels=["general"],
            warnings=[], source_refs=[], asset_refs=ref_ids))
        approvals.append(ApprovalRef(object_id=f"sec_probe_{i + 1:02d}", version=1,
                                     record_hash=f"probe-hash-{i + 1:02d}",
                                     decided_by="reviewer-demo-1", decided_at=_utc()))
    return KnowledgeBundle(
        compiler_strategy_version="probe-single-doc-v1",
        task_id="task_probe_single_doc",
        source_sha256=hashlib.sha256(b"fictional-probe-single-doc").hexdigest(),
        units=units, assets=assets, approvals=approvals)


def _image_bytes_table(bundle: KnowledgeBundle) -> dict[str, bytes]:
    from tests.unit.delivery_samples import fictional_png_bytes

    out: dict[str, bytes] = {}
    for idx, asset in enumerate(bundle.assets):
        out[asset.asset_id] = fictional_png_bytes(variant=0x50 + idx)
    return out


def _asset_resolver(images_dir: Path):
    def resolve(asset):
        return (images_dir / asset.rel_path).read_bytes()

    return resolve


def _load_validated_copy(args, target: PublishTarget, plan_file: Path) -> dict:
    """加载并校验 plan 持久化的执行副本（零网络；任一不符抛 _CopyRejected）。

    校验顺序固定：批准绑定 → 精确目标 → Bundle 快照与业务哈希 → 图片/承载字节。
    """
    try:
        plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _CopyRejected(f"计划文件不可读或不是 JSON：{exc}") from exc
    if not isinstance(plan_data, dict):
        raise _CopyRejected("计划文件形状不符合预期（应为 JSON 对象）")
    # ① 批准绑定：--approve-batch 必须与计划 batch_id 完全一致
    if args.approve_batch != plan_data.get("batch_id"):
        raise _CopyRejected(
            f"--approve-batch（{args.approve_batch}）与计划 batch_id"
            f"（{plan_data.get('batch_id')}）不一致：批准绑定展示的计划")
    # ② 精确目标：命令行目标必须与计划目标完全一致
    try:
        plan_target = PublishTarget.model_validate(plan_data.get("target") or {})
    except Exception as exc:  # noqa: BLE001 - 计划目标字段缺失/非法按拒绝处理
        raise _CopyRejected(f"计划目标字段缺失或非法：{exc}") from exc
    if plan_target != target:
        raise _CopyRejected(
            f"命令行目标 {target.base_url}/{target.dataset_id} 与计划目标 "
            f"{plan_target.base_url}/{plan_target.dataset_id} 不一致"
            "（批准仅适用于展示的精确目标）")
    # ③ Bundle 快照重建（model_validate 重算业务哈希）→ 与计划哈希比对
    bundle_data = plan_data.get("bundle")
    if not isinstance(bundle_data, dict):
        raise _CopyRejected("执行副本缺 Bundle 快照（bundle 字段），请重走 --phase plan")
    try:
        bundle = KnowledgeBundle.model_validate(bundle_data)
    except Exception as exc:  # noqa: BLE001
        raise _CopyRejected(f"Bundle 快照非法：{exc}") from exc
    if plan_data.get("bundle_business_sha256") != bundle.business_sha256:
        raise _CopyRejected(
            f"Bundle 快照业务哈希与计划不一致（{str(plan_data.get('bundle_business_sha256'))[:12]}…"
            f"≠{bundle.business_sha256[:12]}…；计划生成后内容已变更），请重新执行 --phase plan")
    try:
        plan = PublishPlan.model_validate({
            "batch_id": plan_data["batch_id"],
            "bundle_business_sha256": plan_data["bundle_business_sha256"],
            "target": plan_data["target"],
            "operator": plan_data.get("operator", "M-probe"),
            "created_at": plan_data["created_at"],
            "actions": plan_data["actions"],
            "warnings": plan_data.get("warnings", []),
            "layout": plan_data.get("layout", REMOTE_LAYOUT_SINGLE_DOCUMENT),
        })
    except Exception as exc:  # noqa: BLE001 - 计划字段不全按拒绝处理
        raise _CopyRejected(f"执行副本计划字段不全或非法：{exc}") from exc
    if plan.layout != REMOTE_LAYOUT_SINGLE_DOCUMENT:
        raise _CopyRejected(
            f"计划 layout={plan.layout!r} 不是单文档布局；不得以旧布局走单文档探针")
    # ④ 图片与承载 DOCX：加载同一执行副本；apply 不重新生成任何字节
    docx_info = plan_data.get("docx") or {}
    docx_path = Path(docx_info.get("path") or "")
    if not docx_info or not docx_path.is_file():
        raise _CopyRejected(
            f"计划阶段持久化的承载 DOCX 缺失：{docx_path or '（计划未记录路径）'}"
            "（apply 不重新生成字节；请重新执行 --phase plan）")
    docx_bytes = docx_path.read_bytes()
    docx_sha = hashlib.sha256(docx_bytes).hexdigest()
    if docx_sha != docx_info.get("sha256"):
        raise _CopyRejected(
            f"承载 DOCX 字节哈希与计划不一致（{docx_sha[:12]}…≠"
            f"{str(docx_info.get('sha256'))[:12]}…），请重新执行 --phase plan")
    if docx_info.get("sha256") != build_sha_of(bundle, docx_bytes):
        raise _CopyRejected("承载 DOCX 与 Bundle 快照不同源（确定性构建哈希不一致）")
    images_dir = Path(plan_data.get("images_dir") or "")
    for asset in bundle.assets:
        image_path = images_dir / asset.rel_path
        if not image_path.is_file():
            raise _CopyRejected(
                f"计划阶段持久化的图片文件缺失：{image_path}"
                "（apply 不重新生成图片；请重新执行 --phase plan）")
        image_sha = hashlib.sha256(image_path.read_bytes()).hexdigest()
        if image_sha != asset.sha256:
            raise _CopyRejected(
                f"图片字节哈希与计划不一致（{asset.asset_id}：{image_sha[:12]}…≠"
                f"{asset.sha256[:12]}…；apply 不重新生成图片），请重新执行 --phase plan")
    return {"plan_data": plan_data, "bundle": bundle, "plan": plan,
            "docx_path": docx_path, "images_dir": images_dir}


def build_sha_of(bundle: KnowledgeBundle, docx_bytes: bytes) -> str:
    """执行副本同源核验：按 Bundle 快照重建确定性 DOCX 的期望哈希。

    注意：重建只做哈希核验用途，不落盘、不替代 apply 阶段的按需构建。
    """
    expected = build_single_document_docx(bundle, _image_bytes_table(bundle))
    if hashlib.sha256(expected).hexdigest() != hashlib.sha256(docx_bytes).hexdigest():
        raise ContractError("承载 DOCX 确定性重建哈希不一致")
    return hashlib.sha256(docx_bytes).hexdigest()


# ------------------------------------------------------------------ 阶段实现
def phase_plan(args, client: RagFlowClient, target: PublishTarget,
               plan_path: Path, *, transport=None) -> int:
    """只读预检 + 生成并持久化执行副本（图片/承载 DOCX/Bundle/完整计划）。"""
    bundle = probe_bundle()
    image_table = _image_bytes_table(bundle)
    docx_bytes = build_single_document_docx(bundle, image_table)
    service = SingleDocumentPublishService(
        _make_store(args.store_root), http_timeout=args.timeout,
        poll_interval=args.poll_interval, max_poll_attempts=args.max_poll_attempts,
        asset_resolver=lambda asset: image_table[asset.asset_id],
        transport=transport)
    plan = service.plan(bundle, target, "M-probe")

    # 只读预检：dataset 可达 + 命名冲突扫描（承载名绑定 bundle 业务哈希）
    dataset = client.get_dataset()
    docs, total = client.list_documents(page_size=1000)
    names = {d.get("name") for d in docs}
    doc_name = single_document_name(bundle)
    collisions = sorted(n for n in (doc_name,) if n in names)

    # 执行副本：图片与承载 DOCX 只在此生成一次，写入持久文件
    images_dir = Path(args.store_root) / "execution-copy"
    for asset in bundle.assets:
        out = images_dir / asset.rel_path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(image_table[asset.asset_id])
    docx_path = images_dir / doc_name
    docx_path.write_bytes(docx_bytes)

    payload = {
        "phase": "plan（只读，未发生写路径；图片/承载 DOCX/Bundle/计划为持久化执行副本）",
        "generated_at": _utc(),
        "batch_id": plan.batch_id,
        "layout": plan.layout,
        "bundle_business_sha256": plan.bundle_business_sha256,
        "target": {"base_url": target.base_url, "dataset_id": target.dataset_id,
                   "fingerprint": target.fingerprint},
        "operator": "M-probe",
        "created_at": plan.created_at,
        "dataset_chunk_method": dataset.get("chunk_method"),
        "document_total": total,
        "namespace_collisions": collisions,
        "actions": [a.model_dump(mode="json") for a in plan.actions],
        "warnings": plan.warnings,
        "docx": {"path": str(docx_path), "name": doc_name,
                 "sha256": hashlib.sha256(docx_bytes).hexdigest(),
                 "byte_size": len(docx_bytes)},
        "images_dir": str(images_dir),
        "images": [{"asset_id": a.asset_id, "sha256": a.sha256,
                    "byte_size": a.byte_size} for a in bundle.assets],
        "bundle": bundle.model_dump(mode="json"),
    }
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    summary = {k: payload[k] for k in (
        "phase", "batch_id", "layout", "bundle_business_sha256", "target",
        "dataset_chunk_method", "document_total", "namespace_collisions",
        "actions", "warnings", "docx")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n[plan] 执行副本已写入 {plan_path}（含 Bundle 快照、图片与承载 DOCX）")
    print("[plan] 请人工审阅 actions/warnings；明确批准后以 --phase apply --approve-batch "
          f"{plan.batch_id} 执行写路径（apply 加载此副本，不重新生成字节）")
    return 0


def phase_apply(args, client: RagFlowClient, target: PublishTarget,
                plan_file: Path, *, transport=None,
                validated: dict | None = None) -> int:
    """加载 plan 持久化的同一执行副本，校验通过后才进入写路径。"""
    try:
        copy = validated if validated is not None else _load_validated_copy(
            args, target, plan_file)
    except _CopyRejected as exc:
        print(f"[apply] 拒绝：{exc}")
        return 2
    bundle: KnowledgeBundle = copy["bundle"]
    plan: PublishPlan = copy["plan"]

    service = SingleDocumentPublishService(
        _make_store(args.store_root), http_timeout=args.timeout,
        poll_interval=args.poll_interval, max_poll_attempts=args.max_poll_attempts,
        asset_resolver=_asset_resolver(copy["images_dir"]), transport=transport)
    authz = BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=target.fingerprint, granted_by="M(probe)",
        granted_at=_utc(), note="单文档探针批次授权（虚构资料，M 人工批准执行）")
    credentials = EnvKeyCredentials(args.key)
    result = service.apply(plan, authz, bundle, credentials, ProbeGate())
    checks = _verify_remote(client, result, bundle)
    # 重复执行：不增加有效内容（done 短路 + 同名文档数/有效 chunk 集合/unit 映射逐一比对）
    doc_name = single_document_name(bundle)
    docs_before = _count_named(client, doc_name)
    snapshot_before = _effective_chunk_snapshot(client, doc_name)
    unit_ids_before = {uid: st.chunk_id for uid, st in result.units.items()}
    result2 = service.apply(plan, authz, bundle, credentials, ProbeGate())
    docs_after = _count_named(client, doc_name)
    snapshot_after = _effective_chunk_snapshot(client, doc_name)
    unit_ids_after = {uid: st.chunk_id for uid, st in result2.units.items()}
    repeat_ok = (bool(result2.finished) and docs_before == docs_after == 1
                 and snapshot_before is not None
                 and snapshot_before == snapshot_after
                 and unit_ids_before == unit_ids_after)
    report = {
        "probe": "probe_single_doc",
        "batch_id": plan.batch_id,
        "layout": plan.layout,
        "finished": bool(result.finished) and all(c["ok"] for c in checks),
        "repeat_finished": bool(repeat_ok),
        "checks": checks,
        "units": {uid: {"status": st.status.value, "document_id": st.document_id,
                        "chunk_id": st.chunk_id,
                        "assets": {aid: {"via": a.via, "image_id": a.image_id,
                                         "url_verified": a.url_verified}
                                   for aid, a in st.assets.items()}}
                  for uid, st in result.units.items()},
        "errors": result.errors,
    }
    report_path = Path(args.store_root) / (
        f"probe-report-{datetime.now().strftime('%H%M%S')}.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n[apply] 报告已写入 {report_path}")
    print("[apply] 判读：finished=true 且 repeat_finished=true 且全部 checks 通过 → "
          "单文档链路兼容（恰一个承载 document、映射以字节哈希为证、碎片隔离、"
          "图链独立可读、重复不增内容）。任一失败整体判未通过。")
    return 0 if report["finished"] and report["repeat_finished"] else 1


def _make_store(store_root):
    from brflow.publish import FileBatchStore

    return FileBatchStore(Path(store_root) / "batches")


def _count_named(client: RagFlowClient, name: str) -> int:
    docs, _total = client.list_documents(page_size=1000)
    return sum(1 for d in docs if d.get("name") == name)


def _effective_chunk_snapshot(client: RagFlowClient, name: str) -> dict | None:
    """有效内容快照：唯一同名承载文档的 {chunk_id: (available, content_sha256)}。

    重复执行检查据此比对【有效 chunk 集合】：同名文档多份（歧义）、新增 chunk、
    同 ID 正文漂移都会改变快照（OBS-C-007）；文档不可唯一确定时返回 None。
    """
    docs, _total = client.list_documents(page_size=1000)
    named = [d for d in docs if d.get("name") == name]
    if len(named) != 1:
        return None
    chunks = client.list_chunks(named[0]["id"])
    return {c["id"]: (bool(c.get("available", True)),
                      hashlib.sha256(c.get("content", "").encode("utf-8")).hexdigest())
            for c in chunks}


def _verify_remote(client: RagFlowClient, result, bundle: KnowledgeBundle) -> list[dict]:
    """独立读回核验：document 增量/正文逐字映射/全部图片链/碎片隔离（不信任本地记账）。"""
    checks: list[dict] = []
    doc_name = single_document_name(bundle)
    docs, _total = client.list_documents(page_size=1000)
    named = [d for d in docs if d.get("name") == doc_name]
    checks.append({"name": "single_document_exists", "ok": len(named) == 1,
                   "detail": {"count": len(named), "name": doc_name}})
    if len(named) != 1:
        return checks
    doc_id = named[0]["id"]
    chunks = client.list_chunks(doc_id)
    unit_chunk_ids = {st.chunk_id for st in result.units.values() if st.chunk_id}
    fragments = [c for c in chunks
                 if c["id"] not in unit_chunk_ids]
    checks.append({"name": "native_fragments_isolated",
                   "ok": bool(fragments) and all(c.get("available") is False
                                                 for c in fragments),
                   "detail": {"fragments": len(fragments)}})
    # 每个 ACTIVE unit：远端正文与预期载荷逐字比较 + 全部图片独立读回
    # （OBS-C-007：不再在首个 unit 后中断，正文不能只看 chunk ID 被召回）
    for unit in bundle.units:
        st = result.units.get(unit.unit_id)
        if st is None or st.status != UnitPublishStatus.ACTIVE or not st.chunk_id:
            continue
        verified = {aid: a.url for aid, a in st.assets.items() if a.url}
        expected_content, _meta = build_unit_payload(unit, verified)
        remote = next((c for c in chunks if c["id"] == st.chunk_id), None)
        checks.append({
            "name": f"unit_content:{unit.unit_id}",
            "ok": remote is not None and remote.get("content") == expected_content,
            "detail": {"chunk_id": st.chunk_id,
                       "expected_sha256": payload_sha256(expected_content),
                       "remote_sha256": (payload_sha256(remote.get("content", ""))
                                         if remote is not None else None)}})
        for aid in unit.asset_refs:
            asset = st.assets.get(aid)
            expected = next((a for a in bundle.assets if a.asset_id == aid), None)
            ok = (asset is not None and expected is not None
                  and asset.via == "native_parse" and asset.url_verified
                  and bool(asset.image_id))
            if ok:
                try:
                    blob, _ct = client.read_image(asset.image_id)
                    ok = hashlib.sha256(blob).hexdigest() == expected.sha256
                except Exception as exc:  # noqa: BLE001 - 读回失败按检查失败处理
                    ok = False
                    checks.append({"name": "image_readback_error", "ok": False,
                                   "detail": {"asset": aid, "error": str(exc)}})
            checks.append({"name": f"image_chain:{unit.unit_id}:{aid}", "ok": ok,
                           "detail": {"via": asset.via if asset else None,
                                      "url_verified": (asset.url_verified
                                                       if asset else False)}})
    if unit_chunk_ids:
        results = client.retrieve("(探针读回)", document_ids=[doc_id],
                                  similarity_threshold=0.0)
        ids = {c.get("id") for c in results}
        checks.append({"name": "unit_chunks_retrievable",
                       "ok": unit_chunk_ids <= ids,
                       "detail": {"expected": sorted(unit_chunk_ids)}})
        checks.append({"name": "fragments_not_retrievable",
                       "ok": not (ids & {c["id"] for c in fragments}),
                       "detail": {}})
    return checks


# ------------------------------------------------------------------ 入口
def main(argv=None, key: str | None = None, client_factory=None,
         transport_factory=None) -> int:
    """探针命令行入口。apply 阶段全部本地校验先于客户端构造与任何网络请求。

    ``client_factory`` 仅供协作评审/测试注入 Mock（默认本模块 RagFlowClient）；
    注入 client 携带的 transport 会透传给发布服务（Mock 全链路同一代码路径）。
    ``transport_factory`` 显式提供时优先。
    """
    parser = argparse.ArgumentParser(description="RAGFlow 单文档承载探针（虚构资料）")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--dataset-id", required=True)
    parser.add_argument("--phase", choices=["plan", "apply"], default="plan")
    parser.add_argument("--plan-file", type=Path, default=None,
                        help="apply 阶段：plan 阶段输出的 JSON 文件；plan 阶段也可显式指定")
    parser.add_argument("--approve-batch", default=None,
                        help="apply 阶段：人工批准的 batch_id（须与计划一致）")
    parser.add_argument("--store-root", type=Path, default=Path(_DEFAULT_STORE_ROOT))
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--max-poll-attempts", type=int, default=15)
    args = parser.parse_args(argv)

    # 环境变量是 M 执行侧受控通道；本模块仅在入口读取，不写入任何文件/日志。
    key = key or os.environ.get("BRFLOW_RAGFLOW_API_KEY")
    if not key:
        print("[error] 未设置 BRFLOW_RAGFLOW_API_KEY（受控环境变量提供，不落盘）")
        return 2
    args.key = key
    args.store_root.mkdir(parents=True, exist_ok=True)
    target = PublishTarget(base_url=args.base_url.rstrip("/"), dataset_id=args.dataset_id)

    # apply：全部本地校验前置——先于客户端构造与任何网络请求
    validated: dict | None = None
    if args.phase == "apply":
        if not args.plan_file or not args.approve_batch:
            print("[error] apply 阶段需要 --plan-file 与 --approve-batch")
            return 2
        try:
            validated = _load_validated_copy(args, target, args.plan_file)
        except _CopyRejected as exc:
            print(f"[apply] 拒绝：{exc}")
            return 2

    factory = client_factory or (lambda *a, **kw: RagFlowClient(*a, **kw))
    client = factory(target.base_url, EnvKeyCredentials(key),
                     dataset_id=target.dataset_id, timeout=args.timeout)
    if transport_factory is not None:
        transport = transport_factory()
    else:
        transport = getattr(client, "_transport", None)  # Mock 注入透传
    try:
        client.get_dataset()  # 只读连通性检查（此时校验已全部通过）
    except Exception as exc:  # noqa: BLE001
        print(f"[error] 目标 dataset 不可达或凭据无效：{exc}")
        return 2

    if args.phase == "plan":
        plan_path = args.plan_file or (
            args.store_root / f"probe-plan-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        return phase_plan(args, client, target, Path(plan_path), transport=transport)
    return phase_apply(args, client, target, args.plan_file, transport=transport,
                       validated=validated)


if __name__ == "__main__":  # pragma: no cover — CLI 入口（文档化用法见模块 docstring）
    raise SystemExit(main())
