"""单文档承载发布（路线2 ``native_parse``；P2 布局 ``single_document_v1``）。

硬目标（M.md §7 / 验收 P01–P05）：一份来源文档一个发布版本 → 远端**恰一个**
document；不随 Object/图片数增长；不接受一图一文件；探针失败不得退回 P1 布局
冒充 P2 完成。

实现要点：
- 承载文档为确定性虚构 DOCX（bundle + 图片字节决定字节；zip 重打包固定元数据），
  名称绑定业务哈希：``BRFLOW_DOC_{task}_{业务哈希12}.docx``——内容一变即新文档；
- 原生解析后，image_id↔asset 映射以【读回字节 sha256】为唯一证据，不凭列表
  顺序猜测；文档中出现 bundle 之外/无法归属的图片 → 整文档拒绝；
- 缺图/视觉端点不可读 → 涉图 unit 显式 FAILED，不降级纯文字；
- 原生 OCR 碎片（无 image_id）禁用并经检索核验隔离；各 unit 业务正文以受控
  chunk 写入同一 document；重复发布按名称+内容哈希对账采用，不增有效内容。

状态持久化复用 BatchStore（BatchState/CAS/租约锁）；远端资产记账使用冻结契约
``AssetRemoteState.via="native_parse"``。
"""
from __future__ import annotations

import hashlib
import io
import time
import uuid
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone

import docx

from brflow.adapters.ragflow import (
    RagFlowApiError,
    RagFlowClient,
    RagFlowTransportError,
)
from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    AssetRemoteState,
    BatchAuthorization,
    BatchCheck,
    BatchState,
    KnowledgeBundle,
    PlanAction,
    PublishPlan,
    PublishResult,
    PublishTarget,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    UnitPublishStatus,
    UnitRemoteState,
    verify_apply_inputs,
)
from brflow.publish.errors import PublishLockError
from brflow.publish.naming import sanitize_name_part
from brflow.publish.payloads import build_unit_payload, payload_sha256
from brflow.publish.store import FileBatchStore

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_FIXED_TS = (1980, 1, 1, 0, 0, 0)
_IN_FLIGHT = (
    UnitPublishStatus.PENDING, UnitPublishStatus.UPLOADING_ASSETS,
    UnitPublishStatus.WAITING_PARSE, UnitPublishStatus.VERIFYING_IMAGE,
    UnitPublishStatus.ISOLATING_CARRIER, UnitPublishStatus.WRITING_CHUNK,
    UnitPublishStatus.READBACK,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def single_document_name(bundle: KnowledgeBundle) -> str:
    """承载文档名：绑定任务与完整业务哈希（同内容重试自然复用；内容一变即新文档）。"""
    return (f"BRFLOW_DOC_{sanitize_name_part(bundle.task_id)}_"
            f"{bundle.business_sha256[:12]}.docx")


def _canonical_docx_bytes(raw: bytes) -> bytes:
    """重打包 DOCX zip：固定条目顺序/时间戳/压缩级别 → 字节确定性。

    python-docx 输出本身含 zip 时间戳；此处按原条目顺序重写 ZipInfo（固定
    date_time、统一压缩），条目内容字节不变。core 属性时间在构建时另行固定。
    """
    src = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for name in src.namelist():
            info = zipfile.ZipInfo(name, date_time=_FIXED_TS)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, src.read(name))
    return out.getvalue()


def build_single_document_docx(bundle: KnowledgeBundle,
                               image_bytes: dict[str, bytes]) -> bytes:
    """确定性承载 DOCX：说明段 + 逐资产嵌入原图与图注。

    同一 (bundle, image_bytes) 两次构建必须逐字节一致（core 属性时间戳与 zip
    元数据全部固定）。图片字节由调用方按 bundle.assets 提供；缺条目或哈希不符
    即拒绝（预检职责，双保险）。
    """
    missing = [a.asset_id for a in bundle.assets if a.asset_id not in image_bytes]
    if missing:
        raise ContractError(f"承载构建缺图片字节：{'、'.join(missing)}；拒绝发布")
    document = docx.Document()
    core = document.core_properties
    core.author = "BR flow (fictional demo)"
    core.last_modified_by = "BR flow (fictional demo)"
    core.created = datetime(1980, 1, 1)
    core.modified = datetime(1980, 1, 1)
    core.title = f"BR flow 单文档承载（{bundle.task_id}，虚构演示）"
    document.add_paragraph(
        "（BR flow 单文档承载：本文件由程序确定性生成，用于原生解析产出图片；"
        "业务检索以受控 chunk 为准，本文件正文段落不承载检索语义。）")
    for asset in bundle.assets:
        data = image_bytes[asset.asset_id]
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != asset.sha256:
            raise ContractError(
                f"资产 {asset.asset_id} 字节哈希与 bundle 不符"
                f"（{actual_sha[:12]}… ≠ {asset.sha256[:12]}…）；拒绝嵌入")
        document.add_heading(f"附图 {asset.asset_id}（虚构演示）", level=1)
        document.add_picture(io.BytesIO(data))
        document.add_paragraph(asset.source_caption or "（虚构图注）")
    buffer = io.BytesIO()
    document.save(buffer)
    return _canonical_docx_bytes(buffer.getvalue())


class _Lease:
    """批次租约持有证明（P09/OBS-C-004）：失租即拒绝一切落盘。

    owner 在 apply/resume 获锁后绑定；执行链上的每次记账落盘前校验
    （owner 匹配且未过期），失效即受控停止——不产生任何磁盘变更，
    也不得再发出任何远端写请求；经既有 resume 入口由新 owner 接管续跑。
    """

    def __init__(self, store, batch_id: str, owner: str):
        self._store = store
        self._batch_id = batch_id
        self._owner = owner

    @property
    def owner(self) -> str:
        return self._owner

    def assert_held(self) -> None:
        if self._owner and not self._store.assert_lock_owner(self._batch_id,
                                                             self._owner):
            raise PublishLockError(
                f"批次租约已失效（被接管/释放/过期）：{self._batch_id}；"
                "旧持有者停止写入，本次不产生任何磁盘变更，经 resume 接管续跑")


class SingleDocumentPublishService:
    """single_document_v1 布局发布服务（传输可注入；Mock/真实同一代码路径）。"""

    def __init__(self, store: FileBatchStore, *, http_timeout: float = 30.0,
                 transport=None, poll_interval: float = 2.0,
                 max_poll_attempts: int = 15,
                 asset_resolver=None, lock_ttl_seconds: int = 600,
                 remote_check_client_factory: Callable[[PublishTarget],
                                                       RagFlowClient] | None = None):
        self._store = store
        self._http_timeout = http_timeout
        self._transport = transport
        self._poll_interval = poll_interval
        self._max_poll_attempts = max_poll_attempts
        self._asset_resolver = asset_resolver
        self._lock_ttl = lock_ttl_seconds
        self._lease: _Lease | None = None  # 仅在持有批次锁的执行链内非空
        # check 的凭据注入点（OBS-C-009，M 接线裁定项）：工厂按 state.target
        # 构造只读核对客户端；未注入时远端一致性如实返回未确认（None）。
        self._remote_check_client_factory = remote_check_client_factory

    # ------------------------------------------------------------- 客户端/持久化
    def _build_client(self, target: PublishTarget, credentials) -> RagFlowClient:
        return RagFlowClient(target.base_url, credentials,
                             dataset_id=target.dataset_id,
                             timeout=self._http_timeout, transport=self._transport)

    def _save(self, state: BatchState) -> None:
        if self._lease is not None:
            self._lease.assert_held()  # 失租先拒绝：本次不产生任何磁盘变更
        state.updated_at = utc_now_iso()
        self._store.save(state, state.revision)

    def _ensure_bundle_snapshot(self, state: BatchState, bundle: KnowledgeBundle) -> None:
        if state.bundle_ref:
            return
        if not hasattr(self._store, "save_artifact"):
            raise ContractError("批次存储不支持制品持久化，无法补齐恢复输入")
        ref = f"bundles/{state.batch_id}.json"
        snapshot = bundle.model_dump_json(indent=2).encode("utf-8")
        self._store.save_artifact(ref, snapshot)
        state.bundle_ref = ref
        state.bundle_snapshot_sha256 = hashlib.sha256(snapshot).hexdigest()
        self._save(state)

    # --------------------------------------------------------------------- plan
    def plan(self, bundle: KnowledgeBundle, target: PublishTarget,
             operator: str) -> PublishPlan:
        """单文档计划：layout 显式 single_document_v1；上传动作恰一个（不变量）。"""
        image_bytes = self._collect_asset_bytes(bundle)
        docx_bytes = build_single_document_docx(bundle, image_bytes)
        name = single_document_name(bundle)
        actions = [
            PlanAction(seq=1, kind="upload_image", detail={
                "stage": "upload_single_document", "document_name": name,
                "byte_size": len(docx_bytes),
                "sha256": hashlib.sha256(docx_bytes).hexdigest(),
                "embedded_images": len(bundle.assets)}),
            PlanAction(seq=2, kind="wait_parse", detail={
                "document_name": name, "strategy": "native_docx_parse"}),
            PlanAction(seq=3, kind="verify_image", detail={
                "strategy": "readback_bytes_sha256_mapping",
                "assets": [a.asset_id for a in bundle.assets]}),
            PlanAction(seq=4, kind="isolate_carrier", detail={
                "strategy": "disable_native_fragments_then_retrieval_check"}),
        ]
        seq = 4
        for unit in bundle.units:
            seq += 1
            actions.append(PlanAction(seq=seq, kind="write_unit_chunk",
                                      unit_id=unit.unit_id))
            seq += 1
            actions.append(PlanAction(seq=seq, kind="readback", unit_id=unit.unit_id))
            seq += 1
            actions.append(PlanAction(seq=seq, kind="activate", unit_id=unit.unit_id))
        return PublishPlan(
            batch_id=f"pb_{uuid.uuid4().hex[:12]}",
            bundle_business_sha256=bundle.business_sha256,
            target=target, operator=operator, created_at=utc_now_iso(),
            actions=actions,
            warnings=["单文档承载：原生解析碎片将隔离；image_id 映射以读回字节 sha256 为证据"],
            layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)

    def _collect_asset_bytes(self, bundle: KnowledgeBundle) -> dict[str, bytes]:
        """解析资产字节并做哈希预检（任何网络请求之前；不符即拒绝）。"""
        if self._asset_resolver is None:
            raise ContractError("未配置资产字节解析器（asset_resolver）")
        out: dict[str, bytes] = {}
        for asset in bundle.assets:
            data = self._asset_resolver(asset)
            sha = hashlib.sha256(data).hexdigest()
            if sha != asset.sha256:
                raise ContractError(
                    f"资产 {asset.asset_id} 字节哈希与 bundle 不符"
                    f"（{sha[:12]}… ≠ {asset.sha256[:12]}…）；拒绝发布")
            out[asset.asset_id] = data
        return out

    # --------------------------------------------------------------------- apply
    def apply(self, plan: PublishPlan, authorization: BatchAuthorization,
              bundle: KnowledgeBundle, credentials, gate) -> PublishResult:
        verify_apply_inputs(plan, authorization, bundle, plan.target)
        gate.verify_publishable(bundle, plan.operator)
        if plan.layout != REMOTE_LAYOUT_SINGLE_DOCUMENT:
            raise ContractError(
                "单文档发布要求 plan.layout=single_document_v1；"
                "不得以 P1 per_unit_carriers 计划走单文档通道")
        image_bytes = self._collect_asset_bytes(bundle)  # 预检先于任何网络请求
        client = self._build_client(plan.target, credentials)
        owner = f"single:{uuid.uuid4().hex[:8]}"
        if not self._store.try_lock(plan.batch_id, owner, self._lock_ttl):
            raise PublishLockError(f"批次已被其他进程持有：{plan.batch_id}")
        self._lease = _Lease(self._store, plan.batch_id, owner)
        try:
            state = self._store.load(plan.batch_id)
            if state is None:
                state = BatchState(
                    batch_id=plan.batch_id,
                    bundle_business_sha256=bundle.business_sha256,
                    target_fingerprint=plan.target.fingerprint, operator=plan.operator,
                    target=plan.target, authorization=authorization, status="running")
                for unit in bundle.units:
                    state.units[unit.unit_id] = UnitRemoteState(unit_id=unit.unit_id)
                self._store.save(state, None)  # 创建模式（CAS create）
                self._ensure_bundle_snapshot(state, bundle)
            else:
                self._assert_state_compat(state, plan, authorization)
                if state.status == "done":
                    return self._result(state, finished=True, errors=[])
            return self._run(client, state, bundle, image_bytes)
        finally:
            self._lease = None
            self._store.release_lock(plan.batch_id, owner)

    def resume(self, batch_id: str, credentials, gate) -> PublishResult:
        state = self._store.load(batch_id)
        if state is None:
            raise ContractError(f"批次不存在：{batch_id}")
        if state.status == "done":
            return self._result(state, finished=True, errors=[])
        # 先取锁再对账（OBS-C-004）：此后的一切落盘（含 stop-unresolved）都受租约保护
        owner = f"single-resume:{uuid.uuid4().hex[:8]}"
        if not self._store.try_lock(batch_id, owner, self._lock_ttl):
            raise PublishLockError(f"批次已被其他进程持有：{batch_id}")
        self._lease = _Lease(self._store, batch_id, owner)
        try:
            state = self._store.load(batch_id)  # 锁内重读：排除他方推进后的陈旧记账
            if state is None:
                raise ContractError(f"批次不存在：{batch_id}")
            if state.status == "done":
                return self._result(state, finished=True, errors=[])
            missing = [name for name, value in (
                ("target", state.target), ("authorization", state.authorization),
                ("bundle_ref", state.bundle_ref),
                ("bundle_snapshot_sha256", state.bundle_snapshot_sha256)) if not value]
            if missing:
                return self._stop_unresolved(
                    state, [f"恢复输入不完整（缺 {'、'.join(missing)}）；"
                            "需以同一 bundle 重新 apply 接续，不盲目重发"])
            try:
                snapshot = self._store.load_artifact(state.bundle_ref)
            except ContractError:
                return self._stop_unresolved(
                    state, [f"bundle 快照不可读（{state.bundle_ref}）；停下对账，不盲目重发"])
            if hashlib.sha256(snapshot).hexdigest() != state.bundle_snapshot_sha256:
                return self._stop_unresolved(
                    state, ["bundle 快照哈希与记账不一致（可能被篡改）；停下对账，禁止续发"])
            bundle = KnowledgeBundle.model_validate_json(snapshot.decode("utf-8"))
            plan_equivalent = PublishPlan(
                batch_id=state.batch_id, bundle_business_sha256=bundle.business_sha256,
                target=state.target, operator=state.operator,
                created_at=state.updated_at or utc_now_iso(), actions=[],
                layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)
            try:
                verify_apply_inputs(plan_equivalent, state.authorization, bundle,
                                    state.target)
            except ContractError as exc:
                return self._stop_unresolved(state, [f"恢复对账失败：{exc}"])
            try:
                gate.verify_publishable(bundle, state.operator)
            except ContractError as exc:
                return self._stop_unresolved(state, [f"发布闸门拒绝续跑：{exc}"])
            client = self._build_client(state.target, credentials)
            image_bytes = self._collect_asset_bytes(bundle)
            return self._run(client, state, bundle, image_bytes)
        finally:
            self._lease = None
            self._store.release_lock(batch_id, owner)

    # ------------------------------------------------------------------ check
    def check(self, batch_id: str) -> BatchCheck:
        """只读核对（OBS-C-009）：批次记账完整性 +（注入远端工厂时）远端一致性。

        返回真实检查结果，不固定报成功：
        - 本地核对（始终执行）：bundle 快照完整性、unit 记账（ACTIVE/chunk_id/
          读回哈希/检索可见/资产核验）、上传意图标记已消解；
        - 远端核对（``remote_check_client_factory`` 注入且批次完成时）：承载
          文档唯一性、unit→chunk 映射、正文逐字读回、业务 chunk 远端有效
          状态与当前检索实测（发布同口径，不以本地历史 retrievable 代替）、
          原生 chunk 全量隔离（含 image chunk，OBS-C-010）、图片逐张读回；
        - 无法核验的项如实置 ``consistent=None``（未确认）；发现不一致 → False。
        check 不取批次锁、不写任何记账、不发远端写请求。
        """
        state = self._store.load(batch_id)
        if state is None:
            return BatchCheck(batch_id=batch_id, exists=False)
        finished = state.status == "done"
        errors: list[str] = []
        local: dict = {"units": {}}

        # ---- 本地核对（无需凭据）
        bundle: KnowledgeBundle | None = None
        snapshot_intact = False
        if state.bundle_ref and state.bundle_snapshot_sha256:
            try:
                snapshot = self._store.load_artifact(state.bundle_ref)
                if hashlib.sha256(snapshot).hexdigest() == state.bundle_snapshot_sha256:
                    bundle = KnowledgeBundle.model_validate_json(snapshot.decode("utf-8"))
                    snapshot_intact = (bundle.business_sha256
                                       == state.bundle_business_sha256)
                else:
                    errors.append("bundle 快照哈希与记账不一致（可能被篡改）")
            except (ContractError, ValueError) as exc:
                errors.append(f"bundle 快照不可读：{exc}")
        else:
            errors.append("批次缺少 bundle 快照记账（bundle_ref/哈希）")
        local["snapshot_intact"] = snapshot_intact

        units_ok = bool(state.units)
        for uid, st in state.units.items():
            problems: list[str] = []
            if st.status != UnitPublishStatus.ACTIVE:
                problems.append(f"status={st.status.value}")
            if not st.chunk_id:
                problems.append("缺 chunk_id")
            if not st.payload_sha256 or st.readback_sha256 != st.payload_sha256:
                problems.append("读回哈希与提交哈希不一致")
            if st.retrievable is not True:
                problems.append("检索可见性未确认")
            for aid, asset in st.assets.items():
                if (asset.via != "native_parse" or not asset.url_verified
                        or not asset.image_id):
                    problems.append(f"资产 {aid} 未完成核验")
            local["units"][uid] = problems
            if problems:
                units_ok = False
        if finished and self._store.read_upload_intent(batch_id):
            units_ok = False
            errors.append("批次已完成但在途上传标记未消解（OBS-C-006 记账不一致）")
        local["units_ok"] = units_ok

        # ---- 判定与远端核对
        consistent: bool | None = None
        remote: dict = {"executed": False}
        if not finished:
            note = ("批次未完成：远端一致性不判定（resume 续跑；"
                    "完成批次远端复核用 check/显式探针）")
        elif errors or not units_ok or not snapshot_intact:
            consistent = False
            note = "本地记账核对不一致"
        elif self._remote_check_client_factory is None:
            remote["reason"] = ("未注入 remote_check_client_factory"
                                "（凭据注入点待 M 接线）；本地记账一致"
                                "不据此宣称远端一致")
            note = "远端核验未执行，如实未确认"
        else:
            assert bundle is not None  # snapshot_intact 分支已保证
            try:
                client = self._remote_check_client_factory(state.target)
                remote = self._check_remote(client, state, bundle)
                ok_flags = [v["ok"] for v in remote.values()
                            if isinstance(v, dict) and "ok" in v]
                consistent = bool(ok_flags) and all(ok_flags)
                note = "远端一致性核对完成"
            except (RagFlowTransportError, RagFlowApiError) as exc:
                remote = {"executed": False, "error": f"远端核对请求失败：{exc}"}
                note = "远端核对请求失败：无法核验，如实未确认"
        details = {"status": state.status, "layout": REMOTE_LAYOUT_SINGLE_DOCUMENT,
                   "local": local, "remote": remote, "errors": errors, "note": note}
        return BatchCheck(batch_id=batch_id, exists=True, finished=finished,
                          consistent=consistent, details=details)

    def _check_remote(self, client: RagFlowClient, state: BatchState,
                      bundle: KnowledgeBundle) -> dict:
        """远端一致性核对（只读）：文档唯一/映射/正文读回/隔离/图片。

        逐项返回 ``{ok, ...}``；网络异常向上传播，由 check 转为未确认。
        """
        out: dict = {"executed": True}
        name = single_document_name(bundle)
        recorded_doc_ids = sorted({st.document_id for st in state.units.values()
                                   if st.document_id})
        docs, _total = client.list_documents()
        named = [d for d in docs if d.get("name") == name]
        doc_id = named[0]["id"] if len(named) == 1 else None
        out["document_unique"] = {
            "ok": (len(named) == 1 and len(recorded_doc_ids) == 1
                   and doc_id in recorded_doc_ids),
            "named": len(named), "recorded": recorded_doc_ids}
        out["document_id"] = doc_id
        if doc_id is None:
            for key in ("unit_mapping", "unit_readback", "business_chunks_enabled",
                        "business_retrievable_now",
                        "native_chunks_isolated", "images_readable"):
                out[key] = {"ok": False, "detail": "承载文档不唯一/不存在，无法核对"}
            return out
        chunks = client.list_chunks(doc_id)
        by_id = {c["id"]: c for c in chunks}
        business_ids = {st.chunk_id for st in state.units.values() if st.chunk_id}

        missing = [uid for uid, st in state.units.items()
                   if not st.chunk_id or st.chunk_id not in by_id]
        out["unit_mapping"] = {"ok": not missing, "missing": missing}

        # 业务 chunk 远端有效状态（OBS-C-009 复审）：禁用后正文/ID 不变，
        # 不查 available 会漏报「内容已不可检索」的一致。
        disabled_business = sorted(
            cid for cid in business_ids
            if cid not in by_id or by_id[cid].get("available", True) is False)
        out["business_chunks_enabled"] = {"ok": not disabled_business,
                                          "disabled": disabled_business}

        drifted: list[str] = []
        for unit in bundle.units:
            st = state.units.get(unit.unit_id)
            if st is None or not st.chunk_id or st.chunk_id not in by_id:
                continue  # 映射缺失已由 unit_mapping 报告
            verified = {aid: a.url for aid, a in st.assets.items() if a.url}
            expected, _meta = build_unit_payload(unit, verified)
            if by_id[st.chunk_id].get("content") != expected:
                drifted.append(unit.unit_id)
        out["unit_readback"] = {"ok": not drifted, "drifted": drifted}

        # 当前可检索性（本次实测，不以本地历史 retrievable=True 代替）：
        # 与发布期 `_activate_unit` 同口径——unit chunk 命中检索结果，
        # 且结果不含任何禁用 chunk。
        not_retrievable: list[str] = []
        for unit in bundle.units:
            st = state.units.get(unit.unit_id)
            if st is None or not st.chunk_id or st.chunk_id not in by_id:
                continue
            results = client.retrieve(unit.title, document_ids=[doc_id],
                                      similarity_threshold=0.0)
            ids = {c.get("id") for c in results}
            hit = st.chunk_id in ids
            clean = not any(by_id.get(i, {}).get("available", True) is False
                            for i in ids if i)
            if not (hit and clean):
                not_retrievable.append(unit.unit_id)
        out["business_retrievable_now"] = {
            "ok": not not_retrievable, "not_retrievable": not_retrievable}

        native = [c for c in chunks if c["id"] not in business_ids]
        alive = [c["id"] for c in native if c.get("available", True)]
        out["native_chunks_isolated"] = {"ok": bool(native) and not alive,
                                         "native": len(native),
                                         "still_available": alive}

        problems: list[str] = []
        for asset in bundle.assets:
            recorded = next((a for st in state.units.values()
                             for a in st.assets.values()
                             if a.asset_id == asset.asset_id), None)
            if recorded is None or not recorded.image_id:
                problems.append(f"{asset.asset_id}:缺映射")
                continue
            try:
                blob, _ct = client.read_image(recorded.image_id)
            except (RagFlowTransportError, RagFlowApiError) as exc:
                problems.append(f"{asset.asset_id}:读回失败:{exc}")
                continue
            if hashlib.sha256(blob).hexdigest() != asset.sha256:
                problems.append(f"{asset.asset_id}:字节不一致")
        out["images_readable"] = {"ok": not problems, "problems": problems}
        return out

    def _assert_state_compat(self, state: BatchState, plan: PublishPlan,
                             authorization: BatchAuthorization) -> None:
        if state.bundle_business_sha256 != plan.bundle_business_sha256:
            raise ContractError("批次记账的业务哈希与计划不一致：内容已变更，须新建计划并重新授权")
        if state.target_fingerprint != plan.target.fingerprint:
            raise ContractError("批次记账的目标与计划不一致：目标变更须重新授权")
        if state.authorization is not None and state.authorization != authorization:
            raise ContractError("批次已记账了不同的授权；不得以新授权续用旧批次")

    # --------------------------------------------------------------------- 主链路
    def _run(self, client: RagFlowClient, state: BatchState,
             bundle: KnowledgeBundle, image_bytes: dict[str, bytes]) -> PublishResult:
        evidence: list[dict] = []
        self._init_asset_states(state, bundle)
        try:
            doc_id, doc_error, stop = self._ensure_single_document(
                client, state, bundle, image_bytes, evidence)
            if doc_id is None:
                if stop == "unresolved":
                    return self._stop_unresolved(state, [doc_error])
                return self._fail_all_pending(state, doc_error)
            problems = self._wait_native_parse(client, state, bundle, doc_id, evidence)
            if problems:
                return self._fail_all_pending(state, problems[0])
            verified, asset_problems = self._map_images(
                client, state, bundle, doc_id, evidence)
            doc_problem = next((p for p in asset_problems if p.startswith("DOC:")), None)
            if doc_problem:
                return self._fail_all_pending(state, doc_problem[4:])
            self._isolate_fragments(client, state, doc_id, evidence)
            for unit in bundle.units:
                self._write_unit(client, state, unit, verified, doc_id, evidence)
            self._finalize(state)
            errors = [st.error for st in state.units.values()
                      if st.status == UnitPublishStatus.FAILED and st.error]
            return self._result(state, finished=state.status == "done", errors=errors)
        except RagFlowTransportError as exc:
            return self._stop_unresolved(
                state, [f"单文档发布网络中断（停下对账，resume 可续）：{exc}"])
        except RagFlowApiError as exc:
            return self._fail_all_pending(state, f"远端拒绝单文档发布请求：{exc}")

    def _init_asset_states(self, state: BatchState, bundle: KnowledgeBundle) -> None:
        """资产记账初始化：归属首个引用它的 unit（与 P1 host 语义一致）。"""
        for unit in bundle.units:
            st = state.units.get(unit.unit_id)
            if st is None:
                st = UnitRemoteState(unit_id=unit.unit_id)
                state.units[unit.unit_id] = st
            assets = dict(st.assets)
            changed = False
            for aid in unit.asset_refs:
                if aid not in assets:
                    assets[aid] = AssetRemoteState(asset_id=aid,
                                                   via="native_parse")
                    changed = True
            if changed:
                state.units[unit.unit_id] = st.model_copy(update={"assets": assets})
        self._save(state)

    def _assert_lease_held(self) -> None:
        """变更前的租约校验（OBS-C-004）：失租即停止，该变更不发生。

        覆盖远端写请求（上传/配置/解析/禁用碎片/写 chunk）与保护性本地记账
        （上传意图标记）。仅靠 ``_save`` 前校验不够——失租可发生在两次落盘
        之间的远端写窗口（如碎片清单 GET 返回之后、``update_chunk`` PUT 之前），
        旧 owner 不得继续发出任何写请求，也不得新建保护性记账。
        """
        if self._lease is not None:
            self._lease.assert_held()

    def _upload_intent_owner(self) -> str:
        """标记文件的诊断字段：当前租约持有者（无租约则为空串）。"""
        return self._lease.owner if self._lease is not None else ""

    def _has_document_evidence(self, state: BatchState) -> bool:
        """批次内任一 unit 记账了远端 document_id（OBS-C-006 第三轮）：上传成功、
        映射已落盘而标记已清的中断窗口里，凭它继续按名对账，不走全新上传。"""
        return any(st.document_id for st in state.units.values())

    def _record_document_mapping(self, state: BatchState, doc_id: str) -> None:
        """远端 document 映射先记账（OBS-C-006 第三轮清除时序）。

        doc_id 写入全部 unit（single_document_v1 布局下所有 unit 同属这一份
        承载文档）并落盘，之后才允许清除上传意图标记——「收到成功响应、清
        标记后中断」的恢复仍有可对账证据，不重传第二份。幂等：映射一致时
        不重复落盘。
        """
        changed = False
        for uid, st in state.units.items():
            if st.document_id != doc_id:
                state.units[uid] = st.model_copy(update={"document_id": doc_id})
                changed = True
        if changed:
            self._save(state)

    def _ensure_single_document(
            self, client: RagFlowClient, state: BatchState, bundle: KnowledgeBundle,
            image_bytes: dict[str, bytes],
            evidence: list[dict]) -> tuple[str | None, str, str]:
        """名称+字节对账：已存在且字节一致 → 采用；不一致 → 拒绝；缺失 → 上传。

        返回 ``(doc_id, error, stop)``，``stop`` ∈ ``"ok"|"failed"|"unresolved"``。
        上传意图以 store 标记文件先记账（OBS-C-006/OBS-C-008；契约 status
        Literal 冻结不扩字面量）：上传请求发出前落盘，进程在远端成功后、异常
        记录前中断也能被恢复识别——带标记的恢复只按名对账采用，不补发第二份。
        上传成功后先持久化远端映射（doc_id → 全部 unit），再清标记（第三轮
        清除时序）：「收到成功响应、清标记后中断」的恢复凭 unit.document_id
        证据继续对账。上传响应丢失（写后歧义）按有界对账收敛：读到唯一同名
        且字节一致才采用；窗口内未见 → unresolved 停下（未读到内容不等于
        确认未写入）。
        """
        docx_bytes = build_single_document_docx(bundle, image_bytes)
        expected_sha = hashlib.sha256(docx_bytes).hexdigest()
        name = single_document_name(bundle)
        docs, _total = client.list_documents()
        matches = [d for d in docs if d.get("name") == name]
        if len(matches) > 1:
            return None, f"同名承载文档多份（{name}），歧义拒绝写入", "failed"
        if matches:
            doc_id, adopt_error = self._adopt_document(
                client, expected_sha, matches[0], evidence, "single_doc_adopted")
            if doc_id is None:
                return None, adopt_error, "failed"
            self._record_document_mapping(state, doc_id)  # 映射先记账（幂等）
            self._store.clear_upload_intent(state.batch_id)  # 已可见：在途上传歧义就此消解
            return doc_id, "", "ok"
        if (self._store.read_upload_intent(state.batch_id)
                or self._has_document_evidence(state)):
            # 上传意图标记或映射证据已记账（OBS-C-006）：远端可能已有该文档
            # （响应丢失/成功后中断/清单延迟可见）。只对账采用；窗口未见不补发
            # ——宁可多次对账，不产生第二份文档。
            adopted, adopt_error, found = self._poll_document_by_name(
                client, name, expected_sha, evidence, "single_doc_adopted_on_resume")
            if found:
                if adopted is None:
                    return None, adopt_error, "failed"
                self._record_document_mapping(state, adopted)
                self._store.clear_upload_intent(state.batch_id)
                return adopted, "", "ok"
            return None, ("上传意图/映射已记账且有界对账未见同名文档"
                          "（无法排除在途上传/清单延迟可见）；不盲目补发第二份，"
                          "resume/apply 继续对账"), "unresolved"
        if state.status == "unresolved":
            # 恢复场景（无上传意图标记、无映射证据：歧义来自后续阶段，如缺输入
            # 停下后的重 apply）：先有界对账再补传；带意图/证据的批次走上一分支，
            # 不会以 unresolved 到达这里——该补传不构成第二份文档风险
            adopted, adopt_error, found = self._poll_document_by_name(
                client, name, expected_sha, evidence, "single_doc_adopted_on_resume")
            if found:
                if adopted is None:
                    return None, adopt_error, "failed"
                self._record_document_mapping(state, adopted)
                return adopted, "", "ok"
        self._assert_lease_held()  # OBS-C-004：失租则标记与上传请求都不发生
        self._store.write_upload_intent(state.batch_id, self._upload_intent_owner())
        try:
            doc = client.upload_document(name, docx_bytes, _DOCX_MIME)
            doc_id = doc["id"]
        except RagFlowTransportError:
            adopted, adopt_error, found = self._poll_document_by_name(
                client, name, expected_sha, evidence, "single_doc_adopted_after_loss")
            if found:
                if adopted is None:
                    return None, adopt_error, "failed"
                self._record_document_mapping(state, adopted)
                self._store.clear_upload_intent(state.batch_id)
                return adopted, "", "ok"
            return None, ("承载文档上传响应丢失且有界对账未见同名文档"
                          "（未读到内容不等于确认未写入，不盲目补发第二份）；"
                          "停下对账，resume 可续"), "unresolved"
        except RagFlowApiError as exc:
            # 远端明确拒绝：服务端未创建文档，无写后歧义；清除标记防死锁后终态失败
            self._store.clear_upload_intent(state.batch_id)
            return None, f"承载文档上传被远端拒绝：{exc}", "failed"
        self._record_document_mapping(state, doc_id)  # 映射先落盘，再清标记（OBS-C-006）
        self._store.clear_upload_intent(state.batch_id)  # 上传成功：歧义消解
        parser_config: dict = {}
        parser_config.setdefault("raptor", {})["use_raptor"] = False
        parser_config.setdefault("graphrag", {})["use_graphrag"] = False
        try:
            self._assert_lease_held()  # OBS-C-004
            client.update_document(doc_id, {"parser_config": parser_config})
        except RagFlowApiError as exc:
            return None, f"承载配置写入被远端拒绝：{exc}", "failed"
        evidence.append({"kind": "single_doc_uploaded", "document_id": doc_id,
                         "name": name, "sha256": expected_sha,
                         "embedded_images": len(bundle.assets)})
        return doc_id, "", "ok"

    def _adopt_document(self, client: RagFlowClient, expected_sha: str, doc: dict,
                        evidence: list[dict], kind: str) -> tuple[str | None, str]:
        """采用同名承载文档：字节读回一致才算采用；读取失败/不一致一律拒绝复用。"""
        doc_id = doc["id"]
        try:
            remote = client.download_document(doc_id)
        except (RagFlowTransportError, RagFlowApiError) as exc:
            return None, f"承载文档字节读取失败，拒绝复用：{exc}"
        if hashlib.sha256(remote).hexdigest() != expected_sha:
            return None, "远端同名承载文档字节不一致，拒绝复用"
        evidence.append({"kind": kind, "document_id": doc_id, "sha256": expected_sha})
        return doc_id, ""

    def _poll_document_by_name(self, client: RagFlowClient, name: str,
                               expected_sha: str, evidence: list[dict],
                               kind: str) -> tuple[str | None, str, bool]:
        """有界按名对账（写后响应丢失/清单可见延迟场景）。

        返回 ``(doc_id, error, found)``；``found=False`` 表示窗口内未观察到同名
        文档——这不证明远端不存在，调用方不得据此补发写请求。
        """
        for _attempt in range(self._max_poll_attempts):
            docs, _total = client.list_documents()
            matches = [d for d in docs if d.get("name") == name]
            if len(matches) > 1:
                return None, f"同名承载文档多份（{name}），歧义拒绝写入", True
            if matches:
                doc_id, adopt_error = self._adopt_document(
                    client, expected_sha, matches[0], evidence, kind)
                return doc_id, adopt_error, True
            time.sleep(self._poll_interval)
        return None, "", False

    def _wait_native_parse(self, client: RagFlowClient, state: BatchState,
                           bundle: KnowledgeBundle, doc_id: str,
                           evidence: list[dict]) -> list[str]:
        """触发并轮询原生解析：DONE 才继续。

        产出 image chunk（文档声明了资产）→ 继续；无资产文档的纯文本解析结果
        同样继续（OBS-C-011，单文档正文路径——残片随后全部隔离，业务内容按
        unit 写入）；声明了资产却未产出 image chunk → 失败；FAIL → 失败。"""
        parse_triggered = False
        for _attempt in range(self._max_poll_attempts):
            docs, _total = client.list_documents()
            doc = next((d for d in docs if d.get("id") == doc_id), None)
            chunks = client.list_chunks(doc_id)
            run = str((doc or {}).get("run", "0"))
            image_chunks = [c for c in chunks if c.get("image_id")]
            if run == "FAIL":
                self._isolate_best_effort(client, state, doc_id)
                return ["承载文档原生解析失败（远端 run=FAIL）；已尽力隔离残留碎片"]
            if run == "DONE":
                if image_chunks:
                    evidence.append({"kind": "native_parse", "document_id": doc_id,
                                     "image_chunks": len(image_chunks),
                                     "total_chunks": len(chunks)})
                    return []
                if chunks and not bundle.assets:
                    # 无资产文档（OBS-C-011）：解析只产出文本残片属正常，
                    # 不要求 image chunk、不判缺图
                    evidence.append({"kind": "native_parse", "document_id": doc_id,
                                     "image_chunks": 0, "total_chunks": len(chunks),
                                     "text_only": True})
                    return []
                if chunks:
                    self._isolate_best_effort(client, state, doc_id)
                    return ["解析完成但未产出原生 image chunk；已尽力隔离残片，"
                            "不降级纯文字"]
                # DONE 但碎片尚未可见：继续有界轮询
            elif run in ("0", "UNSTART", "", "None") and not parse_triggered:
                self._assert_lease_held()  # OBS-C-004
                client.trigger_parse([doc_id])
                parse_triggered = True
            time.sleep(self._poll_interval)
        return [f"解析在限定轮询内未产出原生 image chunk（{doc_id}）；阶段保留，"
                "resume 可续候，不降级纯文字"]

    def _map_images(self, client: RagFlowClient, state: BatchState,
                    bundle: KnowledgeBundle, doc_id: str,
                    evidence: list[dict]) -> tuple[dict[str, str], list[str]]:
        """读回字节 sha256 映射：唯一证据；未知图/同字节复用 → 整文档拒绝。

        返回 (verified_urls, problems)。文档级问题以 ``DOC:`` 前缀标记；
        资产级问题（缺图/读回失败）记录到对应 AssetRemoteState.error。
        """
        chunks = client.list_chunks(doc_id)
        image_chunks = [c for c in chunks if c.get("image_id")]
        sha_to_ids: dict[str, list[str]] = {}
        read_failures: list[str] = []
        for chunk in image_chunks:
            image_id = chunk["image_id"]
            try:
                blob, _ct = client.read_image(image_id)
            except RagFlowApiError as exc:
                read_failures.append(f"image_id={image_id} 读回失败：{exc}")
                continue
            sha_to_ids.setdefault(hashlib.sha256(blob).hexdigest(), []).append(image_id)
        sha_to_assets: dict[str, list[str]] = {}
        for asset in bundle.assets:
            sha_to_assets.setdefault(asset.sha256, []).append(asset.asset_id)
        problems: list[str] = []
        unknown = [sha for sha in sha_to_ids if sha not in sha_to_assets]
        if unknown:
            return {}, [f"DOC:文档存在无法归属到 bundle 的图片"
                        f"（sha256={unknown[0][:12]}…）；归属不明，整文档拒绝"]
        verified: dict[str, str] = {}
        for asset in bundle.assets:
            sharing = sha_to_assets[asset.sha256]
            ids = sha_to_ids.get(asset.sha256, [])
            if len(sharing) > 1:
                message = (f"资产 {'、'.join(sharing)} 同字节复用"
                           f"（sha256={asset.sha256[:12]}…），读回无法归属到唯一"
                           " asset；归属不明，拒绝")
                for aid in sharing:
                    self._set_asset_state(state, aid, {"error": message})
                return {}, [f"DOC:{message}"]
            if len(ids) != 1:
                message = (f"缺图：资产 {asset.asset_id} 无唯一原生 image_id 证据"
                           f"（候选 {len(ids)} 个）")
                if read_failures:
                    message += f"；读回失败记录：{'；'.join(read_failures)}"
                self._set_asset_state(state, asset.asset_id, {"error": message})
                problems.append(message)
                continue
            image_id = ids[0]
            url = f"{state.target.base_url}/v1/document/image/{image_id}"
            verified[asset.asset_id] = url
            self._set_asset_state(state, asset.asset_id, {
                "carrier_document_id": doc_id, "image_id": image_id, "url": url,
                "url_verified": True, "via": "native_parse", "error": None})
        evidence.append({"kind": "image_mapping", "document_id": doc_id,
                         "verified": sorted(verified), "problems": problems})
        return verified, problems

    def _isolate_fragments(self, client: RagFlowClient, state: BatchState,
                           doc_id: str, evidence: list[dict]) -> None:
        """禁用无 image_id 的【原生残片】并经检索核验不回流（不通过即拒绝）。

        此前运行已写入的受控业务 chunk（OBS-C-005）按记账 chunk_id 与载荷哈希
        双重保护，不得被禁用。
        """
        chunks = client.list_chunks(doc_id)
        disabled = self._disable_fragments(
            client, doc_id, chunks, self._protected_chunk_ids(state, chunks))
        for _attempt in range(self._max_poll_attempts):
            results = client.retrieve("(隔离核验)", document_ids=[doc_id],
                                      similarity_threshold=0.0)
            returned = {c.get("id") for c in results}
            if not returned & disabled:
                evidence.append({"kind": "fragments_isolated", "document_id": doc_id,
                                 "disabled": sorted(disabled)})
                return
            time.sleep(self._poll_interval)
        raise ContractError(
            "原生碎片隔离未生效：已禁用残片仍出现在检索中；禁止在此文档上继续写入")

    def _protected_chunk_ids(self, state: BatchState,
                             chunks: list[dict]) -> set[str]:
        """受控业务 chunk 双重保护（OBS-C-005）：记账 chunk_id + 载荷哈希匹配。

        哈希保护覆盖"响应丢失后已落地但 chunk_id 未记账"的恢复场景（意图先记账
        留下的 payload_sha256）；两者都不命中才视为原生残片。
        """
        recorded_ids = {st.chunk_id for st in state.units.values() if st.chunk_id}
        recorded_shas = {st.payload_sha256 for st in state.units.values()
                         if st.payload_sha256}
        protected: set[str] = set()
        for chunk in chunks:
            if chunk["id"] in recorded_ids:
                protected.add(chunk["id"])
            elif (not chunk.get("image_id")
                  and payload_sha256(chunk.get("content", "")) in recorded_shas):
                protected.add(chunk["id"])
        return protected

    def _disable_fragments(self, client: RagFlowClient, doc_id: str,
                           chunks: list[dict], protected: set[str]) -> set[str]:
        """隔离全部非业务 chunk（OBS-C-010）：原生文本残片与带 image_id 的原生
        image chunk（其 OCR 正文同样是未受控内容，不得参与召回）一律禁用；
        图片可读性经原图端点独立保留，与 chunk 可检索性无关。
        受控业务 chunk 双重保护跳过（OBS-C-005）。"""
        disabled: set[str] = set()
        for chunk in chunks:
            if not chunk.get("available", True):
                continue
            if chunk["id"] in protected:
                continue  # 受控业务 chunk：禁用会使已发布内容不可检索（OBS-C-005）
            self._assert_lease_held()  # OBS-C-004：失租则禁用写入也不发出
            client.update_chunk(doc_id, chunk["id"], {
                "content": chunk.get("content", ""), "available": False,
                "important_keywords": chunk.get("important_keywords", [])})
            disabled.add(chunk["id"])
        return disabled

    def _isolate_best_effort(self, client: RagFlowClient, state: BatchState,
                             doc_id: str) -> None:
        """失败路径兜底：尽力禁用碎片（业务 chunk 同样受保护）；异常不掩盖主失败原因。"""
        try:
            chunks = client.list_chunks(doc_id)
            self._disable_fragments(
                client, doc_id, chunks, self._protected_chunk_ids(state, chunks))
        except (RagFlowTransportError, RagFlowApiError):
            pass

    def _write_unit(self, client: RagFlowClient, state: BatchState, unit,
                    verified: dict[str, str], doc_id: str, evidence: list[dict]) -> None:
        uid = unit.unit_id
        st = state.units.get(uid) or UnitRemoteState(unit_id=uid)
        state.units[uid] = st
        if st.status == UnitPublishStatus.ACTIVE:
            return
        prior_attempt = st.payload_sha256 is not None  # 早前运行留下的写意图（可能已落地）
        missing = [aid for aid in unit.asset_refs if aid not in verified]
        if missing:
            details = []
            for aid in missing:
                asset_state = st.assets.get(aid)
                details.append(asset_state.error if asset_state and asset_state.error
                               else f"{aid} 缺图")
            state.units[uid] = st.model_copy(update={
                "status": UnitPublishStatus.FAILED,
                "error": f"资产 {('、'.join(missing))} 未完成核验，禁止写主题 chunk"
                         f"（{'；'.join(details)}）；不降级为纯文字"})
            self._save(state)
            return
        content, meta = build_unit_payload(unit, verified)
        sha = payload_sha256(content)
        state.units[uid] = st.model_copy(update={
            "status": UnitPublishStatus.WRITING_CHUNK, "document_id": doc_id,
            "payload_sha256": sha})
        self._save(state)  # 意图先记账：即使响应丢失，resume/repeat 可凭哈希对账
        ambiguous = prior_attempt or st.chunk_id is not None
        cid: str | None = None
        try:
            if ambiguous:
                # 在途写意图（OBS-C-006）：只对账采用（有界轮询），未见不补发 POST——
                # 未读到内容不等于确认未写入；保留意图停下，resume 继续对账
                found = self._poll_chunk_by_payload(client, doc_id, sha)
                if found is not None:
                    cid = found["id"]
                    evidence.append({"kind": "chunk_adopted", "unit_id": uid,
                                     "chunk_id": cid})
            else:
                duplicate = self._find_chunk_by_payload(client, doc_id, sha)
                if duplicate is not None:  # 重复保护：同内容已存在，采用不重发
                    cid = duplicate["id"]
                    evidence.append({"kind": "chunk_adopted", "unit_id": uid,
                                     "chunk_id": cid})
                else:
                    try:
                        self._assert_lease_held()  # OBS-C-004：失租则写入不发出
                        cid = client.add_chunk(
                            doc_id, content, meta["important_keywords"])["id"]
                    except RagFlowTransportError:
                        # 写后歧义：远端可能已成功；有界对账，读到即采用
                        found = self._poll_chunk_by_payload(client, doc_id, sha)
                        if found is not None:
                            cid = found["id"]
                            evidence.append({"kind": "chunk_adopted_after_loss",
                                             "unit_id": uid, "chunk_id": cid})
                        # 仍未读到 → cid 保持 None：不盲目补发第二份（容器保守语义）
        except RagFlowTransportError as exc:
            raise RagFlowTransportError(f"主题 chunk 写入网络失败：{exc}") from exc
        if cid is None:
            state.units[uid] = state.units[uid].model_copy(update={
                "status": UnitPublishStatus.UNRESOLVED,
                "error": "业务 chunk 写入意图已记账，对账窗口内未见同哈希内容"
                         "（无法排除写后延迟）；不自动重发 POST，resume 继续对账"})
            state.status = "unresolved"
            self._save(state)
            evidence.append({"kind": "chunk_write_deferred", "unit_id": uid})
            return
        state.units[uid] = state.units[uid].model_copy(update={"chunk_id": cid})
        self._save(state)
        readback_ok = self._readback_unit(client, state, uid, doc_id, cid, content,
                                          evidence)
        if not readback_ok:
            return
        self._activate_unit(client, state, uid, unit, doc_id, cid)

    def _find_chunk_by_payload(self, client: RagFlowClient, doc_id: str,
                               sha: str) -> dict | None:
        chunks = client.list_chunks(doc_id)
        return next((c for c in chunks
                     if payload_sha256(c.get("content", "")) == sha), None)

    def _poll_chunk_by_payload(self, client: RagFlowClient, doc_id: str,
                               sha: str) -> dict | None:
        """有界按内容哈希对账（写后响应丢失/清单可见延迟场景）。

        返回 None 表示窗口内未观察到——这不证明远端不存在，调用方不得据此补发。
        """
        for _attempt in range(self._max_poll_attempts):
            found = self._find_chunk_by_payload(client, doc_id, sha)
            if found is not None:
                return found
            time.sleep(self._poll_interval)
        return None

    def _readback_unit(self, client: RagFlowClient, state: BatchState, uid: str,
                       doc_id: str, cid: str, content: str,
                       evidence: list[dict]) -> bool:
        for _attempt in range(self._max_poll_attempts):
            chunks = client.list_chunks(doc_id)
            remote = next((c for c in chunks if c["id"] == cid), None)
            if remote is not None and remote.get("content") == content:
                state.units[uid] = state.units[uid].model_copy(update={
                    "readback_sha256": state.units[uid].payload_sha256,
                    "status": UnitPublishStatus.READBACK})
                evidence.append({"kind": "readback", "unit_id": uid, "chunk_id": cid,
                                 "sha256": state.units[uid].payload_sha256})
                self._save(state)
                return True
            time.sleep(self._poll_interval)
        state.units[uid] = state.units[uid].model_copy(update={
            "status": UnitPublishStatus.UNRESOLVED,
            "error": "读回在限定轮询内与载荷不一致（可见延迟或漂移）；停下对账，不重写"})
        state.status = "unresolved"
        self._save(state)
        return False

    def _activate_unit(self, client: RagFlowClient, state: BatchState, uid: str,
                       unit, doc_id: str, cid: str) -> None:
        disabled = {c["id"] for c in client.list_chunks(doc_id)
                    if c.get("available", True) is False}
        for _attempt in range(self._max_poll_attempts):
            results = client.retrieve(unit.title, document_ids=[doc_id],
                                      similarity_threshold=0.0)
            ids = [c.get("id") for c in results]
            if cid in ids and not (disabled & {i for i in ids if i}):
                state.units[uid] = state.units[uid].model_copy(update={
                    "status": UnitPublishStatus.ACTIVE, "retrievable": True})
                self._save(state)
                return
            time.sleep(self._poll_interval)
        state.units[uid] = state.units[uid].model_copy(update={
            "status": UnitPublishStatus.FAILED,
            "error": "激活校验失败：主题 chunk 检索不可见或已隔离碎片仍在召回；"
                     "不记录为可检索"})
        self._save(state)

    # --------------------------------------------------------------------- 记账辅助
    def _set_asset_state(self, state: BatchState, asset_id: str, fields: dict) -> None:
        """更新资产记账；资产不存在于任何 unit（未知资产）即拒绝（默认拒绝）。"""
        for uid, st in state.units.items():
            if asset_id in st.assets:
                updated = st.assets[asset_id].model_copy(update=fields)
                assets = dict(st.assets)
                assets[asset_id] = updated
                state.units[uid] = st.model_copy(update={"assets": assets})
                return
        raise ContractError(f"资产 {asset_id} 不属于任何 unit，拒绝记账")

    def _fail_all_pending(self, state: BatchState, message: str) -> PublishResult:
        """文档级失败：未完成 unit 一律 FAILED（不降级纯文字），已完成 unit 如实保留。"""
        for uid, st in state.units.items():
            if st.status != UnitPublishStatus.ACTIVE:
                state.units[uid] = st.model_copy(
                    update={"status": UnitPublishStatus.FAILED, "error": message})
        state.status = "failed"
        self._save(state)
        return self._result(state, finished=False, errors=[message])

    def _stop_unresolved(self, state: BatchState, errors: list[str]) -> PublishResult:
        state.status = "unresolved"
        for uid, st in state.units.items():
            if st.status in _IN_FLIGHT:
                state.units[uid] = st.model_copy(
                    update={"status": UnitPublishStatus.UNRESOLVED})
        self._save(state)
        return self._result(state, finished=False, errors=errors)

    def _finalize(self, state: BatchState) -> None:
        statuses = [st.status for st in state.units.values()]
        if UnitPublishStatus.UNRESOLVED in statuses:
            state.status = "unresolved"
        elif UnitPublishStatus.FAILED in statuses:
            state.status = "failed"
        elif statuses and all(s == UnitPublishStatus.ACTIVE for s in statuses):
            state.status = "done"
        else:
            state.status = "running"
        self._save(state)

    def _result(self, state: BatchState, *, finished: bool, errors: list[str],
                resumed_from: str | None = None) -> PublishResult:
        return PublishResult(batch_id=state.batch_id, finished=finished,
                             units=dict(state.units), errors=errors,
                             readback_evidence=[], resumed_from=resumed_from)


__all__ = [
    "SingleDocumentPublishService", "build_single_document_docx",
    "single_document_name",
]
