"""受控 RAGFlow 发布服务（会话C所有；真实环境操作只由主控M执行）。

实现契约 ``brflow.knowledge.contracts.PublishService``（v3 签名）。

信任边界（v3，顺序不可调换，均在任何网络请求之前）：
  ``verify_apply_inputs(plan, authorization, bundle, target)``（内容哈希按当前
  内容重算比对 + 计划/授权/目标三方一致）→ ``gate.verify_publishable(...)``
  （M 接线闸门：当前批准状态与受控身份/权限）→ 才允许逐阶段"先记意图再发请求"。

主路径（执行单 §9）：
  固定快照 → 图片原生入库（名称+字节判重）→ 有限轮询原生 image_id →
  核验图片端点可读 → 隔离图片载体 OCR chunk（读回+检索确认）→
  把完整主题及全部已核验图链写成一个有效业务 chunk（载体复用或受控容器）→
  有限读回比对 → 检索隔离校验后激活并记账。

恢复语义（v2/v3 复核点3）：``BatchState`` 持久化 target/authorization/bundle_ref/
快照哈希与逐 unit 进度；传输歧义一律先对账（内容哈希扫描）再决定采用或补发
一次，仍歧义即 UNRESOLVED 停下，不盲目重发、不删除旧内容、不把图片失败降级
成纯文字成功。进度更新按契约以整体替换方式写 ``BatchState.units``。
"""
from __future__ import annotations

import copy
import hashlib
import time
import uuid
from typing import Callable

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
    BatchConflictError,
    BatchState,
    BatchStore,
    BundleAsset,
    BundleUnit,
    ConsistencyStatus,
    KnowledgeBundle,
    PlanAction,
    PublicationGate,
    PublishPlan,
    PublishResult,
    PublishTarget,
    UnitPublishStatus,
    UnitRemoteState,
    verify_apply_inputs,
)

from .errors import PublishError, PublishLockError
from .naming import (
    CONTAINER_PLACEHOLDER,
    carrier_document_name,
    container_document_name,
    mime_for_filename,
)
from .payloads import build_unit_payload, payload_sha256
from .store import FileBatchStore, utc_now_iso

#: M 复核点⑤接缝：资产相对路径 → 原始字节。由 M 接线注入
#: （如 ``lambda a: (assets_root / a.rel_path).read_bytes()``）。
AssetContentResolver = Callable[[BundleAsset], bytes]

_IMAGE_MAGICS = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8", b"RIFF")


def _looks_like_image(blob: bytes) -> bool:
    return any(blob.startswith(magic) for magic in _IMAGE_MAGICS)


def _new_batch_id() -> str:
    return f"pb_{uuid.uuid4().hex[:12]}"


class RagFlowPublishService:
    """契约发布服务的 httpx 实现。测试可注入 ``transport``（httpx.MockTransport）。"""

    def __init__(
        self,
        batch_store: BatchStore,
        *,
        http_timeout: float = 30.0,
        transport=None,
        poll_interval: float = 2.0,
        max_poll_attempts: int = 15,
        asset_resolver: AssetContentResolver | None = None,
        lock_ttl_seconds: int = 600,
    ):
        self._store = batch_store
        self._http_timeout = http_timeout
        self._transport = transport
        self._poll_interval = poll_interval
        self._max_poll_attempts = max_poll_attempts
        self._asset_resolver = asset_resolver
        self._lock_ttl = lock_ttl_seconds

    # ------------------------------------------------------------------ plan
    def plan(self, bundle: KnowledgeBundle, target: PublishTarget, operator: str) -> PublishPlan:
        find_active = getattr(self._store, "find_active", None)
        warnings: list[str] = []
        if find_active is not None:
            active = find_active(bundle.business_sha256, target.fingerprint)
            if active is not None:
                raise ContractError(
                    f"同内容同目标已有活跃批次 {active.batch_id}（{active.status}）："
                    "请先 resume 或 check 处理该批次，不得重复生成计划")
        else:  # pragma: no cover - FileBatchStore 必有；防御其他实现
            warnings.append("批次存储不支持按内容查找活跃批次，plan 级重复防护降级为内容级判重")

        host_owner: dict[str, str] = {}
        asset_order: list[str] = []
        for unit in bundle.units:
            for aid in unit.asset_refs:
                if aid not in host_owner:
                    host_owner[aid] = unit.unit_id
                    asset_order.append(aid)
        asset_map = {a.asset_id: a for a in bundle.assets}

        actions: list[PlanAction] = []
        seq = 0

        def add(kind: str, unit_id: str | None = None, asset_id: str | None = None,
                detail: dict | None = None) -> None:
            nonlocal seq
            seq += 1
            actions.append(PlanAction(seq=seq, kind=kind, unit_id=unit_id,
                                      asset_id=asset_id, detail=detail or {}))

        for aid in asset_order:
            asset = asset_map[aid]
            add("upload_image", asset_id=aid, detail={"document_name": carrier_document_name(asset, bundle=bundle)})
            add("wait_parse", asset_id=aid)
            add("verify_image", asset_id=aid)

        container_used = False
        for unit in bundle.units:
            owned = [aid for aid in unit.asset_refs if host_owner.get(aid) == unit.unit_id]
            if owned:
                host = f"carrier:{owned[0]}"
            else:
                host = "container"
                container_used = True
                if unit.asset_refs:
                    warnings.append(
                        f"unit {unit.unit_id} 引用的图片载体已被先前主题绑定为主题承载，"
                        "该主题 chunk 改用受控容器，禁止在载体上二次绑定")
            add("isolate_carrier", unit_id=unit.unit_id, detail={"host": host})
            add("write_unit_chunk", unit_id=unit.unit_id, detail={"host": host})
            add("readback", unit_id=unit.unit_id, detail={"host": host})
            add("activate", unit_id=unit.unit_id, detail={"host": host})

        conflicts = [a.asset_id for a in bundle.assets
                     if a.consistency == ConsistencyStatus.SOURCE_CONFLICT]
        if conflicts:
            warnings.append("图文来源冲突资产（人工选择带警示保留，不改为一致）："
                            + ", ".join(conflicts))
        if container_used:
            warnings.append("公共文本 chunk 新增/受控容器路径未经在线实测：apply 前须由 M 完成探针①核验")
        warnings.append("图片原生载体解析依赖 OCR 产出 image_id；解析失败按失败阻断，不降级纯文字")

        return PublishPlan(
            batch_id=_new_batch_id(),
            bundle_business_sha256=bundle.business_sha256,
            target=target,
            operator=operator,
            created_at=utc_now_iso(),
            actions=actions,
            warnings=warnings,
        )

    # ------------------------------------------------------------------ apply
    def apply(self, plan: PublishPlan, authorization: BatchAuthorization,
              bundle: KnowledgeBundle, credentials, gate: PublicationGate) -> PublishResult:
        # v3 信任边界：内容哈希按当前内容重算比对 + 三方一致；随后闸门核验
        # 当前批准/权限。任一不过即在第一个网络请求之前拒绝，无静默续发分支。
        verify_apply_inputs(plan, authorization, bundle, plan.target)
        gate.verify_publishable(bundle, plan.operator)
        client = self._build_client(plan.target, credentials)
        asset_bytes = self._collect_asset_bytes(bundle)

        state = self._store.load(plan.batch_id)
        if state is not None and state.status == "done":
            self._assert_state_compat(state, plan, authorization)
            return self._result_from_state(state, finished=True, errors=[], resumed_from=None)
        if state is None:
            state = self._create_state(plan, authorization, bundle)
        else:
            self._assert_state_compat(state, plan, authorization)
            # 兼容预置/历史状态：记账字段缺失时以本次（已通过三方校验的）入参回填
            if state.target is None:
                state.target = plan.target
            if state.authorization is None:
                state.authorization = authorization
            self._ensure_bundle_snapshot(state, bundle)

        owner = f"apply:{uuid.uuid4().hex[:8]}"
        if not self._store.try_lock(plan.batch_id, owner, self._lock_ttl):
            raise PublishLockError(f"批次已被其他进程持有：{plan.batch_id}")
        try:
            state = self._store.load(plan.batch_id) or state
            self._assert_state_compat(state, plan, authorization)
            if state.target is None:
                state.target = plan.target
            if state.authorization is None:
                state.authorization = authorization
            ctx = _RunContext(self, client, state, bundle, asset_bytes, owner=owner)
            errors: list[str] = []
            for unit in bundle.units:
                status = ctx.status_of(unit.unit_id)
                if status == UnitPublishStatus.ACTIVE:
                    continue
                if status == UnitPublishStatus.FAILED:
                    errors.append(f"{unit.unit_id}: {ctx.error_of(unit.unit_id)}")
                    continue
                self._advance_unit(ctx, unit)
                if ctx.stopped:
                    break
                status = ctx.status_of(unit.unit_id)
                if status == UnitPublishStatus.FAILED:
                    errors.append(f"{unit.unit_id}: {ctx.error_of(unit.unit_id)}")
            self._finalize(ctx)
            return self._result(ctx, finished=ctx.state.status == "done",
                                errors=errors, resumed_from=None)
        finally:
            self._store.release_lock(plan.batch_id, owner)

    # ------------------------------------------------------------------ resume
    def resume(self, batch_id: str, credentials, gate: PublicationGate) -> PublishResult:
        state = self._store.load(batch_id)
        if state is None:
            raise ContractError(f"批次不存在：{batch_id}")
        owner = f"resume:{uuid.uuid4().hex[:8]}"
        if not self._store.try_lock(batch_id, owner, self._lock_ttl):
            raise PublishLockError(f"批次已被其他进程持有：{batch_id}")
        try:
            state = self._store.load(batch_id) or state
            missing = [name for name, value in (
                ("target", state.target),
                ("authorization", state.authorization),
                ("bundle_ref", state.bundle_ref),
                ("bundle_snapshot_sha256", state.bundle_snapshot_sha256),
            ) if not value]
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
            # 计划等价物：恢复时计划本体不持久化，用记账的授权/目标重建校验输入
            plan_equivalent = PublishPlan(
                batch_id=state.batch_id,
                bundle_business_sha256=bundle.business_sha256,
                target=state.target,
                operator=state.operator,
                created_at=state.updated_at or utc_now_iso(),
                actions=[],
            )
            try:
                verify_apply_inputs(plan_equivalent, state.authorization, bundle, state.target)
                self._assert_state_compat(state, plan_equivalent, state.authorization)
            except ContractError as exc:
                return self._stop_unresolved(state, [f"恢复对账失败：{exc}"])
            try:
                gate.verify_publishable(bundle, state.operator)
            except ContractError as exc:
                return self._stop_unresolved(state, [f"发布闸门拒绝续跑：{exc}"])

            # 已完成批次重复恢复只返回历史记账；仍须核验快照、授权和当前 gate。
            # 远端重新核验由显式探针执行，resume 不产生额外网络请求。
            if state.status == "done":
                return self._result_from_state(state, finished=True, errors=[], resumed_from=batch_id)

            client = self._build_client(state.target, credentials)
            asset_bytes = self._collect_asset_bytes(bundle, prefer_artifacts=True)
            ctx = _RunContext(self, client, state, bundle, asset_bytes, owner=owner)
            errors: list[str] = []
            for unit in bundle.units:
                status = ctx.status_of(unit.unit_id)
                if status == UnitPublishStatus.ACTIVE:
                    self._audit_active_unit(ctx, unit)  # 先对账：旧映射漂移复核（只读）
                elif status == UnitPublishStatus.FAILED:
                    errors.append(f"{unit.unit_id}: {ctx.error_of(unit.unit_id)}")
                    continue
                else:
                    self._advance_unit(ctx, unit)
                if ctx.stopped:
                    break
                status = ctx.status_of(unit.unit_id)
                if status == UnitPublishStatus.FAILED:
                    errors.append(f"{unit.unit_id}: {ctx.error_of(unit.unit_id)}")
            self._finalize(ctx)
            return self._result(ctx, finished=ctx.state.status == "done",
                                errors=errors, resumed_from=batch_id)
        finally:
            self._store.release_lock(batch_id, owner)

    # ------------------------------------------------------------------ check
    def check(self, batch_id: str) -> BatchCheck:
        state = self._store.load(batch_id)
        if state is None:
            return BatchCheck(batch_id=batch_id, exists=False)
        finished = state.status == "done"
        consistent: bool | None = None
        if finished:
            consistent = True
            for st in state.units.values():
                if st.status != UnitPublishStatus.ACTIVE:
                    consistent = False
                elif not st.payload_sha256 or st.readback_sha256 != st.payload_sha256:
                    consistent = False
                elif st.retrievable is not True:
                    consistent = False
                else:
                    for asset in st.assets.values():
                        if not asset.url_verified or asset.carrier_isolated is not True:
                            consistent = False
        details = {
            "status": state.status,
            "note": "check 为本地记账核对；未完成批次 resume 核对远端，完成批次远端复核用显式探针",
            "units": {uid: {"status": st.status.value, "chunk_id": st.chunk_id,
                            "payload_sha256": st.payload_sha256,
                            "readback_sha256": st.readback_sha256}
                      for uid, st in state.units.items()},
        }
        return BatchCheck(batch_id=batch_id, exists=True, finished=finished,
                          consistent=consistent, details=details)

    # ------------------------------------------------------------------ 内部：准备
    def _build_client(self, target: PublishTarget, credentials) -> RagFlowClient:
        return RagFlowClient(target.base_url, credentials, dataset_id=target.dataset_id,
                             timeout=self._http_timeout, transport=self._transport)

    def _collect_asset_bytes(self, bundle: KnowledgeBundle, *,
                             prefer_artifacts: bool = False) -> dict[str, bytes]:
        """资产字节预检（M 复核点⑤接缝）：哈希不符在网络前拒绝；制品持久化供 resume。"""
        out: dict[str, bytes] = {}
        has_artifacts = hasattr(self._store, "load_artifact")
        for asset in bundle.assets:
            artifact_ref = f"assets/{asset.sha256}.bin"
            blob: bytes | None = None
            if prefer_artifacts and has_artifacts and self._store.has_artifact(artifact_ref):
                blob = self._store.load_artifact(artifact_ref)
            if blob is None and self._asset_resolver is not None:
                blob = self._asset_resolver(asset)
            if blob is None:
                continue  # 阶段可能不需要字节；真正需要时按失败处理
            if hashlib.sha256(blob).hexdigest() != asset.sha256:
                raise ContractError(
                    f"资产 {asset.asset_id} 字节 sha256 与登记不符（进入网络前拒绝，"
                    "不发布未核实内容）")
            out[asset.asset_id] = blob
            if hasattr(self._store, "save_artifact") and not self._store.has_artifact(artifact_ref):
                self._store.save_artifact(artifact_ref, blob)
        return out

    def _create_state(self, plan: PublishPlan, authorization: BatchAuthorization,
                      bundle: KnowledgeBundle) -> BatchState:
        if not hasattr(self._store, "save_artifact"):
            raise ContractError("批次存储不支持制品持久化，无法满足 resume 自足恢复输入")
        ref = f"bundles/{plan.batch_id}.json"
        snapshot = bundle.model_dump_json(indent=2).encode("utf-8")
        self._store.save_artifact(ref, snapshot)
        state = BatchState(
            batch_id=plan.batch_id,
            bundle_business_sha256=bundle.business_sha256,
            target_fingerprint=plan.target.fingerprint,
            operator=plan.operator,
            status="running",
            target=plan.target,
            authorization=authorization,
            bundle_ref=ref,
            bundle_snapshot_sha256=hashlib.sha256(snapshot).hexdigest(),
        )
        self._store.save(state, None)
        return state

    def _ensure_bundle_snapshot(self, state: BatchState, bundle: KnowledgeBundle) -> None:
        if state.bundle_ref:
            return
        if not hasattr(self._store, "save_artifact"):
            raise ContractError("批次存储不支持制品持久化，无法补齐 resume 恢复输入")
        ref = f"bundles/{state.batch_id}.json"
        snapshot = bundle.model_dump_json(indent=2).encode("utf-8")
        self._store.save_artifact(ref, snapshot)
        state.bundle_ref = ref
        state.bundle_snapshot_sha256 = hashlib.sha256(snapshot).hexdigest()
        self._store.save(state, state.revision)

    def _assert_state_compat(self, state: BatchState, plan: PublishPlan,
                             authorization: BatchAuthorization) -> None:
        if state.bundle_business_sha256 != plan.bundle_business_sha256:
            raise ContractError("批次记账的业务哈希与计划不一致：内容已变更，须新建计划并重新授权")
        if state.target_fingerprint != plan.target.fingerprint:
            raise ContractError("批次记账的目标与计划不一致：目标变更须重新授权")
        if state.authorization is not None and state.authorization != authorization:
            raise ContractError("批次已记账了不同的授权；不得以新授权续用旧批次")

    def _stop_unresolved(self, state: BatchState, errors: list[str]) -> PublishResult:
        state.status = "unresolved"
        self._store.save(state, state.revision)
        return PublishResult(batch_id=state.batch_id, finished=False,
                             units=dict(state.units), errors=errors, resumed_from=state.batch_id)

    def _finalize(self, ctx: _RunContext) -> None:
        statuses = [st.status for st in ctx.state.units.values()]
        if ctx.stopped or UnitPublishStatus.UNRESOLVED in statuses:
            ctx.state.status = "unresolved"
        elif UnitPublishStatus.FAILED in statuses:
            ctx.state.status = "failed"
        elif statuses and all(s == UnitPublishStatus.ACTIVE for s in statuses):
            ctx.state.status = "done"
        else:
            ctx.state.status = "running"
        ctx.save()

    def _result(self, ctx: _RunContext, *, finished: bool, errors: list[str],
                resumed_from: str | None) -> PublishResult:
        evidence = list(ctx.evidence)
        for st in ctx.state.units.values():
            if st.status == UnitPublishStatus.ACTIVE:
                evidence.append({
                    "kind": "unit_active", "unit_id": st.unit_id,
                    "document_id": st.document_id, "chunk_id": st.chunk_id,
                    "payload_sha256": st.payload_sha256,
                    "readback_sha256": st.readback_sha256,
                    "retrievable": st.retrievable,
                    "assets": {aid: {"image_id": a.image_id, "url": a.url,
                                     "url_verified": a.url_verified,
                                     "carrier_isolated": a.carrier_isolated}
                               for aid, a in st.assets.items()},
                })
        return PublishResult(batch_id=ctx.state.batch_id, finished=finished,
                             units=dict(ctx.state.units), errors=errors,
                             readback_evidence=evidence, resumed_from=resumed_from)

    def _result_from_state(self, state: BatchState, *, finished: bool, errors: list[str],
                           resumed_from: str | None) -> PublishResult:
        evidence = []
        for st in state.units.values():
            if st.status == UnitPublishStatus.ACTIVE:
                evidence.append({
                    "kind": "unit_active", "unit_id": st.unit_id,
                    "document_id": st.document_id, "chunk_id": st.chunk_id,
                    "payload_sha256": st.payload_sha256,
                    "readback_sha256": st.readback_sha256, "retrievable": st.retrievable,
                })
        return PublishResult(batch_id=state.batch_id, finished=finished,
                             units=dict(state.units), errors=errors,
                             readback_evidence=evidence, resumed_from=resumed_from)

    # ------------------------------------------------------------------ 内部：unit 状态机
    def _advance_unit(self, ctx: _RunContext, unit: BundleUnit) -> None:
        uid = unit.unit_id
        if ctx.status_of(uid) == UnitPublishStatus.UNRESOLVED:
            # 歧义续跑：先对账，再按事实续段（不盲目重发）
            st = ctx.unit_state(uid)
            if st.payload_sha256:
                outcome = self._reconcile_intent(ctx, unit)
                if outcome == "stopped":
                    return
                if outcome == "adopted":
                    pass  # 映射已记账、状态已置 READBACK，直接进入读回段
            else:
                # 意图尚未落账：各阶段均可凭名称+字节/内容判重安全重放
                ctx.update_unit(uid, status=UnitPublishStatus.UPLOADING_ASSETS)
                ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.PENDING:
            ctx.update_unit(uid, status=UnitPublishStatus.UPLOADING_ASSETS)
            ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.UPLOADING_ASSETS:
            for aid in unit.asset_refs:
                canon = ctx.ensure_asset(aid)
                if canon.carrier_document_id is None:
                    self._upload_carrier(ctx, unit, aid, canon)
                    if ctx.stopped or ctx.status_of(uid) == UnitPublishStatus.FAILED:
                        return
            ctx.update_unit(uid, status=UnitPublishStatus.WAITING_PARSE)
            ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.WAITING_PARSE:
            for aid in unit.asset_refs:
                canon = ctx.ensure_asset(aid)
                if canon.image_id is None:
                    self._wait_parse(ctx, unit, aid, canon)
                    if ctx.stopped or ctx.status_of(uid) == UnitPublishStatus.FAILED:
                        return
            ctx.update_unit(uid, status=UnitPublishStatus.VERIFYING_IMAGE)
            ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.VERIFYING_IMAGE:
            for aid in unit.asset_refs:
                canon = ctx.ensure_asset(aid)
                if not canon.url_verified:
                    self._verify_image(ctx, unit, aid, canon)
                    if ctx.stopped or ctx.status_of(uid) == UnitPublishStatus.FAILED:
                        return
            ctx.update_unit(uid, status=UnitPublishStatus.ISOLATING_CARRIER)
            ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.ISOLATING_CARRIER:
            self._isolate_carriers(ctx, unit)
            if ctx.stopped or ctx.status_of(uid) == UnitPublishStatus.FAILED:
                return
            ctx.update_unit(uid, status=UnitPublishStatus.WRITING_CHUNK)
            ctx.save()
        if ctx.status_of(uid) == UnitPublishStatus.WRITING_CHUNK:
            self._write_theme(ctx, unit)
            if ctx.stopped or ctx.status_of(uid) == UnitPublishStatus.FAILED:
                return
        if ctx.status_of(uid) == UnitPublishStatus.READBACK:
            self._readback_and_activate(ctx, unit)

    def _reconcile_intent(self, ctx: _RunContext, unit: BundleUnit) -> str:
        """写意图已记账的 UNRESOLVED unit 恢复对账。

        返回 "adopted"（远端已有同哈希内容，采用其映射并置 READBACK）、
        "absent"（确认远端没有，置 WRITING_CHUNK 待按计划补发一次）、
        "stopped"（对账读取本身失败，保持 UNRESOLVED）。
        """
        uid = unit.unit_id
        sha = ctx.unit_state(uid).payload_sha256
        candidates: list[str] = []
        for aid in unit.asset_refs:
            canon = ctx.canonical_asset(aid)
            if canon is not None and canon.carrier_document_id:
                candidates.append(canon.carrier_document_id)
        kind, _host_for_scan = ctx.host_decision(unit)
        if kind == "container":
            container_name = container_document_name(ctx.bundle)
            try:
                docs, _total = ctx.client.list_documents()
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"恢复对账读取失败：{exc}")
                return "stopped"
            matches = [d["id"] for d in docs if d.get("name") == container_name]
            if len(matches) == 1:
                candidates.append(matches[0])
            elif len(matches) > 1:
                ctx.fail_unit(uid, f"恢复对账发现同名容器多份（{container_name}），歧义拒绝")
                return "stopped"
        for doc_id in candidates:
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"恢复对账读取失败：{exc}")
                return "stopped"
            duplicate = next(
                (c for c in chunks if payload_sha256(c.get("content", "")) == sha), None)
            if duplicate is not None:
                ctx.update_unit(uid, chunk_id=duplicate["id"], document_id=doc_id,
                                status=UnitPublishStatus.READBACK)
                ctx.save()
                return "adopted"
        kind, host_aid = ctx.host_decision(unit)
        if kind == "container":
            ctx.stop_unresolved(uid, "文本新增写入尚未在对账中可见；无法排除写后延迟，"
                                     "保留意图，不自动重发 POST")
            return "stopped"
        if kind == "carrier":
            canon = ctx.ensure_asset(host_aid)
            if canon.carrier_document_id:
                ctx.update_unit(uid, document_id=canon.carrier_document_id)
        ctx.update_unit(uid, status=UnitPublishStatus.WRITING_CHUNK)
        ctx.save()
        return "absent"

    def _upload_carrier(self, ctx: _RunContext, unit: BundleUnit, aid: str,
                        canon: AssetRemoteState) -> None:
        uid = unit.unit_id
        asset = ctx.asset_map[aid]
        name = carrier_document_name(asset, bundle=ctx.bundle)
        blob = ctx.asset_bytes.get(aid)
        if blob is None:
            ctx.fail_unit(uid, f"资产 {aid} 原始字节不可用（解析器未提供且无持久化副本），"
                               "无法原生入库；不降级为纯文字")
            return
        try:
            docs, _total = ctx.client.list_documents()
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"写前列出远端文档失败：{exc}")
            return
        matches = [d for d in docs if d.get("name") == name]
        if len(matches) > 1:
            ctx.fail_unit(uid, f"同名远端文档多份（{name}），重复判定歧义，拒绝写入")
            return
        doc_id: str | None = None
        if matches:
            doc_id = matches[0]["id"]
            try:
                remote = ctx.client.download_document(doc_id)
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"同名文档字节读取失败，拒绝覆盖：{exc}")
                return
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"同名文档字节读取网络失败：{exc}")
                return
            if hashlib.sha256(remote).hexdigest() != asset.sha256:
                ctx.fail_unit(uid, f"远端同名文档字节与登记资产不一致（{name}），拒绝覆盖")
                return
        else:
            if "上传响应丢失" in (ctx.error_of(uid) or ""):
                ctx.stop_unresolved(uid, "图片上传响应丢失后仍未找到可确认载体；"
                                         "不自动重发 POST，等待远端对账")
                return
            try:
                doc = ctx.client.upload_document(name, blob, mime_for_filename(name))
                doc_id = doc["id"]
            except RagFlowTransportError:
                # 写后对账：名称+字节判定（同版本同目标重试不得只按文件名判重）
                doc_id = self._reconcile_upload(ctx, name, asset.sha256)
                if doc_id is None:
                    ctx.stop_unresolved(uid, f"上传响应丢失且名称+字节对账未确认（{name}）；"
                                             "意图已留档，resume 续对账")
                    return
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"图片上传被远端拒绝：{exc}")
                return
        try:
            dataset = ctx.client.get_dataset()
            parser_config = copy.deepcopy(dataset.get("parser_config") or {})
            parser_config.setdefault("raptor", {})["use_raptor"] = False
            parser_config.setdefault("graphrag", {})["use_graphrag"] = False
            updated = ctx.client.update_document(doc_id, {"parser_config": parser_config})
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"载体配置写入响应丢失：{exc}")
            return
        except RagFlowApiError as exc:
            ctx.fail_unit(uid, f"载体配置写入被远端拒绝：{exc}")
            return
        if asset.kind == "image" and updated.get("chunk_method") != "picture":
            ctx.fail_unit(uid, f"图片载体未进入 picture 原生解析"
                               f"（chunk_method={updated.get('chunk_method')!r}）；不降级为纯文字")
            return
        ctx.update_asset(aid, carrier_document_id=doc_id)
        ctx.save()

    def _reconcile_upload(self, ctx: _RunContext, name: str, expected_sha: str) -> str | None:
        try:
            docs, _total = ctx.client.list_documents()
        except (RagFlowTransportError, RagFlowApiError):
            return None
        matches = [d for d in docs if d.get("name") == name]
        if len(matches) != 1:
            return None
        try:
            remote = ctx.client.download_document(matches[0]["id"])
        except (RagFlowTransportError, RagFlowApiError):
            return None
        if hashlib.sha256(remote).hexdigest() == expected_sha:
            return matches[0]["id"]
        return None

    def _wait_parse(self, ctx: _RunContext, unit: BundleUnit, aid: str,
                    canon: AssetRemoteState) -> None:
        """轮询原生解析。状态优先于碎片采用（OBS-C-002）：

        - ``run=FAIL``：即使残留带 image_id 的碎片也判失败（残留可能来自更早的
          解析尝试），并尽力隔离——失败不得被残留图片绕过；
        - 未完成（UNSTART/RUNNING 等）：不采用任何碎片、不改动远端内容，保持
          等待（不修改尚在解析中的载体）；
        - ``run=DONE``：有原生 image_id 才采用；有碎片但无 image_id 判失败并隔离。
        """
        uid = unit.unit_id
        doc_id = canon.carrier_document_id
        for _attempt in range(self._max_poll_attempts):
            try:
                docs, _total = ctx.client.list_documents()
                doc = next((d for d in docs if d.get("id") == doc_id), None)
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"轮询解析状态网络失败：{exc}")
                return
            run = str((doc or {}).get("run", "0"))
            if run == "FAIL":
                self._isolate_chunks_best_effort(ctx, doc_id)
                ctx.fail_unit(uid, f"图片解析失败（远端 run=FAIL）：{aid}；已尽力隔离残留碎片，"
                                   "不降级为纯文字")
                return
            if run == "DONE":
                image_chunk = next((c for c in chunks if c.get("image_id")), None)
                if image_chunk is not None:
                    ctx.update_asset(aid, image_id=image_chunk["image_id"])
                    ctx.save()
                    return
                if chunks:
                    self._isolate_chunks_best_effort(ctx, doc_id)
                    ctx.fail_unit(uid, f"解析完成但未产出原生 image_id：{aid}；已尽力隔离残留碎片，"
                                       "不降级为纯文字")
                    return
                # DONE 但碎片清单尚未可见：继续有界轮询
            else:
                if run in ("0", "UNSTART", "", "None"):
                    if doc_id not in ctx.parse_triggered:
                        try:
                            ctx.client.trigger_parse([doc_id])
                        except RagFlowTransportError as exc:
                            ctx.stop_unresolved(uid, f"解析触发响应丢失：{exc}")
                            return
                        except RagFlowApiError as exc:
                            ctx.fail_unit(uid, f"解析触发被远端拒绝：{exc}")
                            return
                        ctx.parse_triggered.add(doc_id)
                # RUNNING/未知中间态：保持等待，不采用、不改动
            time.sleep(self._poll_interval)
        ctx.stop_unresolved(uid, f"解析在限定轮询内未产出原生 image_id（{aid}）；阶段保留，"
                                 "resume 可续候，不降级为纯文字")

    def _isolate_chunks_best_effort(self, ctx: _RunContext, doc_id: str) -> bool:
        """失败路径的兜底隔离：尽力禁用本载体全部 chunk，防止 OCR 碎片混入召回。"""
        ok = True
        try:
            chunks = ctx.client.list_chunks(doc_id)
            for chunk in chunks:
                if not chunk.get("available", True):
                    continue
                ctx.client.update_chunk(doc_id, chunk["id"], {
                    "content": chunk.get("content", ""),
                    "available": False,
                    "important_keywords": chunk.get("important_keywords", []),
                })
        except (RagFlowTransportError, RagFlowApiError):
            ok = False
        ctx.evidence.append({"kind": "best_effort_isolation", "document_id": doc_id, "ok": ok})
        return ok

    def _verify_image(self, ctx: _RunContext, unit: BundleUnit, aid: str,
                      canon: AssetRemoteState) -> None:
        uid = unit.unit_id
        try:
            blob, content_type = ctx.client.read_image(canon.image_id)
        except RagFlowApiError as exc:
            ctx.fail_unit(uid, f"图片端点核验失败（缺图或不可读）：{aid} {exc}；不降级为纯文字")
            return
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"图片端点核验网络失败：{exc}")
            return
        if not blob or not (content_type.startswith("image/") or _looks_like_image(blob)):
            ctx.fail_unit(uid, f"图片端点返回空或非图片内容：{aid}"
                               f"（Content-Type={content_type!r}）；不降级为纯文字")
            return
        ctx.update_asset(aid, url=f"{ctx.target.base_url}/v1/document/image/{canon.image_id}",
                         url_verified=True)
        ctx.evidence.append({"kind": "image_verified", "asset_id": aid,
                             "image_id": canon.image_id, "bytes": len(blob),
                             "content_type": content_type})
        ctx.save()

    def _isolate_carriers(self, ctx: _RunContext, unit: BundleUnit) -> None:
        uid = unit.unit_id
        kind, host_aid = ctx.host_decision(unit)
        for aid in unit.asset_refs:
            canon = ctx.ensure_asset(aid)
            if canon.carrier_isolated:
                continue
            doc_id = canon.carrier_document_id
            keep_chunk_id: str | None = None
            if kind == "carrier" and host_aid == aid:
                try:
                    chunks = ctx.client.list_chunks(doc_id)
                except RagFlowTransportError as exc:
                    ctx.stop_unresolved(uid, f"隔离前列出载体 chunk 失败：{exc}")
                    return
                host_chunk = next((c for c in chunks if c.get("image_id") == canon.image_id), None)
                if host_chunk is None:
                    ctx.fail_unit(uid, f"载体上找不到原生图片 chunk：{aid}")
                    return
                keep_chunk_id = host_chunk["id"]
            disabled = self._disable_and_confirm(ctx, unit, doc_id, keep_chunk_id)
            if ctx.stopped or disabled is None:
                return
            if disabled:
                ok = self._confirm_isolation_by_retrieval(ctx, unit, [doc_id], disabled)
                if ctx.stopped or not ok:
                    return
            ctx.update_asset(aid, carrier_isolated=True)
            ctx.save()

    def _disable_and_confirm(self, ctx: _RunContext, unit: BundleUnit, doc_id: str,
                             keep_chunk_id: str | None) -> list[str] | None:
        uid = unit.unit_id
        try:
            chunks = ctx.client.list_chunks(doc_id)
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"隔离前列出载体 chunk 失败：{exc}")
            return None
        disabled_ids: list[str] = []
        for chunk in chunks:
            if keep_chunk_id is not None and chunk["id"] == keep_chunk_id:
                continue
            if not chunk.get("available", True):
                continue
            payload = {"content": chunk.get("content", ""), "available": False,
                       "important_keywords": chunk.get("important_keywords", [])}
            try:
                ctx.client.update_chunk(doc_id, chunk["id"], payload)
            except RagFlowTransportError:
                # 写后对账：读回已生效则采纳；确认未生效才补发一次
                current = self._read_chunk(ctx, doc_id, chunk["id"])
                if current is None:
                    ctx.stop_unresolved(uid, f"隔离写入响应丢失且读回失败：{doc_id}/{chunk['id']}")
                    return None
                if current.get("available", True) is not False:
                    try:
                        ctx.client.update_chunk(doc_id, chunk["id"], payload)
                    except RagFlowTransportError as exc:
                        ctx.stop_unresolved(uid, f"隔离补写再次歧义：{exc}")
                        return None
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"隔离写入被远端拒绝：{exc}")
                return None
            disabled_ids.append(chunk["id"])
        for _attempt in range(self._max_poll_attempts):  # 状态可见延迟：读回确认
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"隔离读回网络失败：{exc}")
                return None
            by_id = {c["id"]: c for c in chunks}
            if all(by_id.get(i, {}).get("available", True) is False for i in disabled_ids):
                return disabled_ids
            time.sleep(self._poll_interval)
        ctx.stop_unresolved(uid, f"隔离状态读回在限定轮询内未确认：{doc_id}")
        return None

    def _read_chunk(self, ctx: _RunContext, doc_id: str, chunk_id: str) -> dict | None:
        try:
            chunks = ctx.client.list_chunks(doc_id)
        except (RagFlowTransportError, RagFlowApiError):
            return None
        return next((c for c in chunks if c["id"] == chunk_id), None)

    def _confirm_isolation_by_retrieval(self, ctx: _RunContext, unit: BundleUnit,
                                        doc_ids: list[str],
                                        disabled_ids: list[str]) -> bool | None:
        uid = unit.unit_id
        for _attempt in range(self._max_poll_attempts):
            try:
                results = ctx.client.retrieve(unit.title, document_ids=doc_ids,
                                              similarity_threshold=0.0)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"隔离检索确认网络失败：{exc}")
                return None
            ids = {c.get("id") for c in results}
            ctx.evidence.append({"kind": "isolation_retrieval", "document_ids": doc_ids,
                                 "disabled": disabled_ids,
                                 "returned": sorted(x for x in ids if x)})
            if not ids & set(disabled_ids):
                return True
            time.sleep(self._poll_interval)
        ctx.fail_unit(uid, "图片载体隔离未生效：已禁用 chunk 仍出现在检索中，禁止激活主题")
        return False

    # ------------------------------------------------------------------ 主题 chunk 写入
    def _write_theme(self, ctx: _RunContext, unit: BundleUnit) -> None:
        uid = unit.unit_id
        kind, host_aid = ctx.host_decision(unit)
        verified: dict[str, str] = {}
        for aid in unit.asset_refs:
            canon = ctx.ensure_asset(aid)
            if not canon.url_verified or not canon.url:
                ctx.fail_unit(uid, f"资产 {aid} 未完成核验，禁止写主题 chunk（不降级为纯文字）")
                return
            verified[aid] = canon.url
        content, meta = build_unit_payload(unit, verified)
        sha = payload_sha256(content)
        ctx.update_unit(uid, payload_sha256=sha)
        ctx.save()  # 意图先记账：即使响应丢失，resume 可凭载荷哈希对账

        if kind == "carrier":
            canon = ctx.ensure_asset(host_aid)
            doc_id = canon.carrier_document_id
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"写入前列出载体 chunk 失败：{exc}")
                return
            host_chunk = next((c for c in chunks if c.get("image_id") == canon.image_id), None)
            if host_chunk is None:
                ctx.fail_unit(uid, f"载体上找不到原生图片 chunk：{host_aid}")
                return
            duplicate = next(
                (c for c in chunks if payload_sha256(c.get("content", "")) == sha), None)
            if duplicate is not None:  # 重复保护：同内容已存在，采用不重发
                ctx.update_unit(uid, chunk_id=duplicate["id"], document_id=doc_id)
                ctx.save()
            else:
                holder: dict = {}

                def do_write() -> None:
                    holder["id"] = host_chunk["id"]
                    ctx.client.update_chunk(doc_id, host_chunk["id"], {
                        "content": content, "available": True,
                        "important_keywords": meta["important_keywords"],
                    })

                outcome = self._issue_write_with_ambiguity_guard(ctx, unit, doc_id, sha, do_write)
                if ctx.stopped or outcome is None:
                    return
                adopted = ctx.adopted_chunk_id or holder.get("id")
                ctx.update_unit(uid, chunk_id=adopted, document_id=doc_id)
                ctx.save()
        else:
            doc_id = self._ensure_container(ctx, unit)
            if ctx.stopped or doc_id is None:
                return
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"写入前列出容器 chunk 失败：{exc}")
                return
            duplicate = next(
                (c for c in chunks if payload_sha256(c.get("content", "")) == sha), None)
            if duplicate is not None:
                ctx.update_unit(uid, chunk_id=duplicate["id"], document_id=doc_id)
                ctx.save()
            else:
                holder: dict = {}

                def do_write() -> None:
                    chunk = ctx.client.add_chunk(doc_id, content, meta["important_keywords"])
                    holder["id"] = chunk.get("id")

                outcome = self._issue_write_with_ambiguity_guard(ctx, unit, doc_id, sha, do_write)
                if ctx.stopped or outcome is None:
                    return
                adopted = ctx.adopted_chunk_id or holder.get("id")
                if not adopted:
                    adopted = next(
                        (c["id"] for c in self._safe_list_chunks(ctx, doc_id)
                         if payload_sha256(c.get("content", "")) == sha), None)
                if not adopted:
                    ctx.stop_unresolved(uid, "写入已提交但未能确定 chunk id；resume 对账")
                    return
                ctx.update_unit(uid, chunk_id=adopted, document_id=doc_id)
                ctx.save()
        ctx.update_unit(uid, status=UnitPublishStatus.READBACK)
        ctx.save()

    def _safe_list_chunks(self, ctx: _RunContext, doc_id: str) -> list[dict]:
        try:
            return ctx.client.list_chunks(doc_id)
        except (RagFlowTransportError, RagFlowApiError):
            return []

    def _issue_write_with_ambiguity_guard(self, ctx: _RunContext, unit: BundleUnit,
                                          doc_id: str, sha: str, do_write) -> str | None:
        """执行一次远端写：传输歧义 → 先内容对账（远端成功本地未记账 → 采用），
        确认未落地才补发一次；再次歧义即 UNRESOLVED 停下。"""
        uid = unit.unit_id
        ctx.adopted_chunk_id = None
        try:
            do_write()
            return "ok"
        except RagFlowApiError as exc:
            ctx.fail_unit(uid, f"主题写入被远端拒绝：{exc}")
            return None
        except RagFlowTransportError:
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except (RagFlowTransportError, RagFlowApiError) as exc:
                ctx.stop_unresolved(uid, f"主题写入响应丢失且对账读失败"
                                         f"（远端成功、本地未记账已留档）：{exc}")
                return None
            duplicate = next(
                (c for c in chunks if payload_sha256(c.get("content", "")) == sha), None)
            if duplicate is not None:
                ctx.adopted_chunk_id = duplicate["id"]
                return "adopted"
            if ctx.host_decision(unit)[0] == "container":
                ctx.stop_unresolved(uid, "文本新增响应丢失且尚未读到同哈希内容；"
                                         "不自动重发 POST，等待远端对账")
                return None
            try:
                do_write()
                return "ok"
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"补发主题写入再次歧义：{exc}")
                return None
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"补发主题写入被远端拒绝：{exc}")
                return None

    def _ensure_container(self, ctx: _RunContext, unit: BundleUnit) -> str | None:
        uid = unit.unit_id
        if ctx.container_doc_id:
            return ctx.container_doc_id
        name = container_document_name(ctx.bundle)
        try:
            docs, _total = ctx.client.list_documents()
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"容器创建前列出文档失败：{exc}")
            return None
        matches = [d for d in docs if d.get("name") == name]
        if len(matches) > 1:
            ctx.fail_unit(uid, f"同名容器文档多份（{name}），歧义拒绝写入")
            return None
        placeholder = CONTAINER_PLACEHOLDER.encode("utf-8")
        if matches:
            doc_id = matches[0]["id"]
            try:
                remote = ctx.client.download_document(doc_id)
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"容器文档字节读取失败，拒绝复用：{exc}")
                return None
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"容器文档字节读取网络失败：{exc}")
                return None
            if remote != placeholder:
                ctx.fail_unit(uid, "远端同名容器文档字节不一致，拒绝复用")
                return None
        else:
            if "容器上传响应丢失" in (ctx.error_of(uid) or ""):
                ctx.stop_unresolved(uid, "容器上传响应丢失后仍未找到可确认容器；"
                                         "不自动重发 POST，等待远端对账")
                return None
            try:
                doc = ctx.client.upload_document(name, placeholder, "text/markdown")
                doc_id = doc["id"]
            except RagFlowTransportError:
                doc_id = self._reconcile_container(ctx, name, placeholder)
                if doc_id is None:
                    ctx.stop_unresolved(uid, f"容器上传响应丢失且对账未确认（{name}）；"
                                             "resume 续对账")
                    return None
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"容器上传被远端拒绝：{exc}")
                return None
            try:
                dataset = ctx.client.get_dataset()
                parser_config = copy.deepcopy(dataset.get("parser_config") or {})
                parser_config.setdefault("raptor", {})["use_raptor"] = False
                parser_config.setdefault("graphrag", {})["use_graphrag"] = False
                ctx.client.update_document(doc_id, {"parser_config": parser_config})
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"容器配置写入响应丢失：{exc}")
                return None
            except RagFlowApiError as exc:
                ctx.fail_unit(uid, f"容器配置写入被远端拒绝：{exc}")
                return None
            # 注意：容器绝不触发解析（解析会覆盖手工 chunk）
        ctx.container_doc_id = doc_id
        return doc_id

    def _reconcile_container(self, ctx: _RunContext, name: str, placeholder: bytes) -> str | None:
        try:
            docs, _total = ctx.client.list_documents()
        except (RagFlowTransportError, RagFlowApiError):
            return None
        matches = [d for d in docs if d.get("name") == name]
        if len(matches) != 1:
            return None
        try:
            remote = ctx.client.download_document(matches[0]["id"])
        except (RagFlowTransportError, RagFlowApiError):
            return None
        return matches[0]["id"] if remote == placeholder else None

    # ------------------------------------------------------------------ 读回与激活
    def _rebuild_payload(self, ctx: _RunContext, unit: BundleUnit) -> tuple[str, dict]:
        verified: dict[str, str] = {}
        for aid in unit.asset_refs:
            canon = ctx.canonical_asset(aid)
            if canon is None or not canon.url_verified or not canon.url:
                raise PublishError(f"资产 {aid} 核验状态缺失，无法重建载荷（unit {unit.unit_id}）")
            verified[aid] = canon.url
        return build_unit_payload(unit, verified)

    def _readback_and_activate(self, ctx: _RunContext, unit: BundleUnit) -> None:
        uid = unit.unit_id
        st = ctx.unit_state(uid)
        kind, host_aid = ctx.host_decision(unit)
        doc_id, cid = st.document_id, st.chunk_id
        if not doc_id or not cid or not st.payload_sha256:
            ctx.stop_unresolved(uid, "读回缺少远端映射（应先对账再续跑）")
            return
        try:
            content, _meta = self._rebuild_payload(ctx, unit)
        except PublishError as exc:
            ctx.stop_unresolved(uid, str(exc))
            return
        if payload_sha256(content) != st.payload_sha256:
            ctx.stop_unresolved(uid, "本地载荷重建与记账哈希不一致；停下对账")
            return
        for _attempt in range(self._max_poll_attempts):  # 读回可见延迟：有限轮询
            try:
                chunks = ctx.client.list_chunks(doc_id)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"读回网络失败：{exc}")
                return
            chunk = next((c for c in chunks if c["id"] == cid), None)
            if chunk is not None and chunk.get("content") == content:
                image_ok = True
                if kind == "carrier":
                    canon = ctx.canonical_asset(host_aid)
                    image_ok = canon is not None and chunk.get("image_id") == canon.image_id
                if image_ok:
                    ctx.update_unit(uid, readback_sha256=st.payload_sha256)
                    ctx.evidence.append({"kind": "readback", "unit_id": uid,
                                         "chunk_id": cid, "sha256": st.payload_sha256,
                                         "image_id": chunk.get("image_id")})
                    break
            time.sleep(self._poll_interval)
        else:
            ctx.stop_unresolved(uid, "读回在限定轮询内与载荷不一致（可见延迟或漂移）；"
                                     "停下对账，不重写")
            return

        # 激活校验：主题 chunk 可检索，且本主题已禁用的载体碎片不在检索中
        carrier_docs = sorted({ctx.canonical_asset(aid).carrier_document_id
                               for aid in unit.asset_refs
                               if ctx.canonical_asset(aid) is not None
                               and ctx.canonical_asset(aid).carrier_document_id})
        docs = list(carrier_docs)
        if kind == "container" and doc_id not in docs:
            docs.append(doc_id)
        disabled_now: set[str] = set()
        for d in carrier_docs:
            for c in self._safe_list_chunks(ctx, d):
                if c.get("available", True) is False:
                    disabled_now.add(c["id"])
        for _attempt in range(self._max_poll_attempts):
            try:
                results = ctx.client.retrieve(unit.title, document_ids=docs,
                                              similarity_threshold=0.0)
            except RagFlowTransportError as exc:
                ctx.stop_unresolved(uid, f"激活检索校验网络失败：{exc}")
                return
            ids = [c.get("id") for c in results]
            leaked = disabled_now & {i for i in ids if i}
            if cid in ids and not leaked:
                ctx.update_unit(uid, retrievable=True, status=UnitPublishStatus.ACTIVE)
                ctx.evidence.append({"kind": "activated", "unit_id": uid,
                                     "chunk_id": cid, "retrievable_ids": ids,
                                     "documents": docs})
                ctx.save()
                return
            time.sleep(self._poll_interval)
        ctx.fail_unit(uid, "激活校验失败：主题 chunk 检索不可见或已隔离碎片仍在召回；"
                           "不记录为可检索")

    def _audit_active_unit(self, ctx: _RunContext, unit: BundleUnit) -> None:
        """resume 对账：已 ACTIVE unit 的旧映射漂移复核（只读，不重写）。"""
        uid = unit.unit_id
        st = ctx.unit_state(uid)
        kind, host_aid = ctx.host_decision(unit)
        try:
            content, _meta = self._rebuild_payload(ctx, unit)
        except PublishError as exc:
            ctx.stop_unresolved(uid, f"漂移复核无法重建载荷：{exc}")
            return
        try:
            chunks = ctx.client.list_chunks(st.document_id)
        except RagFlowTransportError as exc:
            ctx.stop_unresolved(uid, f"漂移复核读取失败：{exc}")
            return
        chunk = next((c for c in chunks if c["id"] == st.chunk_id), None)
        drifted = (chunk is None
                   or chunk.get("content") != content
                   or payload_sha256(chunk.get("content", "")) != st.payload_sha256)
        if not drifted and kind == "carrier":
            canon = ctx.canonical_asset(host_aid)
            drifted = canon is None or chunk.get("image_id") != canon.image_id
        if drifted:
            ctx.update_unit(uid, status=UnitPublishStatus.UNRESOLVED,
                            error="远端内容与本地映射不一致（漂移）；停下对账，不自动重写")
            ctx.stopped = True
            ctx.save()
            return
        ctx.evidence.append({"kind": "drift_audit", "unit_id": uid, "ok": True})


class _RunContext:
    """单次 apply/resume 的运行期上下文。

    契约（v3-R4）：远端进度可变且有赋值校验。本实现仍以整体替换方式
    写入 ``BatchState.units``，授权内容保持冻结。
    """

    def __init__(self, service: RagFlowPublishService, client: RagFlowClient,
                 state: BatchState, bundle: KnowledgeBundle,
                 asset_bytes: dict[str, bytes], *, owner: str = ""):
        self.svc = service
        self.client = client
        self.state = state
        self.target = state.target
        self.bundle = bundle
        self.asset_bytes = asset_bytes
        self.store = service._store
        self.owner = owner  # 批次锁持有者标识；非空时每次落盘前校验租约（P09）
        self.evidence: list[dict] = []
        self.container_doc_id: str | None = None
        self.parse_triggered: set[str] = set()
        self.stopped = False
        self.adopted_chunk_id: str | None = None
        self.host_owner: dict[str, str] = {}
        for u in bundle.units:
            for aid in u.asset_refs:
                self.host_owner.setdefault(aid, u.unit_id)
        self.asset_map = {a.asset_id: a for a in bundle.assets}

    # ------------------------------------------------------------------ 读
    def unit_state(self, unit_id: str) -> UnitRemoteState:
        st = self.state.units.get(unit_id)
        if st is None:
            st = UnitRemoteState(unit_id=unit_id)
            self.state.units[unit_id] = st
        return st

    def status_of(self, unit_id: str) -> UnitPublishStatus:
        st = self.state.units.get(unit_id)
        return st.status if st is not None else UnitPublishStatus.PENDING

    def error_of(self, unit_id: str) -> str | None:
        st = self.state.units.get(unit_id)
        return st.error if st is not None else None

    def canonical_asset(self, asset_id: str) -> AssetRemoteState | None:
        owner = self.host_owner.get(asset_id)
        if owner is not None:
            st = self.state.units.get(owner)
            if st is not None and asset_id in st.assets:
                return st.assets[asset_id]
        for st in self.state.units.values():
            if asset_id in st.assets:
                return st.assets[asset_id]
        return None

    def host_decision(self, unit: BundleUnit) -> tuple[str, str | None]:
        owned = [aid for aid in unit.asset_refs if self.host_owner.get(aid) == unit.unit_id]
        if owned:
            return "carrier", owned[0]
        return "container", None

    # ------------------------------------------------------------------ 写（整体替换）
    def update_unit(self, unit_id: str, **fields) -> UnitRemoteState:
        current = self.unit_state(unit_id)
        updated = current.model_copy(update=fields)
        self.state.units[unit_id] = updated
        return updated

    def ensure_asset(self, asset_id: str) -> AssetRemoteState:
        existing = self.canonical_asset(asset_id)
        if existing is not None:
            return existing
        fresh = AssetRemoteState(asset_id=asset_id)
        owner = self.host_owner.get(asset_id)
        self.set_asset(owner, fresh)
        return fresh

    def set_asset(self, unit_id: str, asset_state: AssetRemoteState) -> None:
        current = self.unit_state(unit_id)
        assets = dict(current.assets)
        assets[asset_state.asset_id] = asset_state
        self.state.units[unit_id] = current.model_copy(update={"assets": assets})

    def update_asset(self, asset_id: str, **fields) -> AssetRemoteState:
        current = self.ensure_asset(asset_id)
        updated = current.model_copy(update=fields)
        self.set_asset(self.host_owner.get(asset_id), updated)
        return updated

    # ------------------------------------------------------------------ 记账
    def save(self) -> None:
        # 租约守卫（P09）：锁被接管/释放/过期后，旧 owner 禁止一切落盘——
        # 不只延长 TTL；受控停止，由新 owner 经既有 resume 接管续跑。
        if self.owner and not self.store.assert_lock_owner(self.state.batch_id, self.owner):
            raise PublishLockError(
                f"批次租约已失效（被接管/释放/过期）：{self.state.batch_id}；"
                "旧持有者停止写入，本次不产生任何磁盘变更")
        # CAS 冲突说明当前进度已陈旧；禁止把陈旧映射合并覆盖新进度。
        # 让调用方停止，之后 resume 从持久层重读并对账远端。
        self.store.save(self.state, self.state.revision)

    def fail_unit(self, unit_id: str, message: str) -> None:
        self.update_unit(unit_id, status=UnitPublishStatus.FAILED, error=message)
        self.save()

    def stop_unresolved(self, unit_id: str, message: str) -> None:
        self.update_unit(unit_id, status=UnitPublishStatus.UNRESOLVED, error=message)
        self.stopped = True
        self.save()


__all__ = ["RagFlowPublishService", "AssetContentResolver", "FileBatchStore"]
