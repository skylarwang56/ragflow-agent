"""M 集成接线层：发布薄入口与共享组装（本包仅 M 可写）。

职责（M.md §2/§10）：
- ``assemble_compile_inputs``：任务 scope 闭包 → CompileInputs（来源排序、批准
  记录、资产相对化、源哈希）——编译入口 `contracts.compile_bundle` 的标准喂入；
- ``build_publish_dispatch``：双布局发布组合层（PublishDispatch + StorePublicationGate）
  组装——plan/apply/resume/check 唯一装配与执行入口（OBS-M-005 复审：双根
  冲突保护在 dispatch.apply 统一生效；transport 可注入，测试用 Mock，生产
  为真实 HTTP）；
- CLI ``brflow publish`` 子命令实现（plan/apply/resume/check）：plan 展示全部动作/
  目标/对象版本并落盘计划文件；apply 必须显式 ``--grant`` + 复述 batch_id 确认
  （AGENTS.md §6 批次明确批准），契约层 verify_apply_inputs 与 gate 仍在服务内
  强制执行；凭据只从 --key-file/环境变量读取，绝不回显。

本模块不含对象规则（规则在 knowledge/contracts + compiler）与权限矩阵
（在 auth/review + gate），只做组装与 IO。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from brflow.auth.service import IdentityRegistry, load_identities
from brflow.errors import BrflowError
from brflow.export.source_order import order_objects
from brflow.hashing import canonical_hash
from brflow.integration.publish_dispatch import SINGLE_DOC_STORE_SUBDIR, build_dispatch_services
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchAuthorization,
    CompileInputs,
    ConsistencyStatus,
    KnowledgeBundle,
    PublishPlan,
    PublishTarget,
    compile_bundle,
)
from brflow.review.consistency import build_asset_check_evidence
from brflow.review.publish_gate import StorePublicationGate, version_content_verified

DEFAULT_BATCHES_SUBDIR = "publish_batches"


def derive_asset_consistency(store, task_id: str, assets: list,
                             objects: list) -> dict:
    """检查阶段真实状态 → ``CompileInputs.asset_consistency``（M 阶段2接线）。

    复用 B 的证据构建器（``build_asset_check_evidence``，与对照检查视图同一
    状态语义）：从任务当前 understandings/findings 组装每张配图的记录，键域
    收敛到发布输入的资产集合（compiler 拒绝未登记键）；仅收录非 unchecked
    状态——缺省即 unchecked，与 BundleAsset/警示渲染取值口径一致。

    处置记录不进状态字典（OBS-M-023 订正口径）：``CheckDisposition`` 绑定处置
    时点的检查状态与依据哈希，有效性由读取侧 basis 比对判定并在对照检查视图
    呈现——处置不改变状态值（状态不洗白），本字典如实携带检查记录的现状。

    发布侧不按操作者过滤资产可见性：受控单人发布域内，进入发布输入的资产
    即操作者权威范围（对象批准与访问标签一致性由编译层强制）；避免在发布
    路径复制 Web 视图的 ACL 口径造成警示欠报。

    只读（store 读取 + 纯函数），无网络、无落库副作用。
    """
    if not assets:
        return {}
    records = build_asset_check_evidence(
        task_id, store.understandings_for_task(task_id),
        store.findings_for_task(task_id), list(assets), list(objects))
    wanted = {a.asset_id for a in assets}
    out: dict[str, ConsistencyStatus] = {}
    for rec in records:
        if (rec.asset_id in wanted
                and rec.status is not ConsistencyStatus.UNCHECKED):
            out[rec.asset_id] = rec.status
    return out


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_registry(settings) -> IdentityRegistry:
    return load_identities(settings.identities_file)


def default_batches_dir(settings) -> Path:
    return Path(settings.data_root) / DEFAULT_BATCHES_SUBDIR


def source_sha256_of_documents(store, doc_ids: list[str]) -> str:
    """多资料源哈希：doc_id+payload_sha256 的规范哈希（确定性，组装时传入 bundle）。"""
    parts = []
    for doc_id in doc_ids:
        doc = store.get_document(doc_id)
        if doc is None:
            raise BrflowError(f"来源资料不可解析：{doc_id}")
        parts.append({"doc_id": doc_id, "payload_sha256": doc.payload_sha256})
    return canonical_hash(parts)


def assemble_compile_inputs(store, settings, task_id: str, *, actor: str,
                            require_approvals: bool = True) -> CompileInputs:
    """任务 scope 闭包 → CompileInputs（单元顺序=来源顺序，M.md §R2 接线约定）。

    ``require_approvals``（M 2026-11-06 统一 MD 免批准交付通道；默认 True=
    发布语义，既有调用方行为不变）：False 时输入标记交付语义，compiler 跳过
    批准双查并输出 approval_coverage="partial" 的 bundle——该 bundle 被
    verify_apply_inputs 拒绝进入发布，仅用于免批准下载交付。
    """
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    scope_versions: dict[str, int] = (task.scope or {}).get("object_versions") or {}
    if not scope_versions:
        raise BrflowError(f"任务 {task_id} 无待处理对象，先执行处理任务。")

    objects = []
    missing = [f"{oid} v{ver}" for oid, ver in scope_versions.items()
               if store.get_object(oid, ver) is None]
    if missing:
        # scope 缺失对象不得静默跳过（AGENTS.md §11.1 同源纪律）：指名并阻断，
        # 由人工核查数据完整性；绝不产出部分对象的发布物。
        raise BrflowError(
            f"任务 {task_id} 的 scope 存在缺失对象：{', '.join(missing)}；"
            "拒绝组装发布输入，请先核查数据完整性。")
    for oid, ver in scope_versions.items():
        objects.append(store.get_object(oid, ver))
    # OBS-M-024：组装层逐版本核验"当前内容 == 已保存/获批内容"（与执行闸门
    # 同一判据，复用 workbench 共用完整性判据含存量插入序兼容）——共享步骤
    # 关系缺失或同版本内容漂移在此指名拒绝，不产出残缺/漂移内容的发布输入。
    drifted = [f"{oid} v{ver}" for oid, ver in scope_versions.items()
               if not version_content_verified(store, oid, ver)]
    if drifted:
        raise BrflowError(
            f"任务 {task_id} 存在内容与已保存/获批内容不一致的对象"
            f"（流程关系缺失或内容漂移）：{', '.join(drifted)}；"
            "拒绝组装发布输入，请核查数据完整性，或经修订流程重建并重新批准后再发布。")
    objects, _unordered = order_objects(objects)  # 来源定位升序；无定位者稳定排后

    flow_relations = []
    for flow_id, flow_ver in ((task.scope or {}).get("relations") or {}).items():
        flow_relations.extend(store.get_flow_relations(flow_id, flow_ver))

    approvals: list[ApprovalRef] = []
    approval_hash_mismatch: list[str] = []
    for oid, ver in scope_versions.items():
        approved_hash = None
        for rec in store.approvals_for([oid]):
            if rec.version == ver and rec.decision.value == "approved":
                approved_hash = rec.content_hash
                approvals.append(ApprovalRef(
                    object_id=oid, version=ver, record_hash=rec.content_hash,
                    decided_by=rec.reviewer, decided_at=rec.decided_at))
        # OBS-M-024 补充：保存哈希与批准记录内容哈希绑定核验（与执行闸门同一
        # 事实）——批准后内容与保存哈希被同步改写、旧批准记录保留时，内容判据
        # 与证据快照核验各自自洽，绑定核验在此指名拒绝；无批准记录的对象不在此
        # 扩大拒绝面（仍由执行闸门按现行批准核验）。
        if approved_hash is not None and approved_hash != store.get_object_hash(
                oid, ver):
            approval_hash_mismatch.append(f"{oid} v{ver}")
    if approval_hash_mismatch:
        raise BrflowError(
            f"任务 {task_id} 存在当前保存哈希与批准记录内容哈希不一致的对象："
            f"{', '.join(approval_hash_mismatch)}；拒绝组装发布输入，"
            "请经修订流程重建并重新批准后再发布。")

    asset_ids = sorted({ref for o in objects for ref in o.image_refs})
    assets = [a for a in (store.get_asset(aid) for aid in asset_ids) if a is not None]

    return CompileInputs(
        task_id=task_id,
        actor=actor,
        objects=objects,
        flow_relations=flow_relations,
        assets=assets,
        assets_root=str(settings.assets_dir),
        asset_consistency=derive_asset_consistency(store, task_id, assets,
                                                   objects),
        approvals=approvals,
        require_approvals=require_approvals,
        unit_overrides=[],
        max_unit_chars=20000,
        source_sha256=source_sha256_of_documents(store, list(task.document_ids)),
    )


def derive_bundle(store, settings, task_id: str, *, actor: str) -> KnowledgeBundle:
    """确定性编译（纯函数委托）：同任务同 scope 重 deriv 业务哈希一致。"""
    return compile_bundle(assemble_compile_inputs(store, settings, task_id, actor=actor))


def transport_factory():
    """网络传输工厂（测试 monkeypatch 此函数注入 MockTransport；生产返回 None=真实 HTTP）。"""
    return None


def build_publish_dispatch(store, settings, registry, *, batches_dir: Path | None = None,
                           transport=None, include_single: bool = True,
                           http_timeout: float = 30.0, poll_interval: float = 2.0,
                           max_poll_attempts: int = 15, remote_check_credentials=None):
    """组装双布局发布组合：（PublishDispatch, StorePublicationGate）。

    存储根分离即布局归属（OBS-C-009 M 侧，integration/publish_dispatch.py）：
    旧布局根 = ``batches_dir``（**不变**——既有批次/旧 CLI 行为零迁移兼容）；
    单文档根 = ``batches_dir/single_document_v1``。两服务共用同一资产 resolver
    （settings.assets_dir 受控根）与 transport（测试注入 Mock，生产真实 HTTP）。
    ``remote_check_credentials``：单文档 check 远端核对的只读凭据（不提供时
    远端一致性如实未确认）。默认网页发布路径接入仍待 OBS-C-009/010/011 组合
    验证收口（M.md §13.2）。
    """
    bdir = Path(batches_dir) if batches_dir else default_batches_dir(settings)
    assets_root = Path(settings.assets_dir)

    def _resolver(asset):
        return (assets_root / asset.rel_path).read_bytes()

    tr = transport if transport is not None else transport_factory()
    dispatch = build_dispatch_services(
        legacy_dir=bdir, single_dir=bdir / SINGLE_DOC_STORE_SUBDIR,
        transport=tr, assets_resolver=_resolver, include_single=include_single,
        http_timeout=http_timeout, poll_interval=poll_interval,
        max_poll_attempts=max_poll_attempts,
        remote_check_credentials=remote_check_credentials)
    gate = StorePublicationGate(store, registry)
    return dispatch, gate


# ------------------------------------------------------------------------- CLI


class KeyFileCredentials:
    """凭据只读一次：--key-file 首行或 BRFLOW_RAGFLOW_API_KEY；绝不回显。"""

    def __init__(self, key_file: Path | None = None):
        key = ""
        if key_file is not None:
            if not Path(key_file).is_file():
                raise BrflowError(f"密钥文件不存在：{key_file}")
            # OBS-M-025：空文件/仅空白时安全取得首行（splitlines 可能为空），
            # 落入既有环境变量回退与缺凭据中文报错，不抛 IndexError 裸异常。
            lines = Path(key_file).read_text(encoding="utf-8").strip().splitlines()
            key = lines[0].strip() if lines else ""
        if not key:
            import os
            key = os.environ.get("BRFLOW_RAGFLOW_API_KEY", "").strip()
        if not key:
            raise BrflowError("未提供发布凭据：--key-file 或环境变量 BRFLOW_RAGFLOW_API_KEY。")
        self._key = key

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}


def _plan_path(batches_dir: Path, batch_id: str) -> Path:
    return Path(batches_dir) / f"plan-{batch_id}.json"


def cmd_publish_plan(store, settings, registry, args) -> int:
    """plan：编译 → 生成计划 → 打印审查视图（目标/对象版本/动作）并落盘。

    经发布组合层装配执行（OBS-M-005 复审：plan/apply 与 resume/check 同一
    入口，不再直连旧栈）；``dispatch.plan`` 默认布局=旧布局，既有行为不变。
    """
    bundle = derive_bundle(store, settings, args.task, actor=args.as_user)
    target = PublishTarget(base_url=args.base_url, dataset_id=args.dataset)
    svc, gate = build_publish_dispatch(store, settings, registry,
                                       batches_dir=args.batches_dir)
    plan = svc.plan(bundle, target, args.as_user)

    units_view = [{"unit_id": u.unit_id, "title": u.title,
                   "objects": [f"{r.object_id} v{r.version}" for r in u.object_refs],
                   "assets": len(u.asset_refs)} for u in bundle.units]
    view = {"batch_id": plan.batch_id,
            "target": {"base_url": target.base_url, "dataset_id": target.dataset_id},
            "bundle_business_sha256": plan.bundle_business_sha256,
            "operator": plan.operator, "created_at": plan.created_at,
            "warnings": plan.warnings, "units": units_view,
            "actions": [a.model_dump() for a in plan.actions]}
    out = Path(args.batches_dir) if args.batches_dir else default_batches_dir(settings)
    out.mkdir(parents=True, exist_ok=True)
    path = _plan_path(out, plan.batch_id)
    path.write_text(json.dumps({"plan": plan.model_dump(mode="json"),
                                "units_view": units_view},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(view, ensure_ascii=False, indent=2))
    print(f"计划已保存：{path}")
    print("发布前须审阅以上目标与对象版本；apply 需 --grant 并复述 batch_id 确认。")
    return 0


def _load_saved_plan(batches_dir: Path, batch_id: str) -> PublishPlan:
    path = _plan_path(batches_dir, batch_id)
    if not path.is_file():
        raise BrflowError(f"未找到计划文件：{path}（先运行 publish plan）")
    data = json.loads(path.read_text(encoding="utf-8"))
    return PublishPlan.model_validate(data["plan"])


def cmd_publish_apply(store, settings, registry, args) -> int:
    """apply：加载已保存计划 → 显式批次批准（--grant + 复述 batch_id）→ 服务内
    verify_apply_inputs + gate 全部强制通过后才允许网络写入。

    经发布组合层执行（OBS-M-005 复审）：双根同批次冲突保护（先于任何服务
    调用拒绝、零写入）在 dispatch.apply 统一生效，CLI 不另行复制检查。
    """
    if not args.grant:
        raise BrflowError("apply 需要显式批次批准：加 --grant 并复述 batch_id 确认。")
    if not args.yes and input(f"复述 batch_id 以确认发布批次：{args.batch_id}\n> ").strip() != args.batch_id:
        print("batch_id 不一致，未执行。")
        return 2
    batches_dir = Path(args.batches_dir) if args.batches_dir else default_batches_dir(settings)
    plan = _load_saved_plan(batches_dir, args.batch_id)
    if not getattr(args, "task", None):
        raise BrflowError("apply 需要 --task：从任务 scope 重建执行副本与计划做哈希比对。")
    bundle = derive_bundle(store, settings, args.task, actor=plan.operator)
    authorization = BatchAuthorization(
        batch_id=plan.batch_id,
        bundle_business_sha256=plan.bundle_business_sha256,
        target_fingerprint=plan.target.fingerprint,
        granted_by=args.as_user, granted_at=_utc(),
        note=args.grant_note or "")
    svc, gate = build_publish_dispatch(store, settings, registry,
                                       batches_dir=batches_dir)
    creds = KeyFileCredentials(args.key_file)
    result = svc.apply(plan, authorization, bundle, creds, gate)
    print(json.dumps({"batch_id": result.batch_id, "finished": result.finished,
                      "errors": result.errors,
                      "units": {uid: {"status": st.status.value,
                                      "chunk_id": st.chunk_id,
                                      "readback_ok": st.readback_sha256 == st.payload_sha256,
                                      "retrievable": st.retrievable}
                               for uid, st in result.units.items()}},
                     ensure_ascii=False, indent=2))
    return 0 if result.finished and not result.errors else 1


def cmd_publish_resume(store, settings, registry, args) -> int:
    # 经布局分流（OBS-C-009 M 侧）：旧批次仍在旧根照常续跑；单文档批次路由到
    # single_document_v1 通道；均无记录时报"无法确定布局归属"。
    batches_dir = Path(args.batches_dir) if args.batches_dir else default_batches_dir(settings)
    dispatch, gate = build_publish_dispatch(store, settings, registry, batches_dir=batches_dir)
    creds = KeyFileCredentials(args.key_file)
    result = dispatch.resume(args.batch_id, creds, gate)
    print(json.dumps({"batch_id": result.batch_id, "finished": result.finished,
                      "resumed_from": result.resumed_from, "errors": result.errors,
                      "units": {uid: st.status.value for uid, st in result.units.items()}},
                     ensure_ascii=False, indent=2))
    return 0 if result.finished and not result.errors else 1


def cmd_publish_check(store, settings, registry, args) -> int:
    batches_dir = Path(args.batches_dir) if args.batches_dir else default_batches_dir(settings)
    # 凭据先建（OBS-C-009 M 裁定项接线）：单文档 check 的远端核对用它构造只读
    # 客户端；不回显。旧布局 check 无需凭据，传值无副作用。
    creds = KeyFileCredentials(args.key_file) if (args.key_file
             or os.environ.get("BRFLOW_RAGFLOW_API_KEY")) else None
    dispatch, _gate = build_publish_dispatch(store, settings, registry,
                                             batches_dir=batches_dir,
                                             remote_check_credentials=creds)
    check = dispatch.check(args.batch_id)
    print(json.dumps(check.model_dump(), ensure_ascii=False, indent=2))
    return 0
