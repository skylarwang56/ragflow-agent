"""首轮疑点映射（A 交付，C 接线；frozen-contract.md §1）。

冻结签名（改签名先报 M）：
    collect_object_hints(store, task_id, actor) -> dict[str, list[dict]]

语义与边界：
- 纯映射：只读 store，不写库、不改状态、不调用模型；同一输入两次调用结果一致。
- 权限默认拒绝（AGENTS §11.1）：任务/对象/资产不可解析/不可见 → 对应疑点一律
  不产出；actor 缺失 → {}。受限章节的 boundary_warnings 沿用 GET result 的
  保守判据（该章节全部载荷对象与 scope 对象均可见才外显），受限标题/步骤名
  不得从 hint 通道泄漏。
- 信号源（全部复用既有数据，不新增模型检查/返修/人工处置依赖）：
  1) VisionUnderstanding.conflict_detected        → ocr_vision_conflict
  2) VisionUnderstanding.context_ref.uncertainties → image_context_uncertain
  3) 理解行缺失时的同主体 Finding 回退（OCR_VISION_CONFLICT / MISSING_CONTEXT）
     → 上述两码；无 uncertainties 且缺章节 → missing_context
  4) Finding MISSING_STEP / BATCH_ANOMALY（subject=object）→ boundary_uncertain
  5) parse payload boundary_warnings（按对象来源章节/段落绑定）→ boundary_uncertain
- 证据定位：资产类信号绑定到"引用该资产的对象"；多对象引用时按
  context_ref 文档域与章节收窄，仍不能唯一定位 → 仅内部日志，不外显
  （同图不同上下文不串框；缺可靠关联留内部记录）。
- DUPLICATE_CANDIDATE / VERSION_CONFLICT 为 draft 配对 finding，draft→对象
  映射未持久化，缺可靠关联 → 内部日志，不外显（既有 findings 通道照常展示）。
- 兼容：旧任务/无信号任务 → {}（C 以 hints.get(object_id, []) 接线）；
  本返回值仅含非空条目。

hint 形状（wire 契约见 frozen-contract.md §1）：
    {"code": str, "message": str, "asset_id"?: str, "source_version"?: int}
source_version = 信号生成时对象版本（首轮=1；finding.subject_version 优先）。
"""
from __future__ import annotations

import logging

from ..auth.service import can_see
from ..models.enums import FindingKind, FindingResolution, ObjectType
from ..models.objects import ObjectVersion
from ..pipeline.longtext.blocks import build_source_blocks

logger = logging.getLogger("brflow.object_hints")

# hints.code 初始词汇表（开放扩展；B 只按 message 原文渲染，不依赖 code 细分样式）
CODE_IMAGE_CONTEXT_UNCERTAIN = "image_context_uncertain"
CODE_OCR_VISION_CONFLICT = "ocr_vision_conflict"
CODE_MISSING_CONTEXT = "missing_context"
CODE_BOUNDARY_UNCERTAIN = "boundary_uncertain"

_ASSET_FINDING_KINDS = (FindingKind.OCR_VISION_CONFLICT, FindingKind.MISSING_CONTEXT)
_OBJECT_FINDING_KINDS = (FindingKind.MISSING_STEP, FindingKind.BATCH_ANOMALY)
_SECTION_LEVEL_OTYPES = (ObjectType.PROCESS, ObjectType.SECTION)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _DocIndex:
    """单文档解析载荷的确定性索引（对象→章节解析用；构建失败按不可解析处理）。"""

    def __init__(self, doc_id: str, payload: dict):
        self.doc_id = doc_id
        self.payload = payload if isinstance(payload, dict) else {}
        self.po_by_key: dict[str, str] = {}
        self.para_by_index: dict[int, str | None] = {}
        self.sec_payload_labels: dict[str, list] = {}
        self._blocks_built = False
        self.blocks_by_id: dict[str, str] = {}
        for obj in self.payload.get("proposed_objects") or []:
            if not isinstance(obj, dict):
                continue
            src = obj.get("source") if isinstance(obj.get("source"), dict) else {}
            sid = src.get("section_id")
            if not (isinstance(sid, str) and sid):
                continue
            # 章节保守可见性判据用（与 web.routes._section_visible 同口径的原始材料）
            self.sec_payload_labels.setdefault(sid, []).append(obj.get("access_labels"))
            key = obj.get("key")
            if isinstance(key, str) and key and key not in self.po_by_key:
                self.po_by_key[key] = sid
            loc = src.get("locator") if isinstance(src.get("locator"), dict) else {}
            pidx = loc.get("paragraph_index")
            if _is_int(pidx):
                if pidx in self.para_by_index and self.para_by_index[pidx] != sid:
                    self.para_by_index[pidx] = None  # 段落定位歧义 → 弃用（默认拒绝）
                else:
                    self.para_by_index.setdefault(pidx, sid)

    def block_section(self, block_id: str) -> str | None:
        """批次路径：块 ID → 章节来源（build_source_blocks 对同一载荷确定性可重算）。"""
        if not self._blocks_built:
            self._blocks_built = True
            try:
                self.blocks_by_id = {
                    b["block_id"]: b["section_id"] for b in build_source_blocks(self.payload)
                    if isinstance(b.get("block_id"), str)
                    and isinstance(b.get("section_id"), str) and b["section_id"]}
            except Exception as exc:  # 载荷形不支持重算 → 该定位路径不可解析（默认拒绝）
                logger.info("来源块索引重算失败，块定位按不可解析处理：doc=%s err=%s",
                            self.doc_id, exc)
                self.blocks_by_id = {}
        return self.blocks_by_id.get(block_id)


def _doc_index(store, doc_id: str, cache: dict) -> _DocIndex | None:
    if doc_id not in cache:
        doc = store.get_document(doc_id)
        cache[doc_id] = _DocIndex(doc_id, doc.parse_payload or {}) if doc is not None else None
    return cache[doc_id]


def _ref_sections(index: _DocIndex | None, locator) -> set[str]:
    """按 locator 形态解析来源章节集合（全部确定性；解析不出 → 空集）。"""
    if index is None or not isinstance(locator, dict):
        return set()
    out: set[str] = set()
    for k in ("section", "section_id"):  # 演示/旧载荷直接形
        v = locator.get(k)
        if isinstance(v, str) and v:
            out.add(v)
    if locator.get("type") == "docx_block":  # 长文批次路径
        bid = locator.get("block_id")
        if isinstance(bid, str) and bid:
            sid = index.block_section(bid)
            if sid:
                out.add(sid)
        okey = locator.get("owner_key")
        if isinstance(okey, str) and okey:
            sid = index.po_by_key.get(okey)
            if sid:
                out.add(sid)
    pidx = locator.get("paragraph_index")  # P1 单文档路径：段落唯一切分
    if _is_int(pidx):
        sid = index.para_by_index.get(pidx)
        if sid:
            out.add(sid)
    return out


def _ref_paragraphs(obj: ObjectVersion, doc_id: str) -> set[int]:
    out = set()
    for ref in obj.source_refs or []:
        if ref.document_id != doc_id:
            continue
        locator = ref.locator if isinstance(ref.locator, dict) else {}
        if _is_int(locator.get("paragraph_index")):
            out.add(locator["paragraph_index"])
    return out


def collect_object_hints(store, task_id: str, actor) -> dict[str, list[dict]]:
    """任务当前 scope 的对象疑点映射（object_id → hints，仅含非空条目）。

    权限默认拒绝：actor 缺失、任务缺失、对象行缺失或对操作者不可见 → 不产出。
    见模块 docstring 的信号源与定位规则。
    """
    if actor is None:
        return {}
    task = store.get_task(task_id)
    if task is None:
        return {}
    entries = (task.scope or {}).get("object_versions") or {}
    if not entries:
        return {}

    # scope 全部可解析对象（含不可见——章节保守可见性判据需要）+ 可见子集
    all_objs: dict[str, ObjectVersion] = {}
    visible: dict[str, ObjectVersion] = {}
    for oid, ver in entries.items():
        obj = store.get_object(oid, ver)
        if obj is None:
            logger.info("疑点映射：scope 对象版本不可解析，按默认拒绝跳过：%s v%s", oid, ver)
            continue
        all_objs[oid] = obj
        if can_see(actor, obj.access_labels):
            visible[oid] = obj
    if not visible:
        return {}

    # 对象 → {文档: 来源章节集合}（确定性解析，一次构建）
    doc_cache: dict[str, _DocIndex | None] = {}
    docs_of: dict[str, set[str]] = {}
    sections_of: dict[str, dict[str, set[str]]] = {}
    for oid, obj in all_objs.items():
        docs: set[str] = set()
        secs: dict[str, set[str]] = {}
        for ref in obj.source_refs or []:
            doc_id = ref.document_id
            if not (isinstance(doc_id, str) and doc_id):
                continue
            docs.add(doc_id)
            sids = _ref_sections(_doc_index(store, doc_id, doc_cache), ref.locator)
            if sids:
                secs.setdefault(doc_id, set()).update(sids)
        docs_of[oid], sections_of[oid] = docs, secs

    hints: dict[str, list[dict]] = {oid: [] for oid in visible}
    und_by_asset = _hints_from_understandings(store, task_id, actor, visible,
                                              docs_of, sections_of, hints)
    _hints_from_findings(store, task_id, actor, visible, docs_of, sections_of,
                         und_by_asset, hints)
    _hints_from_boundary_warnings(store, task_id, actor, doc_cache, all_objs,
                                  visible, docs_of, sections_of, hints)
    return {oid: hs for oid, hs in hints.items() if hs}


# ---------------------------------------------------------------- 定位与信号

def _locate_asset_objects(asset_id: str, ctx: dict, visible, docs_of, sections_of) -> list[str]:
    """证据定位：引用该资产的对象 → 文档域收窄 → 章节收窄；必须唯一命中。"""
    refs = [oid for oid, obj in visible.items() if asset_id in obj.image_refs]
    if not refs:
        return []
    doc_id = ctx.get("document_id")
    if isinstance(doc_id, str) and doc_id:
        same = [oid for oid in refs if doc_id in docs_of[oid]]
        if not same:
            return []  # 证据属其他文档，引用对象全部来自别的文档 → 不定位（不串框）
        refs = same
    sec = ctx.get("section_id")
    if len(refs) > 1 and isinstance(sec, str) and sec:
        matched = [oid for oid in refs
                   if sec in _object_sections_in(sections_of[oid], doc_id)]
        if matched:
            refs = matched
    if len(refs) != 1:
        logger.info("疑点信号不能唯一定位对象，仅内部记录不外显：asset=%s 候选=%s",
                    asset_id, sorted(refs))
        return []
    return refs


def _object_sections_in(per_doc: dict[str, set[str]], doc_id) -> set[str]:
    """证据章节所属文档域内的章节集合（doc_id 未知时回退全部文档并集，仅用于收窄）。"""
    if isinstance(doc_id, str) and doc_id:
        return per_doc.get(doc_id, set())
    union: set[str] = set()
    for sids in per_doc.values():
        union |= sids
    return union


def _hint(code: str, message: str, *, asset_id: str | None = None,
          source_version: int = 1) -> dict:
    hint = {"code": code, "message": message}
    if asset_id:
        hint["asset_id"] = asset_id
    if _is_int(source_version) and source_version > 0:
        hint["source_version"] = source_version
    return hint


def _asset_visible_or_log(store, actor, asset_id: str, why: str) -> bool:
    asset = store.get_asset(asset_id)
    if asset is None or not can_see(actor, asset.access_labels):
        logger.info("疑点信号引用的资产不可解析或不可见，默认拒绝：%s（%s）", asset_id, why)
        return False
    return True


def _hints_from_understandings(store, task_id, actor, visible, docs_of,
                               sections_of, hints) -> dict[str, object]:
    """理解通道：conflict → ocr_vision_conflict；uncertainties → image_context_uncertain；
    缺章节 → missing_context（同一条理解只出一条，避免同因双标）。"""
    latest: dict[str, object] = {}
    for u in reversed(store.understandings_for_task(task_id)):
        latest.setdefault(u.asset_id, u)  # created_at+rowid 升序 → 首见=最新
    for asset_id, u in latest.items():
        if not _asset_visible_or_log(store, actor, asset_id, "understanding"):
            continue
        ctx = u.context_ref if isinstance(u.context_ref, dict) else {}
        located = _locate_asset_objects(asset_id, ctx, visible, docs_of, sections_of)
        if not located:
            continue
        uncertainties = [x for x in (ctx.get("uncertainties") or [])
                         if isinstance(x, str) and x.strip()] \
            if isinstance(ctx.get("uncertainties"), list) else []
        if u.conflict_detected:
            hints[located[0]].append(_hint(
                CODE_OCR_VISION_CONFLICT,
                f"OCR 文字与图片理解存在冲突，需人工核对：{u.description}",
                asset_id=asset_id))
        elif uncertainties:
            hints[located[0]].append(_hint(
                CODE_IMAGE_CONTEXT_UNCERTAIN,
                "图片上下文不确定：" + "；".join(uncertainties), asset_id=asset_id))
        elif ctx.get("section_id") is None:
            hints[located[0]].append(_hint(
                CODE_MISSING_CONTEXT,
                "图片缺少章节上下文：无法确定图片归属，请核对配图位置", asset_id=asset_id))
    return latest


def _hints_from_findings(store, task_id, actor, visible, docs_of, sections_of,
                         und_by_asset, hints) -> None:
    """Finding 通道：理解行缺失时的资产类回退 + 绑定对象的结构异常；
    draft 配对等缺可靠对象关联的主体仅内部记录（findings 通道照常展示）。"""
    for f in store.findings_for_task(task_id):
        if f.resolution != FindingResolution.OPEN:
            continue  # 已决议疑点不再作为首轮提示外显
        if f.subject_type == "asset" and f.kind in _ASSET_FINDING_KINDS:
            if f.subject_id in und_by_asset:
                continue  # 理解行存在 → 理解通道已覆盖，避免同因双标
            if not _asset_visible_or_log(store, actor, f.subject_id, "finding"):
                continue
            evidence = f.evidence if isinstance(f.evidence, dict) else {}
            ctx = evidence.get("context_ref") if isinstance(
                evidence.get("context_ref"), dict) else {}
            located = _locate_asset_objects(f.subject_id, ctx, visible,
                                            docs_of, sections_of)
            if not located:
                continue
            if f.kind == FindingKind.OCR_VISION_CONFLICT:
                message = ("OCR 文字与图片理解存在冲突，需人工核对："
                           + str(evidence.get("vision_description")
                                 or evidence.get("rule") or "详见发现记录"))
                hints[located[0]].append(_hint(CODE_OCR_VISION_CONFLICT,
                                               message, asset_id=f.subject_id))
            else:
                uncertainties = [x for x in (evidence.get("uncertainties") or [])
                                 if isinstance(x, str) and x.strip()]
                suffix = ("：" + "；".join(uncertainties)) if uncertainties else ""
                hints[located[0]].append(_hint(
                    CODE_MISSING_CONTEXT,
                    "图片上下文缺失或不确定，请核对配图位置" + suffix,
                    asset_id=f.subject_id))
        elif f.subject_type == "object" and f.kind in _OBJECT_FINDING_KINDS:
            oid = f.subject_id
            if oid not in visible:
                logger.info("结构异常 finding 绑定的对象不可见，默认拒绝：%s", oid)
                continue
            evidence = f.evidence if isinstance(f.evidence, dict) else {}
            if f.kind == FindingKind.MISSING_STEP:
                message = ("流程关系不完整：引用的步骤未能建立关系（疑似缺失步骤），"
                           "请核对流程划分")
            else:
                message = f"长文划分结构存疑（{evidence.get('code') or f.kind.value}），请人工核对"
            hints[oid].append(_hint(CODE_BOUNDARY_UNCERTAIN, message,
                                    source_version=f.subject_version or 1))
        else:
            logger.info("疑点 finding 缺可靠对象关联，仅内部记录不外显：kind=%s subject=%s:%s",
                        f.kind.value, f.subject_type, f.subject_id)


def _section_fully_visible(store, actor, index: _DocIndex, sid: str,
                           all_objs, visible, sections_of, doc_id: str) -> bool:
    """章节保守可见性（与 web.routes._section_visible 同口径并叠加 scope 侧）：
    该章节全部载荷对象标签与全部 scope 对象均对操作者可见才放行；任一不可见/
    不可解析 → False（受限文字不得从警告通道泄漏）。"""
    payload_items = index.sec_payload_labels.get(sid)
    if not payload_items:
        return False
    for labels in payload_items:
        if not (isinstance(labels, list) and labels and can_see(actor, list(labels))):
            return False
    for oid, obj in all_objs.items():
        if sid in sections_of.get(oid, {}).get(doc_id, set()) and oid not in visible:
            return False
    return True


def _locate_warning_target(warning: dict, sid: str, doc_id: str,
                           visible, docs_of, sections_of) -> str | None:
    """警告绑定目标：段落精确命中 → 章节级对象（process/section 优先唯一，其次
    恰一对象）；都无法唯一定位 → None（仅内部记录）。"""
    in_section = [oid for oid in visible
                  if doc_id in docs_of[oid] and sid in sections_of[oid].get(doc_id, set())]
    pidx = warning.get("paragraph_index")
    if _is_int(pidx):
        hits = [oid for oid in in_section
                if _ref_paragraphs(visible[oid], doc_id) == {pidx}]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            logger.info("边界警告段落定位歧义，仅内部记录：doc=%s section=%s para=%s",
                        doc_id, sid, pidx)
            return None
    level = [oid for oid in in_section if visible[oid].otype in _SECTION_LEVEL_OTYPES]
    if len(level) == 1:
        return level[0]
    if len(in_section) == 1:
        return in_section[0]
    logger.info("边界警告无法唯一定位对象，仅内部记录：doc=%s section=%s 候选=%s",
                doc_id, sid, sorted(in_section))
    return None


def _hints_from_boundary_warnings(store, task_id, actor, doc_cache, all_objs,
                                  visible, docs_of, sections_of, hints) -> None:
    """载荷 boundary_warnings → boundary_uncertain（消息保留警告原文）。"""
    task = store.get_task(task_id)
    for doc_id in task.document_ids or []:
        if not (isinstance(doc_id, str) and doc_id):
            continue
        index = _doc_index(store, doc_id, doc_cache)
        if index is None:
            continue
        warnings = index.payload.get("boundary_warnings")
        if not isinstance(warnings, list):
            continue
        for w in warnings:
            if not isinstance(w, dict):
                continue
            message = w.get("message")
            sid = w.get("section_id")
            if not (isinstance(message, str) and message.strip()
                    and isinstance(sid, str) and sid):
                continue
            if not _section_fully_visible(store, actor, index, sid, all_objs,
                                          visible, sections_of, doc_id):
                logger.info("边界警告涉及受限章节，保守不外显：doc=%s section=%s",
                            doc_id, sid)
                continue
            target = _locate_warning_target(w, sid, doc_id, visible, docs_of, sections_of)
            if target is None:
                continue
            hints[target].append(_hint(CODE_BOUNDARY_UNCERTAIN, message))
