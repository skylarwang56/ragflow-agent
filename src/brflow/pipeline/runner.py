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
- 解析载荷先经 validate_references 对照每份文档持久化的资产绑定集
  （旧载荷按无歧义文件名回退）；草案引用资产逐一
  解析为资产 ID 并取全哈希后才开始计算 content_hash——任一缺失即
  ReferenceValidationError，绝不带 MISSING 哨兵落库。

以 acquire 返回的 run_token 为唯一执行者凭据（state_machine T4 评审结论）。
"""
from __future__ import annotations

import json

from .. import __version__
from ..adapters.base import record_call, timed, validate_references
from ..adapters.qwen import configured_adapters
from ..adapters.simulated.adapters import (SimulatedParser, SimulatedPublisher,
                                           SimulatedText, SimulatedVision)
from ..audit.service import append_event
from ..errors import PermissionDeniedError, ReferenceValidationError, StateTransitionError
from ..hashing import canonical_hash, object_content_payload
from ..knowledge.contracts import (ModelBatchInput, batch_manifest_key,
                                   batch_result_key)
from ..models.enums import (FindingKind, FindingSeverity, ReviewState,
                            TaskStatus)
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..models.review import Finding
from ..models.tasks import BuildTask, Checkpoint, CheckpointItem
from ..storage import ids
from ..util import utc_now_iso
from .checkers import run_checks
from .longtext import (LongtextBudget, aggregate_batches, build_source_blocks,
                       execute_batches, plan_batches)
from .longtext.chunking import DEFAULT_PROMPT_VERSION
from .state_machine import acquire, transition
from .ingest import document_asset_bindings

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
                   "simulated": bool(getattr(a, "simulated", False)),
                   **{k: getattr(a, k) for k in ("model", "endpoint", "prompt_version", "parameters") if hasattr(a, k)}}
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


# ---------------------------------------------------------------- 长文批次路径

def _single_shot_estimate(parsed: dict, understandings: list) -> int:
    """单次整理预估输入（保守口径）：解析载荷 JSON 字符数 + 视觉文本长度。"""
    size = len(json.dumps(parsed, ensure_ascii=False))
    for u in understandings:
        size += len(getattr(u, "description", "") or "")
        size += len(getattr(u, "ocr_text", "") or "")
    return size


def _use_batch_path(text_adapter, parsed: dict, understandings: list, settings) -> bool:
    """批次路径判定（M.md §13.4）：适配器具备批次方法且预估输入超过应用硬上限。

    SimulatedText 无 ``batch_draft_objects`` → 模拟链路永远 P1 单文档路径。
    """
    return (hasattr(text_adapter, "batch_draft_objects")
            and _single_shot_estimate(parsed, understandings)
            > settings.qwen_max_input_chars)


def _longtext_budget(settings) -> LongtextBudget:
    """批次预算：target ≤ hard（LongtextBudget 校验）；上限取应用硬输入。"""
    hard = settings.qwen_max_input_chars
    return LongtextBudget(target_chars=min(settings.longtext_target_chars, hard),
                          hard_input_chars=hard,
                          overlap_blocks=settings.longtext_overlap_blocks,
                          max_batches=settings.longtext_max_batches,
                          max_depth=settings.longtext_max_depth)


def _entries_of(doc_id: str, stored: list) -> list[dict]:
    """检查点草稿条目统一化：{doc_id, batch_id, draft}（旧 P1 裸 draft 兼容回退）。"""
    out = []
    for e in stored:
        if isinstance(e, dict) and "draft" in e:
            out.append({**e, "batch_id": e.get("batch_id", "")})
        else:
            out.append({"doc_id": doc_id, "batch_id": "", "draft": e})
    return out


# ---------------------------------------------------------------------------
# 聚合异常策略表（OBS-M-010：异常码 → Finding 映射 / 主体策略 / 参与来源策略，
# 唯一维护位置——新增或修改异常码只改这里，配套登记护栏读取本表核对）。
#
# subject 主体策略：
#   "flow_object"  — flow_key 恰命中一个已建流程对象 → 绑对象（flow_key 为聚合
#                    flows 的文档级命名空间，唯一命中即该流程自身，对象行标签 =
#                    其草稿来源标签）；多命中/无对象 → 来源层回退；
#   "source"       — 一律来源层（key 级异常参与来源含被拒收草稿，跨批同名 key
#                    是不同对象，不得替代绑定——OBS-M-006 复审二）；
#   "source_only"  — 来源层且显式不绑对象（条件差异证据 variants 来自引用该
#                    步骤的各流程关系及外部 relation_record，可来自历史任务，
#                    流程/定义批次来源只是参与来源子集——复审四）。
# scope 参与来源策略（_subject_source_labels 按此取逐资源标签；None=默认拒绝）：
#   "batch"        — 带 batch_id → 该批全部来源块逐项（无 batch_id → None）；
#   "span_batches" — 携带 batch_ids → 各批来源块逐项拼接（任一批未命中 → None）；
#   "doc_images"   — 文档图片逐项；
#   "doc_superset" — 全部来源块（文档级保守超集，逐项 AND 不放大权限）；
#   "unresolvable" — None 默认拒绝（参与来源无法从本文档确定）。
# 未登记码缺省：BATCH_ANOMALY/BLOCKING + subject "source" + scope "unresolvable"
# （未知码默认拒绝；kind 缺省同理）。绝不做整文档标签并集替代。
# ---------------------------------------------------------------------------
_ANOMALY_POLICIES: dict[str, dict] = {
    # 覆盖对账（批次级，带 batch_id）
    "coverage_overlap":         {"scope": "batch"},
    "coverage_gap":             {"scope": "batch"},
    "coverage_incomplete":      {"scope": "doc_superset"},
    "source_uncovered":         {"scope": "doc_superset"},
    "batch_not_done":           {"scope": "batch"},
    "batch_output_missing":     {"scope": "batch"},
    # 草稿对账（key 级：参与来源含被拒收草稿，一律来源层——复审二）
    "draft_missing_key":        {"scope": "batch"},
    "draft_missing_source":     {"scope": "batch"},
    "unknown_source":           {"scope": "batch"},
    "draft_cross_batch_source": {"scope": "batch"},
    "duplicate_key":            {"kind": (FindingKind.DUPLICATE_CANDIDATE,
                                          FindingSeverity.INFO),
                                 "scope": "batch", "subject": "source"},
    "duplicate_overlap":        {"kind": (FindingKind.DUPLICATE_CANDIDATE,
                                          FindingSeverity.INFO),
                                 "scope": "batch", "subject": "source"},
    # 流程对账（flow_key 唯一命中 → 绑流程对象；多命中/无对象 → 来源层回退，
    # 回退时按 batch_id 取该批来源块，无 batch_id → 默认拒绝）
    "missing_step":             {"kind": (FindingKind.MISSING_STEP,
                                          FindingSeverity.BLOCKING),
                                 "scope": "batch", "subject": "flow_object"},
    "flow_position_invalid":    {"scope": "batch", "subject": "flow_object"},
    "relation_position_invalid": {"scope": "batch", "subject": "flow_object"},
    # 跨批同名流程：batch_ids 各批来源块逐项
    "flow_key_span_batches":    {"scope": "span_batches", "subject": "source"},
    # 条件差异：证据来自引用方流程关系与外部 relation_record → 文档级保守
    # 超集，显式不绑对象（复审四）
    "shared_step_condition_diff": {"scope": "doc_superset",
                                   "subject": "source_only"},
    # 图片引用
    "missing_image_ref":        {"scope": "doc_images"},
    "unknown_image_ref":        {"scope": "unresolvable"},
}

_SUBJECT_SOURCE_SCOPES = frozenset({"batch", "span_batches", "doc_images",
                                    "doc_superset", "unresolvable"})
_SUBJECT_POLICIES = frozenset({"flow_object", "source", "source_only"})


def _subject_source_labels(anomaly: dict, policy: dict, indexes: dict) -> list | None:
    """按策略表 scope 取参与来源标签（OBS-M-006）：逐资源独立、逐项校验。

    任一参与资源标签缺失/为空 → None；策略缺省/无法确定 → None，消费端默认
    拒绝——绝不做整文档标签并集替代（并集 + 任一匹配会扩大权限）。
    各 scope 语义见 _ANOMALY_POLICIES 表头注释（唯一维护位置）。
    """
    indexes = indexes or {}
    scope = policy.get("scope") or "unresolvable"
    batches_index = indexes.get("batches") or {}
    if scope == "batch" and anomaly.get("batch_id"):
        items = batches_index.get(anomaly["batch_id"])
    elif scope == "span_batches":
        items = []
        for bid in anomaly.get("batch_ids") or []:
            part = batches_index.get(bid)
            if not part:
                return None  # 参与批次无法确定 → 默认拒绝
            items.extend(part)
    elif scope == "doc_images":
        img_index = indexes.get("images") or {}
        items = ([img_index[k] for k in sorted(img_index)] if img_index else None)
    elif scope == "doc_superset":
        block_index = indexes.get("blocks") or {}
        items = ([block_index[k] for k in sorted(block_index)]
                 if block_index else None)
    else:
        return None  # unresolvable（或 batch 策略缺 batch_id）→ 默认拒绝
    if not items or not all(lbls for lbls in items):
        return None
    return [list(lbls) for lbls in items]


def _batch_anomaly_findings(task_id: str, doc_id: str, anomalies: list[dict],
                            key_to_obj: dict, source_label_indexes: dict) -> list[Finding]:
    """聚合结构异常 → 主体可解析的 Finding（OBS-M-006；纯函数，落库在 checks
    阶段同一事务）。主体与参与来源策略一律查 _ANOMALY_POLICIES 策略表
    （OBS-M-010：唯一维护位置，表头含全量语义与理由）；未登记码默认
    BATCH_ANOMALY/BLOCKING + 来源层 + 参与来源不可解析（消费端默认拒绝）。
    """
    findings = []
    for a in anomalies:
        policy = _ANOMALY_POLICIES.get(a.get("code")) or {}
        if policy.get("subject", "source") == "flow_object":
            ident = a.get("flow_key")
            hits = sorted({oid for (d, _b, k), oid in key_to_obj.items()
                           if d == doc_id and k == ident}) if ident else []
        else:
            hits = []  # "source"/"source_only"：不绑对象（复审二/复审四）
        if len(hits) == 1:
            subject_type, subject_id = "object", hits[0]
            subject_version, subject_labels = 1, None
        else:
            subject_type, subject_id = "source", doc_id
            subject_version = None
            subject_labels = _subject_source_labels(a, policy, source_label_indexes)
        kind, severity = policy.get("kind") or (FindingKind.BATCH_ANOMALY,
                                                FindingSeverity.BLOCKING)
        findings.append(Finding(
            finding_id=ids.new_finding_id(), task_id=task_id, kind=kind,
            severity=severity, subject_type=subject_type, subject_id=subject_id,
            subject_version=subject_version, subject_labels=subject_labels,
            evidence={**a, "rule": "长文批次聚合结构异常，转人工核对",
                      "document_id": doc_id}))
    return findings


def _run_doc_batches(*, store, task_id: str, doc_id: str, parsed: dict,
                     understandings: list, settings, text_adapter,
                     results: dict, commit_progress
                     ) -> tuple[list[dict], list[dict], dict]:
    """单文档长文批次路径：规划 → executor 逐批执行 → aggregate 聚合。

    返回（草稿条目 [{doc_id, batch_id, draft}]，聚合异常 dict 列表，来源标签
    索引 dict {batches: 批次→逐块标签, blocks: 块→标签, images:
    asset_ref→图片标签}——由 checks 阶段统一映射 Finding 并绑定可解析主体）。
    批次归属取自聚合结果 accepted_pairs（OBS-M-011：A 唯一计算，M 经明确
    接口消费，不再按来源 key 反推）；跨模块仅消费 A 公开接口
    （chunking.leaf_batches / executor.vision_entries）。
    任何批次失败 → StateTransitionError（已完成批次检查点保留，恢复跳过）；
    截断重切/清单重建由 executor 内部处理。
    """
    from .longtext.chunking import leaf_batches
    from .longtext.executor import vision_entries

    blocks = build_source_blocks(parsed)
    budget = _longtext_budget(settings)
    # 模型身份按真实适配器接口取得（OBS-M-007）：QwenText 暴露 ``model``，
    # Fake 适配器暴露 ``model_identifier``；都不在时报 "unspecified"，不猜测。
    model_id = (getattr(text_adapter, "model", None)
                or getattr(text_adapter, "model_identifier", None)
                or "unspecified")
    prompt_version = getattr(text_adapter, "batch_prompt_version",
                             DEFAULT_PROMPT_VERSION)
    image_entries = [{"asset_ref": img.get("asset_ref"),
                      "section_id": img.get("section_id"),
                      "anchor_block_id": img.get("anchor_block_id"),
                      "caption": img.get("caption") or ""}
                     for img in parsed.get("images", []) if img.get("asset_ref")]
    vision = vision_entries(understandings)
    source_sha256 = store.get_document(doc_id).payload_sha256
    manifest = plan_batches(
        blocks, task_id=task_id, document_id=doc_id, prompt_version=prompt_version,
        model_identifier=model_id, budget=budget, source_sha256=source_sha256,
        image_entries=image_entries, vision=vision)

    def _draft(batch, content, unds):
        drafts = text_adapter.batch_draft_objects(content, unds)
        meta = text_adapter.call_metadata()
        return drafts, (meta.get("usage") or {"status": "unknown"}), \
            int(meta.get("attempts", 1) or 1)

    def _on_call(record):
        # 一次批次调用一条 AdapterCall（观测独立小事务）。元数据绑定**当前持久化
        # 清单**条目（OBS-M-008：executor 截断重切/清单重建会扩充或更换清单，
        # 初始缓存会漏绑子批与重建批）；查不到条目或条目缺指纹属清单与执行不一致
        # 的完整性异常，明确失败——拒绝以空输入指纹记账。模型名优先取本次调用
        # 归一化 usage（OBS-M-007：真实链路携带实际请求模型）。
        current = results.get(batch_manifest_key(doc_id)) or {}
        entry = next((b for b in current.get("batches") or []
                      if b.get("batch_id") == record.batch_id), None)
        if entry is None or not entry.get("input_sha256"):
            raise StateTransitionError(
                f"批次 {record.batch_id} 无法绑定当前清单条目（清单与执行不一致），"
                "拒绝以空输入指纹记账。")
        record_call(store, task_id, "text", text_adapter,
                    model=(record.usage.get("model")
                           or entry.get("model_identifier") or model_id),
                    usage=record.usage, duration_ms=record.duration_ms,
                    attempts=record.attempts, status=record.status,
                    error=record.error,
                    input_fingerprint=entry["input_sha256"],
                    checkpoint_item_key=batch_result_key(doc_id, record.batch_id),
                    prompt_version=(entry.get("prompt_version") or prompt_version))

    report = execute_batches(
        manifest=manifest, blocks=blocks, image_entries=image_entries,
        stage_results=results, persist=commit_progress, draft=_draft,
        budget=budget, source_sha256=source_sha256,
        understandings=understandings, on_call=_on_call)
    if report.failed:
        detail = "; ".join(f"{f['batch_id']}:{f['status']}: {f.get('error') or ''}"
                           for f in report.failed)
        raise StateTransitionError(
            "批次整理失败（任务转 failed；已完成批次检查点保留，恢复跳过）：" + detail)

    final = report.manifest or manifest
    leaves = leaf_batches([ModelBatchInput.model_validate(b)
                           for b in final["batches"]])
    ranges = {b.batch_id: (b.ranges[0].start_block, b.ranges[0].end_block)
              for b in leaves}
    outputs = [results[batch_result_key(doc_id, b.batch_id)] for b in leaves]
    result = aggregate_batches(
        outputs, ranges, block_count=len(blocks),
        expected_asset_refs=[img["asset_ref"] for img in image_entries],
        image_block_ids={b["block_id"] for b in blocks if b["kind"] == "image"})
    # 草稿条目：批次归属直接取聚合结果的 accepted_pairs（OBS-M-011）——
    # A 在接受草稿时已保留 (产出批次, 草稿) 对，M 不再按来源 key 反推归属
    # （旧 owner 映射 + _batch_of 兼容读取已删，归属只有一处计算）。
    entries = [{"doc_id": doc_id, "batch_id": bid, "draft": d}
               for bid, d in result.accepted_pairs]
    # 来源层标签索引（OBS-M-006，复审修正）：每个来源块/图片的**独立**标签集合，
    # 按批次、按块、按图片三份索引持久化。不做整文档并集——可见性规则是单项内
    # 任一标签匹配即放行（auth.ensure_visible），并集会把"逐资源均须可见"弱化成
    # "任一标签可见"，扩大 Finding 权限；逐项保存，消费端逐项校验。
    batch_source_labels = {bid: [list(b.get("access_labels") or [])
                                 for b in blocks[start:end + 1]]
                           for bid, (start, end) in ranges.items()}
    return entries, result.anomalies, {
        "batches": batch_source_labels,
        "blocks": {b["block_id"]: list(b.get("access_labels") or []) for b in blocks},
        "images": {img["asset_ref"]: list(img.get("access_labels") or [])
                   for img in parsed.get("images", []) if img.get("asset_ref")}}


def task_execution_adapters(store, task, adapters: dict | None = None):
    """无外部调用的执行预检；Web 启动线程前与实际执行时均校验。"""
    if adapters is None:
        adapters = configured_adapters(store.settings)
    # 真实原始资料的本机授权不延伸到可注入的外部模型/发布适配器。
    real_local = any(
        (doc.parse_payload.get("provenance") or {}).get("data_mode") == "authorized_real_local"
        for doc in (store.get_document(did) for did in task.document_ids) if doc is not None)
    if real_local:
        allowed = {"parse": SimulatedParser, "vision": SimulatedVision,
                   "text": SimulatedText, "publisher": SimulatedPublisher}
        if any(type(adapter) is not allowed.get(kind)
               for kind, adapter in _effective_adapters(adapters).items()):
            raise PermissionDeniedError("已授权真实资料仅允许本机内置规则/模拟处理，不允许自定义或外部适配器。")
    live_snapshot = _adapter_snapshot(adapters)
    has_model = any(v.get("model") for v in live_snapshot.values())
    if has_model:
        for document_id in task.document_ids:
            document = store.get_document(document_id)
            if document is None or not (document.simulated or
                    (document.parse_payload.get("provenance") or {}).get("data_mode") == "fictional"):
                raise PermissionDeniedError("当前 Qwen 接入只允许已声明虚构资料；旧资料或业务资料未获准外发。")
    previous = task.config_snapshot.get("adapters", {})
    if previous and (has_model or any(v.get("model") for v in previous.values())) and previous != live_snapshot:
        raise StateTransitionError("处理模型或配置已变化，请新建任务，不能混用旧阶段结果。")
    return adapters


def run_task(store, engine, task_id: str, actor, adapters: dict | None = None) -> BuildTask:
    """领取执行者后运行/续跑；失败保留检查点，模型配置变化需新建任务。"""
    task = store.get_task(task_id)
    if task is None:
        raise StateTransitionError(f"任务不存在：{task_id}")
    adapters = task_execution_adapters(store, task, adapters)
    fingerprint = compute_input_fingerprint(task.document_ids, store)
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

    def commit_progress() -> None:
        """批次执行中途持久化（executor persist 钩子）：只提交进度，不标记完成。"""
        if not store.commit_as_executor(task_id, token, "processing", {
                "checkpoint": checkpoint_dump(), "stage_results": results}):
            raise StateTransitionError("执行者已失效（任务被接管），本次更新被拒")

    # 图片名属于文档局部命名空间；新文档持久化绑定，旧载荷严格回退。
    asset_maps = {}
    for doc_id in task.document_ids:
        doc = store.get_document(doc_id)
        if doc is None:
            raise ReferenceValidationError(f"资料不存在：{doc_id}")
        asset_maps[doc_id] = document_asset_bindings(store, doc)

    # ---- parse ----
    parser = _adapter("parse", adapters)
    for doc_id in task.document_ids:
        known_asset_refs = set(asset_maps[doc_id])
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
            asset_id = asset_maps[doc_id].get(ref)
            if asset_id is None:
                raise ReferenceValidationError(f"图片引用了未注册的资产：{ref}")
            asset = store.get_asset(asset_id)

            def _understand(a=asset, preset=img):
                section_id = preset.get("section_id")
                # 同时提供标题段与规则草稿正文，避免配图所在章节只有标题而缺少步骤上下文。
                context = {"task_id": task_id, "document_id": doc_id,
                    "section_context": "\n".join(
                        [s.get("text", "") for s in parsed.get("sections", []) if s.get("id") == section_id]
                        + [d.get("body", "") for d in parsed.get("proposed_objects", [])
                           if (d.get("source") or {}).get("section_id") == section_id])}
                return vision.understand(a, context, preset)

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
            doc_asset_ids = set(asset_maps[doc_id].values())
            doc_understandings = [u for u in understandings if u.asset_id in doc_asset_ids
                and u.context_ref.get("document_id", doc_id) == doc_id]
            # 旧 P1 文档级完成标记优先复用（OBS-M-009）：已完成的单文档整理
            # 不因适配器具备批次方法而重新调用模型（恢复零重复调用，P1 冻结规则）。
            doc_key = f"text:{doc_id}"
            if is_done(doc_key):
                draft_entries.extend(_entries_of(doc_id, results[doc_key]["drafts"]))
                continue
            if _use_batch_path(text_adapter, parsed, doc_understandings,
                               store.settings):
                # 长文批次路径（M.md §13.4）：清单/逐批检查点由 executor 写入
                # results（键 text:{doc}:batches、text:{doc}:batch:{bid}），
                # 文档级完成标记用独立 aggregate 键（不占用 executor 的清单键）。
                agg_key = f"text:{doc_id}:batch:aggregate"
                if not is_done(agg_key):
                    entries, anomalies, source_label_indexes = _run_doc_batches(
                        store=store, task_id=task_id, doc_id=doc_id, parsed=parsed,
                        understandings=doc_understandings, settings=store.settings,
                        text_adapter=text_adapter, results=results,
                        commit_progress=commit_progress)
                    mark_done(agg_key, stage_patch={agg_key: {
                        "drafts": entries, "anomalies": anomalies,
                        "source_label_indexes": source_label_indexes}})
                stored = results[agg_key]
                draft_entries.extend(_entries_of(doc_id, stored["drafts"]))
                continue
            drafts, _ = timed(lambda: text_adapter.draft_objects(parsed, doc_understandings),
                store=store, task_id=task_id, stage="text", adapter=text_adapter,
                input_fingerprint=canonical_hash(parsed), checkpoint_item_key=doc_key)
            mark_done(doc_key, stage_patch={doc_key: {"drafts": [
                {"doc_id": doc_id, "batch_id": "", "draft": d} for d in drafts]}})
            draft_entries.extend(_entries_of(doc_id, results[doc_key]["drafts"]))
        mark_done(key, stage_patch={key: {"drafts": draft_entries}})
    else:
        draft_entries = _entries_of("", results[key]["drafts"])
    all_drafts = [e["draft"] for e in draft_entries]

    # ---- checks：对象 + 关系 + findings + 事件 + 检查点/scope 同一事务 ----
    stage = "checks"
    key = "checks:finalize"
    if not is_done(key):
        findings, needs_ctx = run_checks(task_id, {}, understandings, all_drafts)
        # 长文批次聚合异常 → Finding 的构造延后到事务内 key_to_obj 就绪后
        # （OBS-M-006：主体绑定需要本轮分配的对象标识；见 _batch_anomaly_findings）。
        batch_anomaly_inputs: list[tuple[str, list[dict]]] = []
        for doc_id in task.document_ids:
            stored = results.get(f"text:{doc_id}:batch:aggregate")
            if stored and stored.get("anomalies"):
                batch_anomaly_inputs.append((doc_id, stored["anomalies"]))
        # 前置解析全部草案资产引用（约束2）：任一缺失在任何写入前整体拒绝
        ref_to_asset: dict[tuple[str, str], str] = {}
        for e in draft_entries:
            for r in e["draft"].get("image_refs", []):
                if r not in asset_maps[e["doc_id"]]:
                    raise ReferenceValidationError(f"草案引用了未注册的资产：{r}")
                ref_to_asset[e["doc_id"], r] = asset_maps[e["doc_id"]][r]
        needed = sorted({ref_to_asset[e["doc_id"], r] for e in draft_entries
                         for r in e["draft"].get("image_refs", [])})
        asset_hashes = store.asset_hash_map(needed)
        missing = set(needed) - set(asset_hashes)
        if missing:
            raise ReferenceValidationError(
                f"引用资产缺少哈希记录，拒绝计算内容哈希：{sorted(missing)}")

        scope_versions: dict[str, int] = {}
        relation_scope: dict[str, int] = {}
        key_to_obj: dict[tuple[str, str, str], str] = {}  # (doc_id, batch_id, 局部 key) → obj_id（A-010 三元组；P1 batch_id=""）
        with engine.begin() as conn:
            # 同批内重复 key 明确拒绝（A-010）：局部 key 只在 (文档, 批次) 命名空间
            # 内唯一；跨批同名合法（不同对象）。聚合已拦截同批重复，此处兜底 P1。
            seen_keys: set[tuple[str, str, str]] = set()
            for e in draft_entries:
                triple = (e["doc_id"], e.get("batch_id", ""), e["draft"]["key"])
                if triple in seen_keys:
                    raise ReferenceValidationError(
                        f"同一文档批次内草案 key 重复：doc={e['doc_id']} "
                        f"batch={triple[1] or 'P1'} key={e['draft']['key']}，拒绝歧义引用")
                seen_keys.add(triple)
            # 第一遍：分配 obj_id 并落对象；needs_context 资产对应草案直接带状态落库
            versions: list[ObjectVersion] = []
            for e in draft_entries:
                d = e["draft"]
                obj_id = ids.new_object_id()
                key_to_obj[(e["doc_id"], e.get("batch_id", ""), d["key"])] = obj_id
                scope_versions[obj_id] = 1
                image_ids = [ref_to_asset[e["doc_id"], r] for r in d.get("image_refs", [])]
                src = d.get("source") or {}
                version = ObjectVersion(
                    object_id=obj_id, version=1, otype=d["otype"], title=d["title"],
                    body=d["body"], image_refs=image_ids,
                    applicability=d.get("applicability", {}),
                    source_refs=[SourceRef(document_id=e["doc_id"],
                                           locator=s.get("locator", {}),
                                           excerpt_hash=s.get("excerpt_hash", canonical_hash(d["body"])[:16]))
                                 for s in (src.get("evidence_sources") or [src])],
                    access_labels=d.get("access_labels", []),
                    review_state=(ReviewState.NEEDS_CONTEXT
                                  if needs_ctx.intersection(image_ids)
                                  else ReviewState.DRAFT),
                    created_in_task=task_id)
                versions.append(version)
                store.insert_object_in_conn(
                    conn, version, canonical_hash(object_content_payload(version, asset_hashes)))
            # 第二遍：流程对象关系（step_key → 同批优先命中，跨批唯一命中重指向
            # （A-010）；多批同名属歧义明确拒绝）+ 快照计入 content_hash
            for e, version in zip(draft_entries, versions):
                d = e["draft"]
                if d.get("otype") != "process":
                    continue
                obj_id = version.object_id  # 当前流程用本轮已生成对象，不从映射重查
                rels: list[FlowStepRef] = []
                for r in d.get("relations", []):
                    ref = (e["doc_id"], e.get("batch_id", ""), r["step_key"])
                    if ref not in key_to_obj:
                        candidates = sorted((b, k) for (dd, b, k) in key_to_obj
                                            if dd == e["doc_id"] and k == r["step_key"])
                        if len(candidates) == 1:
                            ref = (e["doc_id"], candidates[0][0], candidates[0][1])
                        elif len(candidates) > 1:
                            raise ReferenceValidationError(
                                f"流程草案引用的步骤 key 在多批中同名（歧义，不静默二选一）："
                                f"doc={e['doc_id']} step_key={r['step_key']} "
                                f"batches={sorted({b for b, _ in candidates})}")
                        elif e.get("batch_id", "") == "":
                            raise ReferenceValidationError(
                                f"流程草案引用的步骤 key 不在同一文档中：doc={e['doc_id']} "
                                f"step_key={r['step_key']}")
                        else:
                            # 批次路径未命中：聚合已记 missing_step Finding（转人工
                            # 核对），该条关系不写入——与 aggregate 流程对账语义
                            # 一致；对象 content_hash 按实际写入关系计算，不静默成功。
                            continue
                    rels.append(FlowStepRef(flow_object_id=obj_id, flow_version=1,
                                            step_object_id=key_to_obj[ref],
                                            step_version=1, position=r["position"],
                                            conditions=r.get("conditions", {})))
                # OBS-M-017 剩余 P2（M 2026-11-05）：快照与写入统一按 position
                # 序——与 repo 读取口径、workbench 共用完整性校验一致；draft 数组
                # 序仅遗留影响 content_hash（存量以持久化插入序按原哈希核对，
                # 见 _base_relations_verified），不再产生新口径分裂。
                rels.sort(key=lambda s: s.position)
                payload = object_content_payload(
                    version, asset_hashes, relation_snapshot=[r.model_dump() for r in rels])
                store.update_object_hash_in_conn(conn, obj_id, 1, canonical_hash(payload))
                store.replace_flow_relations_in_conn(conn, obj_id, 1, rels)
                relation_scope[obj_id] = 1
            # 聚合异常 → 主体可解析 Finding（OBS-M-006）：恰命中一个本轮已建
            # 对象的绑对象，其余绑文档来源层（逐资源独立标签持久化；参与来源
            # 无法确定 → 消费端默认拒绝保留）。
            for doc_id, anomalies in batch_anomaly_inputs:
                agg = results.get(f"text:{doc_id}:batch:aggregate") or {}
                findings.extend(_batch_anomaly_findings(
                    task_id, doc_id, anomalies, key_to_obj,
                    agg.get("source_label_indexes") or {}))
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
