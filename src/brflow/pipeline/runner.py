"""Pipeline Runner：run/resume 二合一、项级检查点、模拟链路、同事务落库。

纪律（AGENTS.md §5 / 计划 Task 11 + 评审三约束）：
- 阶段序列 parse → vision → text → checks；每项的检查点与阶段结果在同一次
  run_token 条件写中落库（commit_as_executor / commit_vision_item /
  update_task_in_conn 校验 token，失效即抛 StateTransitionError）；
- checks 阶段：草案对象 + 流程关系 + findings + 审计事件 + checkpoint/scope
  推进在同一事务提交；事务内任何异常全部回滚（无重复对象、无孤儿事件），
  resume 重跑 checks 不会产生半批次或重复内容；
- 多文档任务：草案 key 是文档局部命名空间，映射与流程 step_key 解析均以
  (doc_id, key) 为键；同文档重复 key 在事务内明确拒绝（任务转 failed）；
- 解析载荷先经 validate_references 对照真实已注册资产引用集
  （{Path(rel_path).name}，由 store.list_assets() 派生）；草案引用资产逐一
  解析为资产 ID 并取全哈希后才开始计算 content_hash——任一缺失即
  ReferenceValidationError，绝不带 MISSING 哨兵落库。

以 acquire 返回的 run_token 为唯一执行者凭据（state_machine T4 评审结论）。
"""
from pathlib import Path

from .. import __version__
from ..adapters.base import timed, validate_references
from ..adapters.simulated.adapters import (SimulatedParser, SimulatedPublisher,
                                           SimulatedText, SimulatedVision)
from ..audit.service import append_event
from ..errors import ReferenceValidationError, StateTransitionError
from ..hashing import canonical_hash, object_content_payload
from ..models.enums import ReviewState, TaskStatus
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..models.tasks import BuildTask, Checkpoint, CheckpointItem
from ..storage import ids
from ..util import utc_now_iso
from .checkers import run_checks
from .state_machine import acquire, transition

STAGES = ["parse", "vision", "text", "checks"]

DEFAULT_ADAPTERS = {"parse": SimulatedParser(), "vision": SimulatedVision(),
                    "text": SimulatedText(), "publisher": SimulatedPublisher()}


def _effective_adapters(adapters: dict | None) -> dict:
    return {**DEFAULT_ADAPTERS, **(adapters or {})}


def _adapter(kind: str, adapters: dict | None):
    return _effective_adapters(adapters)[kind]


def _adapter_snapshot(adapters: dict | None) -> dict:
    """config_snapshot 用：执行时适配器名/版本/模拟标记（不记 prompt 与原文）。"""
    return {kind: {"name": a.name, "version": a.version,
                   "simulated": bool(getattr(a, "simulated", False))}
            for kind, a in _effective_adapters(adapters).items()}


def compute_input_fingerprint(doc_ids: list[str], store) -> str:
    """输入指纹 = canonical_hash([{doc_id, payload_sha256}])；文档缺失即拒绝。"""
    entries = []
    for doc_id in doc_ids:
        doc = store.get_document(doc_id)
        if doc is None:
            raise ReferenceValidationError(f"任务引用的文档不存在，无法计算输入指纹：{doc_id}")
        entries.append({"doc_id": doc.doc_id, "sha": doc.payload_sha256})
    return canonical_hash(entries)


def run_task(store, engine, task_id: str, actor, adapters: dict | None = None) -> BuildTask:
    """运行或续跑一个构建任务，返回终态任务快照。

    new → acquire({"new"})；failed/processing → acquire 接管（expect_token=None）。
    任务已有输入指纹且与当前文档指纹不符 → StateTransitionError（显式重建）。
    任一阶段异常 → transition(processing→failed)（检查点已保留）后原样抛出；
    转换被拒（已被接管）不掩盖原异常。
    """
    task = store.get_task(task_id)
    if task is None:
        raise StateTransitionError(f"任务不存在：{task_id}")
    fingerprint = compute_input_fingerprint(task.document_ids, store)
    # 指纹守卫先于领取：new 任务带陈旧指纹同样拒绝（防错建后再跑偏）
    if task.input_fingerprint and task.input_fingerprint != fingerprint:
        raise StateTransitionError("输入已变化，请显式重建任务")
    from_statuses = ({"new"} if task.status == TaskStatus.NEW
                     else {"failed", "processing"})
    task, token = acquire(store, task_id, from_statuses, None)
    patch: dict = {}
    if not task.input_fingerprint:
        patch["input_fingerprint"] = fingerprint
    if not task.config_snapshot:
        # 执行时快照：首次领取记录，后续接管/换适配器不改写历史记录
        patch["config_snapshot"] = {"adapters": _adapter_snapshot(adapters),
                                    "code_version": __version__}
    if task.checkpoint is None:
        patch["checkpoint"] = Checkpoint(stage="parse", input_fingerprint=fingerprint,
                                         items=[], updated_at=utc_now_iso()).model_dump()
        patch["stage_results"] = {}
    if patch and not store.commit_as_executor(task_id, token, "processing", patch):
        raise StateTransitionError("执行者已失效（任务被接管），本次更新被拒")
    try:
        return _execute_stages(store, engine, task_id, token, actor, fingerprint, adapters)
    except Exception as exc:
        try:
            transition(store, engine, task_id, token, "processing", "failed",
                       actor=actor.user_id, note=str(exc)[:200])
        except StateTransitionError:
            pass  # 已被新执行者接管：由接管者继续，不掩盖原异常
        raise


def _execute_stages(store, engine, task_id: str, token: str, actor, fingerprint: str,
                    adapters: dict | None) -> BuildTask:
    task = store.get_task(task_id)
    cp = task.checkpoint or Checkpoint(stage="parse", input_fingerprint=fingerprint, items=[])
    items = {i.key: i for i in cp.items}
    results = dict(task.stage_results or {})
    stage = "parse"

    def checkpoint_dump() -> dict:
        return Checkpoint(stage=stage, input_fingerprint=fingerprint,
                          items=list(items.values()),
                          updated_at=utc_now_iso()).model_dump()

    def is_done(key: str) -> bool:
        return key in items and items[key].status == "done"

    def mark_done(key: str, result_ref: str | None = None,
                  stage_patch: dict | None = None) -> None:
        """检查点项与阶段结果一次条件写落库（单 UPDATE = 同一事务）。"""
        items[key] = CheckpointItem(key=key, status="done", result_ref=result_ref)
        if stage_patch:
            results.update(stage_patch)
        if not store.commit_as_executor(task_id, token, "processing", {
                "checkpoint": checkpoint_dump(), "stage_results": results}):
            raise StateTransitionError("执行者已失效（任务被接管），本次更新被拒")

    # 真实已注册资产引用集与 ref→asset_id 映射（由导入登记派生，非字符串约定拼装）
    asset_ref_map = {Path(a.rel_path).name: a.asset_id for a in store.list_assets()}

    # ---- parse ----
    parser = _adapter("parse", adapters)
    known_asset_refs = set(asset_ref_map)
    for doc_id in task.document_ids:
        key = f"parse:{doc_id}"
        if is_done(key):
            continue
        doc = store.get_document(doc_id)
        if doc is None:
            raise ReferenceValidationError(f"任务引用的文档不存在：{doc_id}")

        def _parse_and_validate(document=doc):
            parsed = parser.parse(document)
            validate_references(parsed, existing_assets=known_asset_refs,
                                existing_sections=set())
            return parsed

        parsed, _ = timed(_parse_and_validate, store=store, task_id=task_id,
                          stage="parse", adapter=parser,
                          input_fingerprint=canonical_hash(
                              {"doc": doc_id, "sha": doc.payload_sha256}),
                          checkpoint_item_key=key)
        mark_done(key, result_ref=doc_id, stage_patch={key: {"parsed": parsed}})

    # ---- vision ----
    stage = "vision"
    vision = _adapter("vision", adapters)
    for doc_id in task.document_ids:
        parsed = results[f"parse:{doc_id}"]["parsed"]
        for img in parsed.get("images", []):
            ref = img.get("asset_ref")
            key = f"vision:{doc_id}:{ref}"
            if is_done(key):
                continue
            asset_id = asset_ref_map.get(ref)
            if asset_id is None:
                raise ReferenceValidationError(f"图片引用了未注册的资产：{ref}")
            asset = store.get_asset(asset_id)

            def _understand(a=asset, preset=img):
                return vision.understand(a, {"task_id": task_id}, preset)

            understanding, _ = timed(_understand, store=store, task_id=task_id,
                                     stage="vision", adapter=vision,
                                     input_fingerprint=canonical_hash(
                                         {"asset": asset_id, "ref": ref}),
                                     checkpoint_item_key=key)
            # understanding 行与检查点项同事务：中断后不会重复产出同一图片的理解
            items[key] = CheckpointItem(key=key, status="done",
                                        result_ref=understanding.und_id)
            store.commit_vision_item(task_id, token, understanding, checkpoint_dump())
    understandings = store.understandings_for_task(task_id)

    # ---- text ----
    stage = "text"
    text_adapter = _adapter("text", adapters)
    key = "text:drafts"
    if not is_done(key):
        draft_entries: list[dict] = []
        for doc_id in task.document_ids:
            parsed = results[f"parse:{doc_id}"]["parsed"]
            for draft in text_adapter.draft_objects(parsed, understandings):
                draft_entries.append({"doc_id": doc_id, "draft": draft})
        mark_done(key, stage_patch={key: {"drafts": draft_entries}})
    else:
        draft_entries = results[key]["drafts"]
    all_drafts = [e["draft"] for e in draft_entries]

    # ---- checks：对象 + 关系 + findings + 事件 + 检查点/scope 同一事务 ----
    stage = "checks"
    key = "checks:finalize"
    if not is_done(key):
        findings, needs_ctx = run_checks(task_id, {}, understandings, all_drafts)
        # 前置解析全部草案资产引用（约束2）：任一缺失在任何写入前整体拒绝
        ref_to_asset: dict[str, str] = {}
        for e in draft_entries:
            for r in e["draft"].get("image_refs", []):
                if r not in asset_ref_map:
                    raise ReferenceValidationError(f"草案引用了未注册的资产：{r}")
                ref_to_asset[r] = asset_ref_map[r]
        needed = sorted({ref_to_asset[r] for e in draft_entries
                         for r in e["draft"].get("image_refs", [])})
        asset_hashes = store.asset_hash_map(needed)
        missing = set(needed) - set(asset_hashes)
        if missing:
            raise ReferenceValidationError(
                f"引用资产缺少哈希记录，拒绝计算内容哈希：{sorted(missing)}")

        scope_versions: dict[str, int] = {}
        relation_scope: dict[str, int] = {}
        key_to_obj: dict[tuple[str, str], str] = {}  # (doc_id, 局部 key) → obj_id（R1）
        with engine.begin() as conn:
            # 同文档内重复 key 明确拒绝（R1）：局部 key 只在同文档命名空间内有意义，
            # 重复会让 (doc_id, key) 引用歧义——任一对象写入前整体回滚，任务转 failed
            seen_keys: set[tuple[str, str]] = set()
            for e in draft_entries:
                pair = (e["doc_id"], e["draft"]["key"])
                if pair in seen_keys:
                    raise ReferenceValidationError(
                        f"同一文档内草案 key 重复：doc={e['doc_id']} "
                        f"key={e['draft']['key']}，拒绝歧义引用")
                seen_keys.add(pair)
            # 第一遍：分配 obj_id 并落对象；needs_context 资产对应草案直接带状态落库
            versions: list[ObjectVersion] = []
            for e in draft_entries:
                d = e["draft"]
                obj_id = ids.new_object_id()
                key_to_obj[(e["doc_id"], d["key"])] = obj_id
                scope_versions[obj_id] = 1
                image_ids = [ref_to_asset[r] for r in d.get("image_refs", [])]
                src = d.get("source") or {}
                version = ObjectVersion(
                    object_id=obj_id, version=1, otype=d["otype"], title=d["title"],
                    body=d["body"], image_refs=image_ids,
                    applicability=d.get("applicability", {}),
                    source_refs=[SourceRef(document_id=e["doc_id"],
                                           locator=src.get("locator", {}),
                                           excerpt_hash=canonical_hash(d["body"])[:16])],
                    access_labels=d.get("access_labels", []),
                    review_state=(ReviewState.NEEDS_CONTEXT
                                  if needs_ctx.intersection(image_ids)
                                  else ReviewState.DRAFT),
                    created_in_task=task_id)
                versions.append(version)
                store.insert_object_in_conn(
                    conn, version, canonical_hash(object_content_payload(version, asset_hashes)))
            # 第二遍：流程对象关系（step_key → 同文档命名空间解析，R1）+ 快照计入 content_hash
            for e, version in zip(draft_entries, versions):
                d = e["draft"]
                if d.get("otype") != "process":
                    continue
                obj_id = version.object_id  # 当前流程用本轮已生成对象，不从映射重查
                rels: list[FlowStepRef] = []
                for r in d.get("relations", []):
                    ref = (e["doc_id"], r["step_key"])
                    if ref not in key_to_obj:
                        raise ReferenceValidationError(
                            f"流程草案引用的步骤 key 不在同一文档中：doc={e['doc_id']} "
                            f"step_key={r['step_key']}")
                    rels.append(FlowStepRef(flow_object_id=obj_id, flow_version=1,
                                            step_object_id=key_to_obj[ref],
                                            step_version=1, position=r["position"],
                                            conditions=r.get("conditions", {})))
                payload = object_content_payload(
                    version, asset_hashes, relation_snapshot=[r.model_dump() for r in rels])
                store.update_object_hash_in_conn(conn, obj_id, 1, canonical_hash(payload))
                store.replace_flow_relations_in_conn(conn, obj_id, 1, rels)
                relation_scope[obj_id] = 1
            for f in findings:
                store.insert_finding_in_conn(conn, f)
                append_event(conn, actor=actor.user_id, action="finding_created",
                             entity_type="finding", entity_id=f.finding_id, task_id=task_id,
                             details={"kind": f.kind.value, "severity": f.severity.value})
            append_event(conn, actor=actor.user_id, action="objects_drafted",
                         entity_type="task", entity_id=task_id,
                         details={"count": len(draft_entries)})
            # 检查点/scope/stage_results 与业务写入同事务；token 失效即整体回滚
            items[key] = CheckpointItem(key=key, status="done")
            store.update_task_in_conn(conn, task_id, token, "processing", {
                "checkpoint": checkpoint_dump(), "stage_results": results,
                "scope": {"object_versions": scope_versions, "relations": relation_scope},
            })

    # draft → pending_review（幂等；needs_context 不晋升）+ 任务推进
    task = store.get_task(task_id)
    store.promote_drafts_to_pending_review(task.scope["object_versions"])
    return transition(store, engine, task_id, token, "processing", "pending_review",
                      actor=actor.user_id, note="模拟链路完成")
