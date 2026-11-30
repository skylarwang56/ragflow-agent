"""PublicationGate 的 M 接线实现：按**当前库**核验发布资格（内容纪律）。

契约分层（knowledge/contracts.py v3 §4）：``verify_apply_inputs`` 只核内容哈希
一致性；本模块按"当前状态"完成发布资格核验。

**本机单人边界（用户 2026-10-30 决定，M.md §R5）**：本轮不建设多用户权限体系，
不做执行人身份/角色/可见性校验（后续 workflow 封装时再议）；``operator`` 参数
仅保留契约签名与审计语义。保留的核验全部属于**内容与资料边界**：

- 批准有效性：每个对象版本当前 ``review_state == APPROVED``，且现行批准记录的
  ``content_hash`` 与 bundle.approvals 证据快照的 ``record_hash`` 一致——批准后
  发生修订/重审（记录变化或状态回退）即失效，旧快照不能续用；
- 本机真实资料拒外发：来源资料 ``data_mode == authorized_real_local`` 一律拒绝
  （processing_boundary=local_only）；来源任务/文档不可解析 → 默认拒绝。

本实现只读库，无网络副作用；由 M 在 CLI/接线时构造注入。
"""
from __future__ import annotations

from ..errors import PermissionDeniedError, VersionNotApprovedError
from ..hashing import canonical_hash, object_content_payload
from ..knowledge.contracts import KnowledgeBundle
from ..models.enums import ObjectType, ReviewState
from .workbench import _base_relations_verified


def version_content_verified(store, object_id: str, version: int) -> bool:
    """逐版本"当前内容 == 已保存/获批内容"判据（OBS-M-024，发布链收敛复用）。

    流程对象复用 workbench 共用完整性判据（position 主判据 + 持久化插入序
    存量兼容，同一已保存哈希为唯一事实）——不复制第三套排序规则；非流程对象
    同式重算正文 + 图片登记哈希。哈希缺失、对象缺失或重算不符 → False。
    只读，无网络副作用。"""
    saved = store.get_object_hash(object_id, version)
    if not saved:
        return False
    base = store.get_object(object_id, version)
    if base is None:
        return False
    if base.otype != ObjectType.PROCESS:
        payload = object_content_payload(base, store.asset_hash_map(base.image_refs))
        return saved == canonical_hash(payload)
    return _base_relations_verified(
        store, object_id, version,
        store.get_flow_relations(object_id, version))


class StorePublicationGate:
    """契约 ``PublicationGate`` 的 Store 实现（M 接线层所有；本机单人模式）。"""

    def __init__(self, store, registry=None):
        # registry 参数保留以兼容既有接线调用；本轮单人模式不用于校验。
        self._store = store

    def verify_publishable(self, bundle: KnowledgeBundle, operator: str) -> None:
        self._reject_local_only_materials(bundle)
        self._check_current_approvals(bundle)
        self._check_current_content(bundle)

    # ---------------------------------------------------------------- 内部

    def _check_current_approvals(self, bundle: KnowledgeBundle) -> None:
        evidence = {a.object_id: a for a in bundle.approvals}
        object_ids = sorted({r.object_id for u in bundle.units for r in u.object_refs})
        current_records = {}
        if object_ids:
            for rec in self._store.approvals_for(object_ids):
                current_records[rec.object_id] = rec

        for unit in bundle.units:
            for ref in unit.object_refs:
                obj = self._store.get_object(ref.object_id, ref.version)
                if obj is None:
                    # 主体不可解析 → 拒绝（AGENTS.md §11.1：不存在放行分支）
                    raise PermissionDeniedError(
                        f"对象 {ref.object_id} v{ref.version} 在当前库不可解析，默认拒绝")
                if obj.review_state != ReviewState.APPROVED:
                    raise VersionNotApprovedError(
                        f"对象 {ref.object_id} v{ref.version} 当前审核状态为 "
                        f"{obj.review_state.value}，不满足发布条件")
                record = current_records.get(ref.object_id)
                if record is None or record.version != ref.version:
                    raise VersionNotApprovedError(
                        f"对象 {ref.object_id} v{ref.version} 无现行批准记录")
                if self._store.get_object_hash(
                        ref.object_id, ref.version) != record.content_hash:
                    # OBS-M-024 补充：保存哈希与批准记录内容哈希绑定——批准后
                    # 内容与保存哈希被同步改写时，内容判据与证据快照核验各自
                    # 自洽（都发现不了），绑定核验在此拒绝；旧批准不再覆盖
                    # 现内容，须重新检查并重新授权。
                    raise VersionNotApprovedError(
                        f"对象 {ref.object_id} v{ref.version} 的当前保存哈希与批准"
                        "记录内容哈希不一致（批准后内容与保存哈希被同步改写，旧批准"
                        "不再覆盖现内容），须重新检查并重新授权")
                snapshot = evidence.get(ref.object_id)
                if snapshot is None or snapshot.record_hash != record.content_hash:
                    raise VersionNotApprovedError(
                        f"对象 {ref.object_id} v{ref.version} 的批准证据快照与现行批准记录"
                        "不一致（批准后内容已修订或快照被改动），须重新检查并重新授权")

    def _check_current_content(self, bundle: KnowledgeBundle) -> None:
        """OBS-M-024：逐版本核验"当前内容仍是获批内容"——当前持久化正文、图片
        登记哈希及流程关系重算后与该版本已保存哈希比对（判据见
        version_content_verified）。关系缺失/内容漂移（如共享步骤被删关系而
        另一流程仍引用、绕过修订流程直改行）在此拒绝，零网络写入；给出受控
        修复路径（核查数据完整性或经修订流程重建后重新批准）。"""
        seen: set[tuple[str, int]] = set()
        for unit in bundle.units:
            for ref in unit.object_refs:
                key = (ref.object_id, ref.version)
                if key in seen:
                    continue
                seen.add(key)
                if not version_content_verified(self._store, *key):
                    raise PermissionDeniedError(
                        f"对象 {ref.object_id} v{ref.version} 当前内容与已保存/获批"
                        "内容不一致（流程关系缺失或内容漂移），拒绝发布；"
                        "请核查数据完整性，或经修订流程重建并重新批准后再发布")

    def _reject_local_only_materials(self, bundle: KnowledgeBundle) -> None:
        """已授权本机真实资料仅限本机测试，拒绝外发（AGENTS.md §12；先于任何网络）。

        判定：bundle.task_id → task.document_ids → 文档 parse_payload.provenance.
        data_mode。任一文档 data_mode == "authorized_real_local" 即拒绝；来源任务/
        文档不可解析 → 默认拒绝（不存在放行分支）。缺 provenance 的 legacy 资料
        为既有演示通道（构造上即虚构），不误伤；仅明确声明的本机真实资料拒外发。
        """
        task = self._store.get_task(bundle.task_id) if bundle.task_id else None
        if task is None or not task.document_ids:
            raise PermissionDeniedError(
                f"无法解析 bundle {bundle.task_id!r} 的来源资料清单，默认拒绝外发")
        for doc_id in task.document_ids:
            doc = self._store.get_document(doc_id)
            if doc is None:
                raise PermissionDeniedError(
                    f"来源资料 {doc_id} 不可解析，默认拒绝外发")
            mode = ((doc.parse_payload or {}).get("provenance") or {}).get(
                "data_mode", "legacy")
            if mode == "authorized_real_local":
                raise PermissionDeniedError(
                    f"资料 {doc.filename}（{doc_id}）为已授权本机真实资料"
                    "（data_mode=authorized_real_local，processing_boundary=local_only），"
                    "仅限本机测试，拒绝发布到外部知识库")
