"""M 组合层：发布服务按远端布局分流（OBS-C-009 M 侧；integration 包仅 M 可写）。

路由依据与边界（M.md §13.2，2026-11-03）：
- ``PublishPlan.layout`` 是 plan/apply 的唯一路由依据；未知布局明确拒绝；
- ``BatchState`` 刻意不含 layout（契约冻结，OBS-C-008 同原则）：resume/check
  只有 batch_id，归属由**存储根分离**解析——旧布局批次在既有 batches_dir 根
  （旧批次零迁移兼容），单文档批次在 ``single_document_v1`` 子目录；同一
  batch_id 只会存在于一个根；
- 布局持久化事实（已确认）：CLI plan 落盘的 ``plan-{batch_id}.json`` 含完整
  layout；单文档 resume 自足重建时硬编码自身布局（publish/single_doc.py），
  不依赖本层；
- 单文档服务的冻结接口 ``check(batch_id)`` 已由 C 交付（本地记账核对 + 经
  ``remote_check_client_factory`` 的可选远端核对）；该工厂是 C 标注的 M 接线
  裁定项——本层经 ``remote_check_credentials`` 提供只读核对凭据，未提供时
  远端一致性如实返回未确认（None），不据此宣称一致；
- 本层不做对象规则/权限判断（规则在 knowledge/contracts + publish gate），
  只做路由与组装；Mock 组合验证不宣称为真实 RAGFlow 验证。
"""
from __future__ import annotations

from brflow.errors import BrflowError
from brflow.knowledge.contracts import (
    REMOTE_LAYOUT_LEGACY,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    BatchCheck,
    KnowledgeBundle,
    PublishPlan,
    PublishTarget,
)
from brflow.publish import FileBatchStore, RagFlowPublishService
from brflow.publish.single_doc import SingleDocumentPublishService

SINGLE_DOC_STORE_SUBDIR = "single_document_v1"

_ROUTE_LEGACY = "legacy"
_ROUTE_SINGLE = "single"
_ROUTE_UNKNOWN = "unknown"
_ROUTE_CONFLICT = "conflict"


class PublishDispatch:
    """按布局把 plan/apply/resume/check 路由到对应发布服务（M 组合层）。

    服务与存储由调用方（``build_publish_dispatch``）装配传入；本类不构造
    网络客户端、不落盘，仅路由。
    """

    def __init__(self, *, legacy_service, legacy_store,
                 single_service=None, single_store=None):
        self._legacy = legacy_service
        self._legacy_store = legacy_store
        self._single = single_service
        self._single_store = single_store

    # ------------------------------------------------------ plan/apply：按 layout
    def plan(self, bundle: KnowledgeBundle, target: PublishTarget, operator: str, *,
             layout: str = REMOTE_LAYOUT_LEGACY) -> PublishPlan:
        if layout == REMOTE_LAYOUT_LEGACY:
            return self._legacy.plan(bundle, target, operator)
        if layout == REMOTE_LAYOUT_SINGLE_DOCUMENT:
            self._require_single()
            return self._single.plan(bundle, target, operator)
        raise BrflowError(f"未知发布布局：{layout!r}；拒绝生成计划")

    def apply(self, plan: PublishPlan, authorization, bundle: KnowledgeBundle,
              credentials, gate):
        layout = getattr(plan, "layout", REMOTE_LAYOUT_LEGACY)
        if layout == REMOTE_LAYOUT_LEGACY:
            other_label, other = "单文档根", self._single_store
            service = self._legacy
        elif layout == REMOTE_LAYOUT_SINGLE_DOCUMENT:
            self._require_single()
            other_label, other = "旧布局根", self._legacy_store
            service = self._single
        else:
            raise BrflowError(f"计划 layout={layout!r} 不可路由（未知布局）；拒绝发布")
        # OBS-M-005：另一根已有同批次 → 拒绝创建第二份归属（先于任何服务调用）。
        if other is not None and other.load(plan.batch_id) is not None:
            raise BrflowError(
                f"批次 {plan.batch_id} 在{other_label}已存在记录：拒绝创建第二份归属"
                "（双根同批次）。本次 apply 未调用任何服务、未写入任何记账；"
                "请人工核查处置后重试。")
        return service.apply(plan, authorization, bundle, credentials, gate)

    # ---------------------------------------------------- resume/check：按存储归属
    def _locate(self, batch_id: str) -> str:
        """归属解析（OBS-M-005）：双根同批次 = 归属冲突，绝不静默择一。"""
        in_legacy = self._legacy_store.load(batch_id) is not None
        in_single = (self._single_store is not None
                     and self._single_store.load(batch_id) is not None)
        if in_legacy and in_single:
            return _ROUTE_CONFLICT
        if in_legacy:
            return _ROUTE_LEGACY
        if in_single:
            return _ROUTE_SINGLE
        return _ROUTE_UNKNOWN

    def _reject_conflict(self, batch_id: str, action: str) -> None:
        raise BrflowError(
            f"批次 {batch_id} 同时存在于旧布局根与单文档根：归属冲突，拒绝{action}。"
            "未调用任何服务、未推进任何记账；请人工核查处置双根记录后重试。")

    def resume(self, batch_id: str, credentials, gate):
        route = self._locate(batch_id)
        if route == _ROUTE_CONFLICT:
            self._reject_conflict(batch_id, "续跑")
        if route == _ROUTE_LEGACY:
            return self._legacy.resume(batch_id, credentials, gate)
        if route == _ROUTE_SINGLE:
            self._require_single()
            return self._single.resume(batch_id, credentials, gate)
        raise BrflowError(f"批次不存在或无法确定布局归属：{batch_id}"
                          "（旧布局根与单文档根均无该批次记录）")

    def check(self, batch_id: str) -> BatchCheck:
        route = self._locate(batch_id)
        if route == _ROUTE_UNKNOWN:
            return BatchCheck(batch_id=batch_id, exists=False)
        if route == _ROUTE_CONFLICT:
            self._reject_conflict(batch_id, "核对")
        if route == _ROUTE_SINGLE:
            if getattr(self._single, "check", None) is None:
                # 防御护栏（当前单文档服务已交付 check；若回归缺失则诚实暴露，
                # 不做假成功占位）。
                raise BrflowError(
                    f"批次 {batch_id} 属单文档布局（single_document_v1）；其服务当前"
                    "未提供冻结接口 check(batch_id)（OBS-C-009 回归）。不做假成功占位。")
            return self._single.check(batch_id)
        return self._legacy.check(batch_id)

    def _require_single(self) -> None:
        if self._single is None or self._single_store is None:
            raise BrflowError("单文档发布通道（single_document_v1）未装配；"
                              "本组合仅启用旧布局通道。")


def build_dispatch_services(*, legacy_dir, single_dir, transport=None,
                            assets_resolver=None, include_single: bool = True,
                            http_timeout: float = 30.0, poll_interval: float = 2.0,
                            max_poll_attempts: int = 15,
                            remote_check_credentials=None) -> PublishDispatch:
    """按存储根分离装配双布局组合（目录由调用方决定；默认布局路由见 plan）。

    ``remote_check_credentials``：单文档 check 远端核对的只读凭据（OBS-C-009
    M 接线裁定项的注入点）。未提供 → 单文档 check 只做本地核对，远端一致性
    如实未确认（None）。
    """
    legacy_store = FileBatchStore(legacy_dir)
    legacy = RagFlowPublishService(
        legacy_store, http_timeout=http_timeout, transport=transport,
        poll_interval=poll_interval, max_poll_attempts=max_poll_attempts,
        asset_resolver=assets_resolver)
    single_store = None
    single = None
    if include_single:
        single_store = FileBatchStore(single_dir)
        factory = None
        if remote_check_credentials is not None:
            def factory(target):
                # 只读核对客户端：与发布客户端同传输（测试 Mock/生产真实 HTTP），
                # 凭据独立注入，不落盘、不回显。
                from brflow.adapters.ragflow import RagFlowClient
                return RagFlowClient(target.base_url, remote_check_credentials,
                                     dataset_id=target.dataset_id,
                                     timeout=http_timeout, transport=transport)
        single = SingleDocumentPublishService(
            single_store, http_timeout=http_timeout, transport=transport,
            poll_interval=poll_interval, max_poll_attempts=max_poll_attempts,
            asset_resolver=assets_resolver, remote_check_client_factory=factory)
    return PublishDispatch(legacy_service=legacy, legacy_store=legacy_store,
                           single_service=single,
                           single_store=single_store)
