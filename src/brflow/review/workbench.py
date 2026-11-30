"""检查工作台编辑服务（W2；用户启动 Prompt §三2/§四）。

语义边界：
- 检查≠正式审核：编辑**不需要批准记录**即成为任务当前有效结果（由任务 scope
  表达），但新版本 review_state 诚实为 pending_review——不谎报 approved/published，
  不伪造批准记录；旧通道语义不变（export package 批准门槛、"修订获批才替换
  scope"的 R7 联动均不受影响，本模块走独立的 workbench_* 审计事件）；
- 同一事务：新版本落库 + 流程关系重写 + scope CAS 替换 + 审计事件；CAS 有界
  重试（3 次，同 R7 口径），scope 整体等值比较防并发编辑丢失；
- 引用级联：编辑/拆分/合并后，**任务 scope 内**引用受影响 (对象,版本) 的流程
  全部升版并重写步骤引用，保证"scope ⊇ 流程锁定引用"闭包一致（检查编辑后
  可直接导出，不因编辑断链）；非本任务 scope 的流程引用（历史/其他任务）
  锁定不回改；旧版本与旧流程关系行保留（历史不回改）；
- 来源与图片不丢失：拆分双方继承原 source_refs，配图归属显式划分（并集守恒）；
  合并取来源/图片并集；适用条件不一致时不合并条件（置空 + 事件记录），不编造；
- 流程中的步骤顺序属流程关系：重排生成新流程版本（scope relations 条目同步），
  不改共享步骤自身版本，不影响其他流程对该步骤的引用与顺序；
- 权限：reviewer/admin 角色 + 基准版本资源可见（默认拒绝）；任务状态门槛：
  仅 pending_review/approved/exported 可编辑。
"""
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from pathlib import Path
import re

from ..audit.service import append_event
from ..auth.service import ensure_visible, require_role
from ..errors import (ArtifactError, BrflowError, PermissionDeniedError,
                      ReferenceValidationError, StateTransitionError)
from ..hashing import canonical_hash, object_content_payload, sha256_hex
from ..models.assets import Asset
from ..models.enums import ObjectType, ReviewState, Role, TaskStatus
from ..models.objects import ObjectVersion, SourceRef
from ..models.relations import FlowStepRef
from ..pipeline.ingest import document_asset_bindings, prepare_task_image_assets
from ..storage import ids
from .revision import _next_version

# 检查编辑的任务状态门槛：处理完成后的三种状态（new/processing/failed 拒绝）
_EDITABLE_STATUSES = {TaskStatus.PENDING_REVIEW, TaskStatus.APPROVED,
                      TaskStatus.EXPORTED}
_ALLOWED_STR = {s.value for s in _EDITABLE_STATUSES}
_UNSET = object()

# ---- 图文内嵌标记（冻结契约 §2a/§3，2026-11-10 第二次冻结增补）------------
# 语法：body 中一行 trim 后恰为 {{img:<asset_id>}} 即该图插入位；其余行为
# 普通段落。edit-with-images 另支持 {{img:#n}} 占位（n=upload_index，从 0 起）。
# 标记仅是本项目确定性记号，随正文原样落库；有标记时 image_refs 以正文标记
# 出现顺序为准（用户确认口径），image_refs 仍是权威登记清单不变。
_IMAGE_MARKER_RE = re.compile(r"^\{\{img:([^{}\s]+)\}\}$")
_UPLOAD_MARKER_RE = re.compile(r"(?m)^([ \t]*)\{\{img:#(\d+)\}\}([ \t]*)$")
MARKED_BODY_REFS_ONLY_MSG = ("该对象正文含图文内嵌标记，"
                             "请在编辑框中一并调整图文位置")


def is_image_marker_line(line: str) -> str | None:
    """独立行内嵌标记判定：是则返回引用的 asset_id，否则 None（普通段落）。

    供保存侧解析与导出侧渲染共用，保证三处图文顺序同源。"""
    m = _IMAGE_MARKER_RE.match(line.strip())
    return m.group(1) if m else None


def image_marker_ids(body: str) -> list[str]:
    """按出现顺序返回独立行内嵌标记引用的 asset_id（不去重，供一图一位校验）。
    非独立标记行一律视为普通段落，不改写、不拒绝。"""
    out: list[str] = []
    for line in body.splitlines():
        aid = is_image_marker_line(line)
        if aid:
            out.append(aid)
    return out


def _require_unique_markers(obj_id: str, marker_ids: list[str]) -> None:
    """一图一位：同一 asset_id 至多一个标记。"""
    dupes = sorted({a for a in marker_ids if marker_ids.count(a) > 1})
    if dupes:
        raise ReferenceValidationError(
            f"对象 {obj_id} 正文内嵌标记重复（同一图片至多一个标记）：{dupes}")


def _normalize_refs_by_markers(obj_id: str, marker_ids: list[str],
                               refs: list[str]) -> list[str]:
    """单一事实源（§2a）：标记集合与配图清单不一致 → 400 指明差异；一致 →
    以正文标记出现顺序为准规范化。存储不变量：有标记 ⇒ refs==标记顺序。"""
    if set(marker_ids) != set(refs):
        detail = []
        body_only = sorted(set(marker_ids) - set(refs))
        refs_only = sorted(set(refs) - set(marker_ids))
        if body_only:
            detail.append("正文标记有而提交配图清单无：" + repr(body_only))
        if refs_only:
            detail.append("提交配图清单有而正文标记无：" + repr(refs_only))
        raise ReferenceValidationError(
            f"对象 {obj_id} 图文内嵌标记与配图清单不一致（{'；'.join(detail)}）")
    return list(dict.fromkeys(marker_ids))


def _replace_upload_markers(body: str, by_index: dict[int, str],
                            obj_id: str) -> str:
    """§3 占位替换：独立行 {{img:#n}} → {{img:<实际 asset_id>}}（保留行首尾
    空白，不改写其余内容）；n 越界或同一 #n 重复出现 → 400。必须先于任何
    写盘/写库调用，保证任一失败整体不生效。"""
    seen: set[int] = set()

    def _repl(m: re.Match) -> str:
        n = int(m.group(2))
        if n not in by_index:
            raise BrflowError(
                f"对象 {obj_id} 占位标记 {{{{img:#{n}}}}} 超出本次上传范围"
                f"（本次上传 {len(by_index)} 个文件，upload_index 从 0 起）")
        if n in seen:
            raise BrflowError(
                f"对象 {obj_id} 占位标记重复引用同一上传项 #{n}（一图一位）")
        seen.add(n)
        return m.group(1) + "{{img:" + by_index[n] + "}}" + m.group(3)

    return _UPLOAD_MARKER_RE.sub(_repl, body)


class _CasMiss(Exception):
    """scope CAS 未命中（并发修改），触发事务回滚后有界重试。"""


def _require_editable_task(store, task_id: str):
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    if task.status not in _EDITABLE_STATUSES:
        raise BrflowError(
            f"任务 {task_id} 当前状态为 {task.status.value}，检查编辑需在处理完成后进行"
            "（处理中/失败的任务不构成可编辑的有效结果）")
    return task


def _scope_version(scope: dict, obj_id: str) -> int:
    ver = (scope.get("object_versions") or {}).get(obj_id)
    if ver is None:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 不在任务当前结果范围内"
            "（可能已被拆分/合并，或属于其他任务）")
    return ver


def _base_or_fail(store, obj_id: str, base_version: int) -> ObjectVersion:
    base = store.get_object(obj_id, base_version)
    if base is None:
        raise BrflowError(f"对象版本不存在：{obj_id} v{base_version}")
    return base


def _ensure_scope_baseline(scope_now: dict, pairs) -> None:
    """OBS-M-019：每次事务尝试在写入前重验请求基准——被操作对象仍在当前 scope
    且版本等于请求基准；基准失效即受控冲突，不把过期操作闭包强套到新 scope。"""
    versions = scope_now.get("object_versions") or {}
    for oid, ver in pairs:
        current = versions.get(oid)
        if current != ver:
            raise StateTransitionError(
                f"版本冲突：对象 {oid} 当前有效版本为 v{current}，提交基于 "
                f"v{ver}（请求基准已失效，可能已被其他编辑更新，请刷新后重试）")


def _flow_visible(store, actor, flow_id: str, ver: int) -> bool:
    """操作者能否查看该流程对象；无法解析一律视为不可见（默认拒绝）。"""
    obj = store.get_object(flow_id, ver)
    if obj is None:
        return False
    try:
        ensure_visible(actor, obj.access_labels, f"流程 {flow_id}")
    except PermissionDeniedError:
        return False
    return True


def _flow_index_refusal(store, actor, flow_id: str, stale_ver: int,
                        true_ver) -> BrflowError:
    """OBS-M-017 补充②⑤：存量索引不一致且无法确认当前构成（关系全缺/
    部分缺失或与已保存内容哈希不符）时的拒绝。
    无权查看流程的操作者获得通用错误，不回显流程 ID 与版本号。
    该状态下对流程本身重提修订同样会被拒（有效版本构成无法确认），因此
    指引必须落在人工处理上，不冒充可用的自修复路径。"""
    if _flow_visible(store, actor, flow_id, stale_ver):
        return BrflowError(
            f"流程 {flow_id} 的任务索引不一致：关系索引指向 v{stale_ver}，"
            f"有效版本为 v{true_ver}（旧版遗留），无法确认当前有效版本的构成，"
            "已拒绝本次写入以避免内容回退；对该流程本身重新提交一次修订通常可"
            "重建索引一致，但当前构成无法确认时该修订同样会被拒绝，"
            "请直接转人工处理")
    return BrflowError(
        "任务存在旧版遗留的流程索引不一致，无法确认相关流程的当前构成，"
        "已拒绝本次写入以避免内容回退；请转人工处理")


def _base_relations_verified(store, flow_id: str, ver: int,
                             rels: list[FlowStepRef]) -> bool:
    """OBS-M-017 补充⑤（替换式收口，取代 R-5 空关系专用判据）：基准关系完整
    性校验——调用方已读出的关系快照与该版本已保存的内容哈希比对（不重复
    读取关系）。吻合（含哈希与空快照一致的"已确认记录为空"）→ True；
    哈希缺失或不匹配（关系全缺、部分缺失或内容漂移，无法确认所读即所存）
    → False，调用方拒绝写入。文本编辑、重排与受影响流程的级联共用本判据。

    OBS-M-017 剩余 P2 存量兼容（M 2026-11-05）：position 序不吻合时，以持久
    化插入序（flow_steps.id，即 runner 旧口径当时的 draft 数组序）确定性恢复
    原始数组序，与**同一已保存哈希**再次核对——原哈希是唯一事实，不重算、
    不改写历史绑定；两种已落库口径之一能复现原哈希，即证明所读构成就是所存
    构成（不构成放宽：残缺行集在两种口径下都无法复现原哈希，仍拒绝）。"""
    saved = store.get_object_hash(flow_id, ver)
    if not saved:
        return False
    base = store.get_object(flow_id, ver)
    if base is None:
        return False
    asset_hashes = store.asset_hash_map(base.image_refs)
    recomputed = canonical_hash(object_content_payload(
        base, asset_hashes,
        relation_snapshot=[r.model_dump() for r in rels]))
    if saved == recomputed:
        return True
    legacy_rows = store.get_flow_relations_in_insertion_order(flow_id, ver)
    legacy = canonical_hash(object_content_payload(
        base, asset_hashes,
        relation_snapshot=[r.model_dump() for r in legacy_rows]))
    return saved == legacy


def _flow_relations_refusal(store, actor, flow_id: str, ver: int) -> BrflowError:
    """OBS-M-017 补充②④⑤：流程基准版本的步骤关系与该版本已保存的内容哈希
    缺失或不符（关系全缺/部分缺失/登记损坏——所读构成无法确认即所存），
    修订/重排/级联重建会生成残缺构成的新当前版本——阻止写入并引导人工处理。
    无权查看流程的操作者获得通用错误，不回显流程 ID 与版本号。"""
    if _flow_visible(store, actor, flow_id, ver):
        return BrflowError(
            f"流程 {flow_id} v{ver} 的步骤关系与该版本已保存的内容哈希缺失"
            "或不符，无法确认其当前构成（关系可能全缺或部分缺失），已拒绝"
            "本次写入以避免把残缺构成的新版本设为当前版本；请转人工处理")
    return BrflowError(
        "该流程的步骤关系无法确认，已拒绝本次写入以避免生成无效的当前版本；"
        "请转人工处理")


def _merge_condition_refusal(store, actor, flow_id: str, flow_ver: int,
                             target_conds: list[dict]) -> BrflowError:
    """OBS-M-018 补充：合并条件冲突拒绝。条件属流程关系数据——无权查看流程
    的操作者获得通用错误，不回显条件原文与流程 ID；有权限者保留完整详情。"""
    if _flow_visible(store, actor, flow_id, flow_ver):
        return BrflowError(
            f"流程 {flow_id} 对被合并步骤的引用携带不同条件（{target_conds}），"
            "合并为单一引用无法保真表达条件差异，已拒绝；"
            "请先逐条修订该流程关系或转人工确认")
    return BrflowError(
        "被合并步骤在其关联流程中的引用条件存在冲突，合并为单一引用无法"
        "保真表达条件差异，已拒绝；该流程详情对当前操作者不可见，请转人工确认")


def _asset_hashes_or_fail(store, image_refs: list[str],
                          extra: dict | None = None) -> dict[str, str]:
    """引用资产哈希双查：登记行存在 + 哈希可取；同事务新登记的资产以 extra
    提供（store 外部读不可见）。缺登记记录 → ReferenceValidationError（400）。"""
    hashes = dict(store.asset_hash_map(sorted(set(image_refs))))
    for k, v in (extra or {}).items():
        hashes.setdefault(k, v)
    missing = set(image_refs) - set(hashes)
    if missing:
        raise ReferenceValidationError(f"配图引用的资产缺少登记记录：{sorted(missing)}")
    return hashes


def task_image_pool(store, task) -> set[str]:
    """当前任务可引用的图片资产全集（冻结契约 §2"任务内已登记"的判定源）：
    任务文档绑定资产 ∪ scope 对象当前版本引用 ∪ scope.task_assets 上传台账。

    台账（scope["task_assets"]）由含新图保存维护（去重、与 scope 同事务），
    保证"上传后从对象移除，仍可再次选回"的任务内可用性。文档绑定损坏按
    ArtifactError 明确拒绝（默认拒绝纪律：无法可靠判定任务范围不放行）。
    """
    pool: set[str] = set()
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        if d is None:
            continue
        pool.update(document_asset_bindings(store, d).values())
    scope = task.scope or {}
    for oid, ver in (scope.get("object_versions") or {}).items():
        obj = store.get_object(oid, ver)
        if obj is not None:
            pool.update(obj.image_refs)
    ledger = scope.get("task_assets")
    if isinstance(ledger, list):
        pool.update(a for a in ledger if isinstance(a, str))
    return pool


def _validate_image_refs_against_task(store, actor, task, image_refs: list[str],
                                      upload_ids: set[str]) -> None:
    """PATCH/保存引用校验（冻结契约 §2）：仅接受任务内已登记且操作者可见资产。
    upload_ids 是本次请求新上传（登记动作本身即任务范围授予），仅补可见性
    （标签继承基准对象，基准可见即可见）；其余引用须在任务池内且逐项双查
    （登记行存在 + can_see）。池外/未登记 → 400；不可见 → 403（默认拒绝）。"""
    unknown = sorted({r for r in image_refs if r not in upload_ids}
                     - task_image_pool(store, task))
    if unknown:
        raise ReferenceValidationError(f"配图引用超出当前任务资产范围：{unknown}")
    for aid in sorted(set(image_refs)):
        if aid in upload_ids:
            continue
        asset = store.get_asset(aid)
        if asset is None:
            raise ReferenceValidationError(f"配图引用的资产未登记：{aid}")
        ensure_visible(actor, asset.access_labels, f"配图资产 {aid}")


def _persist_asset_files(entries: list[dict]) -> list[tuple[str, Path]]:
    """新图落盘（内容寻址幂等；同名不同内容拒绝）。返回本次新写文件清单，
    供失败收敛清理。"""
    written: list[tuple[str, Path]] = []
    for e in entries:
        if e["reuse"]:
            continue
        dst: Path = e["dst"]
        asset: Asset = e["asset"]
        if dst.exists():
            if sha256_hex(dst.read_bytes()) != asset.sha256:
                raise ArtifactError(
                    f"资产目标路径已存在且内容不同，拒绝覆盖：{dst.name}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(e["data"])
        written.append((asset.asset_id, dst))
    return written


def _cleanup_written_files(store, written: list[tuple[str, Path]]) -> None:
    """失败收敛（冻结契约 §3"未关联成功的暂存文件收敛清理"）：仅删除本次
    新写且当前无登记行引用的文件（best-effort；并发同内容保存已提交登记时
    不删——内容寻址文件可能已被该登记引用）。"""
    for asset_id, dst in written:
        try:
            if store.get_asset(asset_id) is None and dst.exists():
                dst.unlink()
        except OSError:
            continue  # 清理失败不影响错误路径（残留文件内容寻址，可被复用覆盖）




def _copy_sources(base: ObjectVersion) -> list[SourceRef]:
    return [SourceRef(**s.model_dump()) for s in base.source_refs]


def _cas_commit(store, engine: Engine, task_id: str, apply_fn) -> dict:
    """CAS 有界重试：apply_fn(conn, scope) 在事务内完成业务写入并返回新 scope；
    CAS 未命中整体回滚后重读重试（最多 3 次，同 R7 口径）。"""
    last: Exception | None = None
    for _ in range(3):
        task = store.get_task(task_id)
        if task is None:
            raise BrflowError(f"任务不存在：{task_id}")
        if task.status not in _EDITABLE_STATUSES:
            raise BrflowError(
                f"任务 {task_id} 状态已变为 {task.status.value}，检查编辑被拒")
        scope = dict(task.scope or {})
        try:
            with engine.begin() as conn:
                new_scope = apply_fn(conn, scope)
                if not store.update_scope_in_conn(
                        conn, task_id, old_scope=scope, new_scope=new_scope,
                        allowed_statuses=_ALLOWED_STR):
                    raise _CasMiss()
            return new_scope
        except _CasMiss as exc:
            last = exc
            continue
        except IntegrityError as exc:
            # OBS-M-019 补充：外层读取与事务写入之间另一编辑先提交时，陈旧闭包
            # 计算出的版本号会撞上对方刚写入的版本唯一约束（此前 IntegrityError
            # 直接冒泡成 500）。回滚后按签名识别并转换为受控版本冲突（409），
            # 与 _ensure_scope_baseline 的拒绝语义一致。签名严格限定为
            # object_versions(object_id, version)——其他唯一约束（如
            # flow_steps 位置）属真实缺陷，原样抛出（OBS-M-019 补充②）。
            if ("UNIQUE constraint failed: object_versions.object_id, "
                    "object_versions.version") not in str(exc):
                raise
            raise StateTransitionError(
                "版本冲突：另一编辑在本次提交前先生效，写入撞上版本唯一约束；"
                "请刷新后基于最新版本重试") from exc
    raise BrflowError(
        f"结果范围已被并发修改（重试 3 次未命中：{last}），请刷新页面后重试")


def _rewrite_scope_flows(store, conn, versions: dict, relations: dict, *, actor,
                         replace_map: dict | None = None,
                         coalesce: dict | None = None,
                         created: set[tuple[str, int]] | None = None
                         ) -> tuple[dict, dict]:
    """scope 内引用受影响 (对象,版本) 的流程全部升版并重写步骤引用（同 conn）。

    replace_map: {(old_obj, old_ver): [(new_obj, new_ver), ...]}——按序展开替换；
    coalesce: {"targets": set[(obj, ver)], "to": (obj, ver)}——多目标合并为一个
    引用（全部目标引用条件完全相等才合并并保留该条件；条件不同明确拒绝，
    OBS-M-018）。
    created: 本操作在调用前刚插入 (对象,版本) 集合——事务内未提交，store
    外部读不可见，其构成由本次调用以已验证输入构造，跳过外部读校验。
    级联写入前校验 scope 内每个流程的基准构成完整性（OBS-M-017 补充⑤）：
    以"已读出的基准关系 + 该版本已保存内容哈希"比对（重建基准一律取任务
    当前有效版本——旧版代码可能留下"有效版本索引领先于关系索引"的存量
    任务，按关系索引复制会把已保存的标题/正文回退成旧内容）。无法确认
    （版本行缺失、关系全缺/部分缺失、哈希缺失或不符）即拒绝本次写入——
    残缺流程的真实引用未知，放行可能遗留指向旧版本的引用。构成已确认的
    流程中仅受影响的被重建，且只更新受影响流程的索引；不受影响的不触碰。
    返回更新后的 (versions, relations)（新流程版本条目已写入）。
    """
    replace_map = replace_map or {}
    targets = (coalesce or {}).get("targets") or set()
    merged_ref = (coalesce or {}).get("to")

    def _refs_of(entries: list[FlowStepRef]) -> list[tuple[str, int]]:
        return [(e.step_object_id, e.step_version) for e in entries]

    for flow_id in list(relations.keys()):
        flow_ver = relations[flow_id]
        true_ver = versions.get(flow_id)
        inconsistent = true_ver is not None and true_ver != flow_ver
        # 重建基准 = 任务当前有效版本（索引不一致时以有效版本构成为基准）
        base_ver = true_ver if inconsistent else flow_ver
        if created and (flow_id, base_ver) in created:
            # 本操作刚写入的版本（事务内未提交，store 外部读不可见）：其构成
            # 由本次调用以已验证的基准关系构造（编辑守卫先于本调用校验基准），
            # 不通过外部连接重复校验。
            continue
        base_obj = store.get_object(flow_id, base_ver)
        rels = (store.get_flow_relations(flow_id, base_ver)
                if base_obj is not None else [])
        # OBS-M-017 补充⑤：级联写入前，scope 内每个流程的基准构成都必须
        # 可确认（已读出关系与该版本已保存哈希吻合，含已确认的空）——无法
        # 确认（版本行缺失、关系全缺/部分缺失、哈希缺失或不符）即拒绝本次
        # 写入：残缺流程的真实引用未知，放行可能遗留指向旧版本的引用
        # （默认拒绝纪律在数据缺失路径同样适用）。
        if base_obj is None or not _base_relations_verified(
                store, flow_id, base_ver, rels):
            if inconsistent:
                raise _flow_index_refusal(store, actor, flow_id, flow_ver,
                                          true_ver)
            raise _flow_relations_refusal(store, actor, flow_id, base_ver)
        affected = any(k in replace_map or k in targets
                       for k in _refs_of(rels))
        if not affected:
            # 构成已确认且不受本操作影响：不重建、不更新其索引（级联只更新
            # 受影响流程的索引；遗留索引不一致由其自身操作的基准校验处理）。
            continue
        if inconsistent:
            # 基准构成已验证：关系索引收敛到有效版本后再重建
            flow_ver = true_ver
            relations[flow_id] = true_ver

        if targets and merged_ref is not None:
            # OBS-M-018：合并为单一引用前核验全部被合并引用的条件——携带不同
            # 条件时无法保真表达，明确拒绝（不静默选择第一份、不拼接猜测）。
            target_conds = [dict(r.conditions) for r in rels
                            if (r.step_object_id, r.step_version) in targets]
            if any(c != target_conds[0] for c in target_conds[1:]):
                raise _merge_condition_refusal(store, actor, flow_id, flow_ver,
                                               target_conds)
        new_entries: list[FlowStepRef] = []
        emitted = False
        changed = False
        for r in rels:
            key = (r.step_object_id, r.step_version)
            if key in targets and merged_ref is not None:
                changed = True
                if not emitted:
                    new_entries.append(FlowStepRef(
                        flow_object_id=flow_id, flow_version=0,
                        step_object_id=merged_ref[0], step_version=merged_ref[1],
                        position=0, conditions=dict(r.conditions)))
                    emitted = True
                continue
            if key in replace_map:
                changed = True
                for k, (nobj, nver) in enumerate(replace_map[key]):
                    new_entries.append(FlowStepRef(
                        flow_object_id=flow_id, flow_version=0,
                        step_object_id=nobj, step_version=nver, position=0,
                        conditions=dict(r.conditions) if k == 0 else {}))
                continue
            new_entries.append(FlowStepRef(
                flow_object_id=flow_id, flow_version=0,
                step_object_id=r.step_object_id, step_version=r.step_version,
                position=0, conditions=dict(r.conditions)))
        if not changed:
            continue
        flow_base = store.get_object(flow_id, flow_ver)
        if flow_base is None:
            raise BrflowError(f"流程版本不存在：{flow_id} v{flow_ver}")
        new_flow_ver = _next_version(store, flow_id)
        final_entries = [FlowStepRef(
            flow_object_id=flow_id, flow_version=new_flow_ver,
            step_object_id=e.step_object_id, step_version=e.step_version,
            position=pos, conditions=e.conditions)
            for pos, e in enumerate(new_entries, start=1)]
        new_flow = ObjectVersion(
            object_id=flow_id, version=new_flow_ver, otype=flow_base.otype,
            title=flow_base.title, body=flow_base.body,
            image_refs=list(flow_base.image_refs),
            applicability=dict(flow_base.applicability),
            source_refs=_copy_sources(flow_base),
            access_labels=list(flow_base.access_labels),
            review_state=ReviewState.PENDING_REVIEW,
            revision_of={"object_id": flow_id, "version": flow_ver},
            created_in_task=flow_base.created_in_task)
        asset_hashes = _asset_hashes_or_fail(store, new_flow.image_refs)
        content_hash = canonical_hash(object_content_payload(
            new_flow, asset_hashes,
            relation_snapshot=[e.model_dump() for e in final_entries]))
        store.insert_object_in_conn(conn, new_flow, content_hash)
        store.replace_flow_relations_in_conn(conn, flow_id, new_flow_ver,
                                             final_entries)
        versions[flow_id] = new_flow_ver
        relations[flow_id] = new_flow_ver
    return versions, relations


def apply_object_edit(store, engine: Engine, actor, task_id: str, obj_id: str,
                      base_version: int, *, title=_UNSET, body=_UNSET,
                      image_refs=_UNSET, applicability=_UNSET, reason: str = "",
                      new_asset_entries: list[dict] | None = None,
                      new_task_assets: list[str] | None = None) -> ObjectVersion:
    """检查编辑：未提供的维度继承基准版本；新版本即时成为任务当前有效结果。

    冻结契约 §2/§3 扩展（2026-11-10）：
    - image_refs 显式提供时逐项校验"任务内已登记且操作者可见"（upload_ids 为
      本次请求新上传，登记动作即任务范围授予，见 _validate_image_refs_against_task）；
    - new_asset_entries（ingest.prepare_task_image_assets 产物）：文件先落盘、
      资产行与对象版本同事务登记（insert_asset_in_conn），任一失败整体回滚并
      收敛清理新写文件；new_task_assets 追加进 scope.task_assets 台账（去重，
      与 scope 同事务），保证上传资产移除后仍可在任务内再次选回。
    """
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    task = _require_editable_task(store, task_id)
    # scope 独立重读（不复用 _require_editable_task 快照）：保持"外层读取与
    # 事务写入之间"的既有并发窗口语义与可观测读取序列不变（回归测试编码此序）。
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, obj_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（可能已在其他操作中更新，请刷新后重试）")
    base = _base_or_fail(store, obj_id, base_version)
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    entries = list(new_asset_entries or [])
    upload_ids = {e["asset"].asset_id for e in entries}
    refs_provided = image_refs is not _UNSET
    if refs_provided:
        _validate_image_refs_against_task(store, actor, task,
                                          list(image_refs), upload_ids)
    # §2a 图文内嵌标记：有标记时以正文标记出现顺序为准（用户确认口径）；
    # body 无标记 = 旧格式，行为不变。校验先于任何写盘/写库（整体不生效）。
    if body is not _UNSET:
        marker_ids = image_marker_ids(body)
        if marker_ids:
            _require_unique_markers(obj_id, marker_ids)
            image_refs = _normalize_refs_by_markers(
                obj_id, marker_ids,
                list(image_refs) if refs_provided else list(base.image_refs))
    elif refs_provided and image_marker_ids(base.body):
        raise ReferenceValidationError(MARKED_BODY_REFS_ONLY_MSG)
    new_version_num = _next_version(store, obj_id)
    version = ObjectVersion(
        object_id=obj_id, version=new_version_num, otype=base.otype,
        title=base.title if title is _UNSET else title,
        body=base.body if body is _UNSET else body,
        image_refs=list(base.image_refs) if image_refs is _UNSET else list(image_refs),
        applicability=dict(base.applicability) if applicability is _UNSET
        else dict(applicability),
        source_refs=_copy_sources(base),
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": obj_id, "version": base_version},
        created_in_task=base.created_in_task)
    extra_hashes = {e["asset"].asset_id: e["asset"].sha256 for e in entries}
    asset_hashes = _asset_hashes_or_fail(store, version.image_refs, extra_hashes)
    copied_steps: list[FlowStepRef] = []
    if base.otype == ObjectType.PROCESS:
        # 先读基准关系原始行（flow_version=基准版本，与已保存哈希的快照同构），
        # 校验与打戳共用这一次读取，不重复查询。
        base_rels = store.get_flow_relations(obj_id, base_version)
        # OBS-M-017 补充⑤⑥（统一基准关系校验，取代空关系专用判据）：基准
        # 关系原始行与该版本已保存哈希比对——吻合（含已确认的空）才放行；
        # 哈希缺失或不匹配（全缺/部分缺失/内容漂移）拒绝写入，不把残缺构成
        # 拷贝成带新哈希的新当前版本。校验必经（补充⑥，评审 R-7 P1）：不以
        # 关系索引在册为前提——索引缺失的存量流程同样必经校验，防止绕开
        # 关系索引绕过完整性校验；构成完整时放行，apply 顺带自愈索引。
        if not _base_relations_verified(store, obj_id, base_version,
                                        base_rels):
            raise _flow_relations_refusal(store, actor, obj_id,
                                          base_version)
        # 流程内容修订复制全部步骤关系到新版本（同 edit_draft R2 口径：只改
        # 标题/正文不丢步骤关系）；复制时才改写 flow_version 戳。
        copied_steps = [FlowStepRef(flow_object_id=obj_id,
                                    flow_version=new_version_num,
                                    step_object_id=r.step_object_id,
                                    step_version=r.step_version,
                                    position=r.position,
                                    conditions=dict(r.conditions))
                        for r in base_rels]

        content_hash = canonical_hash(object_content_payload(
            version, asset_hashes, relation_snapshot=[
                s.model_dump() for s in copied_steps]))
    else:
        content_hash = canonical_hash(
            object_content_payload(version, asset_hashes))

    def apply(conn, scope_now: dict) -> dict:
        _ensure_scope_baseline(scope_now, [(obj_id, base_version)])
        for e in entries:
            store.insert_asset_in_conn(conn, e["asset"])  # 同事务登记新图（幂等）
        store.insert_object_in_conn(conn, version, content_hash)
        if copied_steps:
            store.replace_flow_relations_in_conn(conn, obj_id, new_version_num,
                                                 copied_steps)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions[obj_id] = new_version_num
        if base.otype == ObjectType.PROCESS:
            # OBS-M-017：流程内容编辑同步关系版本索引，保证后续级联（拆分/合并/
            # 步骤编辑的引用重写）从当前对应版本重建，不按旧版本复活旧标题/旧正文
            relations[obj_id] = new_version_num
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations, actor=actor,
            replace_map={(obj_id, base_version): [(obj_id, new_version_num)]},
            created={(obj_id, new_version_num)})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        if new_task_assets:
            ledger = [a for a in (scope_now.get("task_assets") or [])
                      if isinstance(a, str)]
            new_scope["task_assets"] = sorted(set(ledger) | set(new_task_assets))
        append_event(conn, actor=actor.user_id, action="workbench_edit_applied",
                     entity_type="object", entity_id=obj_id,
                     entity_version=new_version_num, content_hash=content_hash,
                     task_id=task_id,
                     details={"base_version": base_version, "reason": reason,
                              "channel": "workbench", "approval_required": False,
                              **({"uploaded_assets": sorted(upload_ids)}
                                 if upload_ids else {})})
        return new_scope

    written: list[tuple[str, Path]] = []
    if entries:
        try:
            written = _persist_asset_files(entries)
        except BaseException:
            _cleanup_written_files(store, written)
            raise
    try:
        _cas_commit(store, engine, task_id, apply)
    except BaseException:
        # 事务已回滚（资产行/对象版本/台账均未生效）；收敛清理本次新写文件
        _cleanup_written_files(store, written)
        raise
    return version


def apply_object_edit_with_images(store, engine: Engine, actor, task_id: str,
                                  obj_id: str, base_version: int, *,
                                  title=None, body=None, images=None,
                                  applicability=None, reason: str = "",
                                  uploads: list[tuple[str, bytes]] = ()) -> ObjectVersion:
    """工作台一次性保存：文字 + 新上传图片 + 顺序（冻结契约 §3，2026-11-10）。

    images: 槽位列表 [{"asset_id": str} | {"upload_index": int}, ...]，顺序即
    保存后的 image_refs 顺序；None → 配图继承基准版本；[] → 清空。
    uploads: [(client_filename, bytes)]，顺序即 upload_index（从 0 起）；未被
    任何槽位引用的文件不落盘、不登记（内存内丢弃）。

    原子性：全部校验通过（角色→任务→版本 CAS→对象可见→魔数/大小→槽位形状→
    引用范围与权限）之后才写文件、写库；任一失败整体不生效——对象版本、scope
    台账、资产行与文件均保持保存前状态。资产行与对象版本、流程级联、scope
    替换在同一事务提交。title/body/applicability 以 None 表示未提供（继承基准）。
    """
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    # scope 独立重读（同 apply_object_edit 口径）：任务状态与 scope 以最新
    # 存量判定，不复用状态门槛检查的快照。
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, obj_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（可能已在其他操作中更新，请刷新后重试）")
    base = _base_or_fail(store, obj_id, base_version)
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    entries = (prepare_task_image_assets(store, store.settings, uploads,
                                         access_labels=list(base.access_labels),
                                         task_id=task_id)
               if uploads else [])
    upload_ids = [e["asset"].asset_id for e in entries]
    # §3 占位标记：独立行 {{img:#n}} 替换为实际新 asset_id（越界/重复 → 400，
    # 先于任何写盘/写库，整体不生效）；替换必须发生在 kwargs 装配之前。
    # 替换后的 body 交由 apply_object_edit 走 §2a 标记规范化——body 标记顺序
    # 为准（用户确认口径），images 用于解析上传项与校验引用。
    by_index = dict(enumerate(upload_ids))
    if images is not None and body is not None:
        body = _replace_upload_markers(body, by_index, obj_id)
    kwargs: dict = {}
    if title is not None:
        kwargs["title"] = title
    if body is not None:
        kwargs["body"] = body
    if applicability is not None:
        kwargs["applicability"] = applicability
    if images is not None:
        refs = []
        used_indexes: set[int] = set()
        for pos, slot in enumerate(images):
            if not isinstance(slot, dict):
                raise BrflowError(f"images 第 {pos} 项必须是对象（asset_id 或 upload_index）")
            has_asset = slot.get("asset_id") is not None
            has_index = slot.get("upload_index") is not None
            if has_asset == has_index:
                raise BrflowError(
                    f"images 第 {pos} 项必须且只能包含 asset_id 或 upload_index 之一")
            if has_asset:
                aid = slot["asset_id"]
                if not isinstance(aid, str) or not aid:
                    raise BrflowError(f"images 第 {pos} 项 asset_id 不合法")
                refs.append(aid)
            else:
                idx = slot["upload_index"]
                if (not isinstance(idx, int) or isinstance(idx, bool) or idx < 0):
                    raise BrflowError(
                        f"images 第 {pos} 项 upload_index 不合法：{idx!r}")
                if idx not in by_index:
                    raise BrflowError(
                        f"images 第 {pos} 项 upload_index={idx} 越界"
                        f"（本次上传 {len(upload_ids)} 个文件，索引从 0 起）")
                refs.append(by_index[idx])
                used_indexes.add(idx)
        kwargs["image_refs"] = refs
        # 未被槽位引用的文件：已按请求整体校验（魔数/大小/合计），但不登记不落盘
        # （冻结契约 §3"未关联成功的暂存文件"收敛——内存内丢弃）
        entries = [e for i, e in enumerate(entries) if i in used_indexes]
        upload_ids = [aid for i, aid in enumerate(upload_ids) if i in used_indexes]
    # asset_id 槽位逐项可见（上传槽位标签继承基准对象，基准可见已核验；
    # 复用登记的 kind/标签一致性由 prepare 校验）
    if "image_refs" in kwargs:
        for aid in sorted({r for r in kwargs["image_refs"]
                           if r not in set(upload_ids)}):
            asset = store.get_asset(aid)
            if asset is None:
                raise ReferenceValidationError(f"配图引用的资产未登记：{aid}")
            ensure_visible(actor, asset.access_labels, f"配图资产 {aid}")
    return apply_object_edit(
        store, engine, actor, task_id, obj_id, base_version, reason=reason,
        new_asset_entries=entries,
        new_task_assets=sorted(set(upload_ids)) if upload_ids else None,
        **kwargs)


def split_object(store, engine: Engine, actor, task_id: str, obj_id: str,
                 base_version: int, *, head_title: str, tail_title: str,
                 body_head: str, body_tail: str,
                 head_image_refs: list[str]) -> tuple[ObjectVersion, ObjectVersion]:
    """拆分内容单元为两张卡片：来源双方继承、配图显式归属（并集守恒）、
    scope 内流程引用展开为（上）（下）连续两条。流程对象不支持拆分。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, obj_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：对象 {obj_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（请刷新后重试）")
    base = _base_or_fail(store, obj_id, base_version)
    if base.otype == ObjectType.PROCESS:
        raise BrflowError(
            "流程对象不支持拆分（步骤顺序属流程关系）；请使用流程步骤重排或内容修订")
    ensure_visible(actor, base.access_labels, f"对象 {obj_id} v{base_version}")
    head_refs = list(head_image_refs)
    unknown = [r for r in head_refs if r not in base.image_refs]
    if unknown:
        raise ReferenceValidationError(
            f"配图归属无效（不在原对象配图列表）：{unknown}")
    tail_refs = [r for r in base.image_refs if r not in head_refs]
    head_hashes = _asset_hashes_or_fail(store, head_refs)
    tail_hashes = _asset_hashes_or_fail(store, tail_refs)

    def _make(oid: str, title: str, body: str, refs: list[str],
              hashes: dict[str, str]) -> tuple[ObjectVersion, str]:
        version = ObjectVersion(
            object_id=oid, version=1, otype=base.otype, title=title, body=body,
            image_refs=list(refs), applicability=dict(base.applicability),
            source_refs=_copy_sources(base),
            access_labels=list(base.access_labels),
            review_state=ReviewState.PENDING_REVIEW,
            revision_of={"object_id": obj_id, "version": base_version},
            created_in_task=base.created_in_task)
        content_hash = canonical_hash(object_content_payload(version, hashes))
        return version, content_hash

    head_id, tail_id = ids.new_object_id(), ids.new_object_id()
    head, head_hash = _make(head_id, head_title, body_head, head_refs, head_hashes)
    tail, tail_hash = _make(tail_id, tail_title, body_tail, tail_refs, tail_hashes)

    def apply(conn, scope_now: dict) -> dict:
        _ensure_scope_baseline(scope_now, [(obj_id, base_version)])
        store.insert_object_in_conn(conn, head, head_hash)
        store.insert_object_in_conn(conn, tail, tail_hash)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions.pop(obj_id, None)
        versions[head.object_id] = 1
        versions[tail.object_id] = 1
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations, actor=actor,
            replace_map={(obj_id, base_version): [(head.object_id, 1),
                                                  (tail.object_id, 1)]},
            created={(head.object_id, 1), (tail.object_id, 1)})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id, action="workbench_split_applied",
                     entity_type="object", entity_id=obj_id,
                     entity_version=base_version, task_id=task_id,
                     details={"head": head.object_id, "tail": tail.object_id,
                              "channel": "workbench", "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return head, tail


def merge_objects(store, engine: Engine, actor, task_id: str,
                  first: tuple[str, int], second: tuple[str, int], *,
                  title: str) -> ObjectVersion:
    """合并两张卡片：正文顺序拼接、图片/来源并集、适用条件不一致时不合并条件
    （置空 + 事件记录，不编造）；scope 内流程引用合并为单一引用（首次出现位置）。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    (a_id, a_ver), (b_id, b_ver) = first, second
    if a_id == b_id:
        raise BrflowError("不能合并同一对象")
    scope = dict(store.get_task(task_id).scope or {})
    for oid, ver in ((a_id, a_ver), (b_id, b_ver)):
        current = _scope_version(scope, oid)
        if current != ver:
            raise StateTransitionError(
                f"版本冲突：对象 {oid} 当前有效版本为 v{current}，提交基于 "
                f"v{ver}（请刷新后重试）")
    base_a = _base_or_fail(store, a_id, a_ver)
    base_b = _base_or_fail(store, b_id, b_ver)
    if base_a.otype != base_b.otype:
        raise BrflowError(
            f"合并对象类型不一致：{base_a.otype.value} vs {base_b.otype.value}")
    if base_a.otype == ObjectType.PROCESS:
        raise BrflowError("流程对象不支持合并（流程关系请使用步骤重排/内容修订）")
    ensure_visible(actor, base_a.access_labels, f"对象 {a_id} v{a_ver}")
    ensure_visible(actor, base_b.access_labels, f"对象 {b_id} v{b_ver}")
    if set(base_a.access_labels) != set(base_b.access_labels):
        # OBS-M-014：ANY 标签语义下，取任一方标签都会以一方可见范围暴露另一方
        # 内容——先明确拒绝，不取并集冒充"双方均可见"
        raise BrflowError(
            f"合并对象的权限标签集合不一致（{sorted(base_a.access_labels)} vs "
            f"{sorted(base_b.access_labels)}）：合并会以其中一方的可见范围暴露"
            "另一方内容，已明确拒绝；不同标签对象请分别修订或转人工确认")

    applicability = dict(base_a.applicability)
    applicability_conflict = base_a.applicability != base_b.applicability
    if applicability_conflict:
        applicability = {}  # 条件不一致：不合并、不编造，事件记录转人工
    body = (base_a.body.rstrip() + "\n\n" + base_b.body).strip()
    if not base_a.body.strip():
        body = base_b.body.strip()
    elif not base_b.body.strip():
        body = base_a.body.strip()
    image_refs = list(base_a.image_refs)
    for ref in base_b.image_refs:
        if ref not in image_refs:
            image_refs.append(ref)
    sources = _copy_sources(base_a)
    seen = {(s.document_id, canonical_hash(s.locator), s.excerpt_hash)
            for s in sources}
    for s in base_b.source_refs:
        key = (s.document_id, canonical_hash(s.locator), s.excerpt_hash)
        if key not in seen:
            sources.append(SourceRef(**s.model_dump()))
            seen.add(key)
    merged_id = ids.new_object_id()
    merged = ObjectVersion(
        object_id=merged_id, version=1, otype=base_a.otype, title=title,
        body=body, image_refs=image_refs, applicability=applicability,
        source_refs=sources, access_labels=list(base_a.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": a_id, "version": a_ver,
                     "merged_with": {"object_id": b_id, "version": b_ver}},
        created_in_task=base_a.created_in_task)
    merged_hash = canonical_hash(object_content_payload(
        merged, _asset_hashes_or_fail(store, merged.image_refs)))

    def apply(conn, scope_now: dict) -> dict:
        _ensure_scope_baseline(scope_now, [(a_id, a_ver), (b_id, b_ver)])
        store.insert_object_in_conn(conn, merged, merged_hash)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions.pop(a_id, None)
        versions.pop(b_id, None)
        versions[merged.object_id] = 1
        versions, relations = _rewrite_scope_flows(
            store, conn, versions, relations, actor=actor,
            coalesce={"targets": {(a_id, a_ver), (b_id, b_ver)},
                      "to": (merged.object_id, 1)},
            created={(merged.object_id, 1)})
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id, action="workbench_merge_applied",
                     entity_type="object", entity_id=merged.object_id,
                     entity_version=1, content_hash=merged_hash, task_id=task_id,
                     details={"merged": [a_id, b_id],
                              "applicability_conflict": applicability_conflict,
                              "channel": "workbench", "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return merged


def reorder_flow_steps(store, engine: Engine, actor, task_id: str, flow_id: str,
                       base_version: int, step_object_ids: list[str]) -> ObjectVersion:
    """流程步骤重排：生成新流程版本（顺序属流程关系），scope 同步；
    只能重排现有步骤（不能增删）；不改步骤自身版本；重复条件化引用的流程
    （同一步骤多条件出现）无法用对象列表表达 → 明确拒绝。"""
    require_role(actor, Role.REVIEWER, Role.ADMIN)
    _require_editable_task(store, task_id)
    scope = dict(store.get_task(task_id).scope or {})
    current = _scope_version(scope, flow_id)
    if current != base_version:
        raise StateTransitionError(
            f"版本冲突：流程 {flow_id} 当前有效版本为 v{current}，提交基于 "
            f"v{base_version}（请刷新后重试）")
    base = _base_or_fail(store, flow_id, base_version)
    if base.otype != ObjectType.PROCESS:
        raise BrflowError(f"对象 {flow_id} 不是流程，步骤重排仅适用于流程")
    ensure_visible(actor, base.access_labels, f"流程 {flow_id} v{base_version}")
    rels = store.get_flow_relations(flow_id, base_version)
    by_obj: dict[str, FlowStepRef] = {}
    for r in rels:
        if r.step_object_id in by_obj:
            raise BrflowError(
                "流程含同一步骤的重复条件化引用，整体重排无法表达条件差异；"
                "请逐条修订该流程关系")
        by_obj[r.step_object_id] = r
    # OBS-M-017 补充⑤：统一基准关系校验（rels 已读出，不重复读取）——吻合
    # （含已确认的空）才放行；哈希缺失或不匹配（全缺/部分缺失）拒绝重排，
    # 不把残缺构成重写成带新哈希的新当前版本。
    if not _base_relations_verified(store, flow_id, base_version, rels):
        raise _flow_relations_refusal(store, actor, flow_id, base_version)

    requested = list(step_object_ids)
    if (sorted(requested) != sorted(by_obj)
            or len(set(requested)) != len(requested)):
        raise BrflowError(
            "重排列表与流程当前步骤集合不一致（只能重排现有步骤，不能增删）")
    # OBS-M-013：写入任何新版本前，逐 (步骤, 版本) 校验存在性与当前 actor 可见性
    # （可见流程可能引用受限步骤；复用既有资源可见性检查，默认拒绝）
    for sid in requested:
        sver = by_obj[sid].step_version
        step_base = _base_or_fail(store, sid, sver)
        ensure_visible(actor, step_base.access_labels, f"步骤 {sid} v{sver}")
    new_flow_ver = _next_version(store, flow_id)
    steps = [FlowStepRef(flow_object_id=flow_id, flow_version=new_flow_ver,
                         step_object_id=obj,
                         step_version=by_obj[obj].step_version,
                         position=pos,
                         conditions=dict(by_obj[obj].conditions))
             for pos, obj in enumerate(requested, start=1)]
    new_flow = ObjectVersion(
        object_id=flow_id, version=new_flow_ver, otype=base.otype,
        title=base.title, body=base.body, image_refs=list(base.image_refs),
        applicability=dict(base.applicability), source_refs=_copy_sources(base),
        access_labels=list(base.access_labels),
        review_state=ReviewState.PENDING_REVIEW,
        revision_of={"object_id": flow_id, "version": base_version},
        created_in_task=base.created_in_task)
    content_hash = canonical_hash(object_content_payload(
        new_flow, _asset_hashes_or_fail(store, new_flow.image_refs),
        relation_snapshot=[s.model_dump() for s in steps]))

    def apply(conn, scope_now: dict) -> dict:
        _ensure_scope_baseline(scope_now, [(flow_id, base_version)])
        store.insert_object_in_conn(conn, new_flow, content_hash)
        store.replace_flow_relations_in_conn(conn, flow_id, new_flow_ver, steps)
        versions = dict(scope_now.get("object_versions") or {})
        relations = dict(scope_now.get("relations") or {})
        versions[flow_id] = new_flow_ver
        relations[flow_id] = new_flow_ver
        new_scope = dict(scope_now)
        new_scope["object_versions"] = versions
        new_scope["relations"] = relations
        append_event(conn, actor=actor.user_id,
                     action="workbench_flow_reordered",
                     entity_type="object", entity_id=flow_id,
                     entity_version=new_flow_ver, content_hash=content_hash,
                     task_id=task_id,
                     details={"base_version": base_version,
                              "order": requested, "channel": "workbench",
                              "approval_required": False})
        return new_scope

    _cas_commit(store, engine, task_id, apply)
    return new_flow
