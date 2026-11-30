"""图文证据一致性服务（P2 会话 B；唯一写入者：B）。

职责（P2 计划 §5 + 验收清单 §2，M.md p2-contracts-v1）：
- 由既有 VisionUnderstanding + Finding（P1 产物）确定性推导五态核对状态：
  未检查 / 不确定待确认 / 来源冲突 / 机器提示一致 / 检查失败；
- 产出可渲染证据记录：绑定 asset/object/source 的版本与哈希，含原文/图注摘录、
  视觉观察或 OCR、简明差异、来源定位、适配器与提示词（未知如实 None，不编造）；
- 处置记录构造与有效性判定：使用冻结 CheckDisposition 与 ALLOWED_DISPOSITIONS，
  处置绑定 basis_hashes，内容修订（哈希变化）→ 处置失效（读取侧按哈希判定，
  不静默沿用旧行）；
- 处置持久化端口 + 文件形态实现（同 FileBatchStore 先例；无新数据库迁移，
  M 可替换实现接入 storage/*）。

诚实边界（AGENTS.md §3/§5）：
- 机器提示一致 ≠ 人工确认一致（CONFIRMED_CONSISTENT 无处置入口，人工确认走
  既有 approve；STATUS_CN 明确标注"待人工确认"）；
- 检查失败不是通过：CHECK_FAILED 禁 keep_with_note，页面不得显示绿色；
- 缺失/畸形证据路径默认拒绝：资产记录缺失→检查失败；仅存量 finding 也如实
  呈现，不静默丢弃、不冒充一致；
- 本模块不调用任何模型、不改写对象/图片、不解消冲突（转人工）。
"""
from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from ..errors import ContractError
from ..hashing import canonical_hash, sha256_hex
from ..knowledge.contracts import (
    CONSISTENCY_STATUS_BY_FINDING_KIND,
    CheckDisposition,
    ConsistencyStatus,
)
from ..models.assets import Asset, VisionUnderstanding
from ..models.hashing import object_content_payload
from ..models.objects import ObjectVersion
from ..models.review import Finding

# 五态中文名（页面与 API 共用；机器一致必须带"待人工确认"字样）
STATUS_CN: dict[ConsistencyStatus, str] = {
    ConsistencyStatus.UNCHECKED: "未检查",
    ConsistencyStatus.PENDING_CONFIRM: "不确定（待人工确认）",
    ConsistencyStatus.SOURCE_CONFLICT: "来源冲突",
    ConsistencyStatus.CONFIRMED_CONSISTENT: "机器提示一致（待人工确认）",
    ConsistencyStatus.CHECK_FAILED: "检查失败",
}

_EXCERPT_MAX = 60
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _trunc(s: str, limit: int = _EXCERPT_MAX) -> str:
    s = (s or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _new_disposition_id() -> str:
    return f"dsp_{secrets.token_hex(4)}"


class AssetCheckEvidence(BaseModel):
    """单张配图（asset 主体）的可渲染证据记录（frozen，只读重建）。

    绑定：资产字节哈希、视觉理解内容哈希、引用对象 (object_id, version,
    内容哈希)、来源 document/section 定位。adapter/prompt 版本缺失如实 None。
    """

    model_config = ConfigDict(frozen=True)

    task_id: str
    subject_type: str = "asset"
    asset_id: str
    asset_sha256: str = ""
    und_id: str | None = None
    vision_content_sha256: str | None = None
    object_refs: list[dict] = []
    source_document_id: str | None = None
    source_section_id: str | None = None
    source_locator: dict = {}
    caption_or_body_excerpt: str = ""
    ocr_text: str | None = None
    vision_description: str = ""
    uncertainties: list[str] = []
    difference_summary: str = ""
    consistency_note: str = ""
    status: ConsistencyStatus
    finding_ids: list[str] = []
    check_error: str | None = None
    adapter: str = ""
    adapter_version: str = ""
    prompt_version: str | None = None
    model_identifier: str | None = None


def _status_from_findings(findings: list[Finding]) -> ConsistencyStatus | None:
    """冻结映射表推导状态；冲突 > 不确定；映射表外的 kind 属未知疑点 →
    转人工（PENDING_CONFIRM），不静默忽略。"""
    if not findings:
        return None
    statuses = []
    for f in findings:
        mapped = CONSISTENCY_STATUS_BY_FINDING_KIND.get(f.kind)
        statuses.append(mapped.value if mapped is not None else "unmapped")
    values = set(statuses)
    if ConsistencyStatus.SOURCE_CONFLICT.value in values:
        return ConsistencyStatus.SOURCE_CONFLICT
    if "unmapped" in values or ConsistencyStatus.PENDING_CONFIRM.value in values:
        return ConsistencyStatus.PENDING_CONFIRM
    return ConsistencyStatus.PENDING_CONFIRM


def _texts_and_notes(status: ConsistencyStatus, excerpt: str, ocr: str | None,
                     vision_description: str, uncertainties: list[str],
                     error: str | None) -> tuple[str, str]:
    """（简明差异, 一致性说明）——确定性生成，不引入业务判断。"""
    if status == ConsistencyStatus.SOURCE_CONFLICT:
        diff = (f"正文/图注写「{_trunc(excerpt) or '（空）'}」；"
                f"图片可见内容（OCR/视觉）为「{_trunc(ocr or vision_description) or '（空）'}」；"
                "两处来源含义不一致，转人工处置，不自动替换图片或改写原文")
        note = "存在来源冲突（需处置：保留原文+警示 / 修订后重查 / 留待人工）"
    elif status == ConsistencyStatus.PENDING_CONFIRM:
        why = "；".join(uncertainties) if uncertainties else "上下文缺失"
        diff = f"无法确定图文对应关系：{why}；不编造用途、授权条件或缺失步骤"
        note = "无法确定，转人工确认"
    elif status == ConsistencyStatus.CONFIRMED_CONSISTENT:
        diff = "图片可见内容与正文/图注未见冲突（模型提示一致，非人工确认）"
        note = "模型提示一致（非人工确认；人工确认走审核批准流程）"
    elif status == ConsistencyStatus.CHECK_FAILED:
        diff = f"检查未完成：{_trunc(error or '未知原因')}"
        note = "检查失败，不作为通过依据；必须重查 / 修订后重查 / 留待人工"
    else:
        diff = "尚未执行图文核对"
        note = "尚未检查"
    return diff, note


def build_asset_check_evidence(
    task_id: str,
    understandings: list[VisionUnderstanding],
    findings: list[Finding],
    assets: list[Asset],
    objects: list[ObjectVersion],
    *,
    source_map: dict[str, dict] | None = None,
    check_errors: dict[str, str] | None = None,
) -> list[AssetCheckEvidence]:
    """确定性构建每张配图的证据记录（纯函数，不落库、不调用模型）。

    source_map: asset_id → {excerpt, document_id, section_id,
    prompt_version?, model_identifier?}（路由侧从解析载荷组装）。
    check_errors: asset_id → 检查调用异常描述（模型404/超时等）→ CHECK_FAILED。
    同一资产多条理解时取最后一条（与 P1 读取侧 last-wins 语义一致）。
    """
    src_map = source_map or {}
    errs = check_errors or {}
    asset_map = {a.asset_id: a for a in assets}
    asset_hashes = {a.asset_id: a.sha256 for a in assets}

    # 对象 → 图片引用映射（内容白名单哈希，与导出语义一致）
    objects_by_asset: dict[str, list[dict]] = {}
    for obj in objects:
        content_sha = canonical_hash(object_content_payload(obj, asset_hashes))
        for aid in obj.image_refs:
            objects_by_asset.setdefault(aid, []).append(
                {"object_id": obj.object_id, "version": obj.version,
                 "content_sha256": content_sha})

    findings_by_asset: dict[str, list[Finding]] = {}
    for f in findings:
        if f.subject_type == "asset":
            findings_by_asset.setdefault(f.subject_id, []).append(f)

    und_by_asset: dict[str, VisionUnderstanding] = {}
    for u in understandings:  # 顺序遍历，后写覆盖（last-wins）
        und_by_asset[u.asset_id] = u

    ordered_ids: list[str] = []
    for a in assets:
        ordered_ids.append(a.asset_id)
    for aid in und_by_asset:
        if aid not in asset_map and aid not in ordered_ids:
            ordered_ids.append(aid)
    for aid in findings_by_asset:
        if aid not in ordered_ids:
            ordered_ids.append(aid)

    records: list[AssetCheckEvidence] = []
    for aid in ordered_ids:
        asset = asset_map.get(aid)
        und = und_by_asset.get(aid)
        src = src_map.get(aid, {})
        err = errs.get(aid)
        asset_findings = findings_by_asset.get(aid, [])

        if err:
            status = ConsistencyStatus.CHECK_FAILED
            error_text = err
        else:
            error_text = None
            mapped = _status_from_findings(asset_findings)
            if mapped is not None:
                status = mapped  # 已完成的检查结论如实呈现
            elif und is not None and asset is None:
                status = ConsistencyStatus.CHECK_FAILED
                error_text = "资产记录缺失，无法核对图片字节与证据（默认拒绝）"
            elif und is not None and (und.context_ref.get("uncertainties")
                                      or und.context_ref.get("section_id") is None):
                status = ConsistencyStatus.PENDING_CONFIRM
            elif und is not None:
                # OBS-B-004：观察证据（视觉描述/OCR）均为空时，机器没有依据下
                # "一致"结论——如实呈现不确定（待人工确认），结论不超出证据。
                if (und.description or "").strip() or (und.ocr_text or "").strip():
                    status = ConsistencyStatus.CONFIRMED_CONSISTENT
                else:
                    status = ConsistencyStatus.PENDING_CONFIRM
            elif asset is None:
                status = ConsistencyStatus.CHECK_FAILED
                error_text = "资产记录缺失，且无任何检查证据（默认拒绝）"
            else:
                status = ConsistencyStatus.UNCHECKED

        excerpt = str(src.get("excerpt", "") or "")
        if und is not None:
            ocr = und.ocr_text
            vision_description = und.description
            uncertainties = list(und.context_ref.get("uncertainties", []))
            adapter, adapter_version = und.adapter, und.adapter_version
            locator = dict(und.source_locator)
            und_id = und.und_id
            vision_sha = canonical_hash(und.model_dump())
        else:
            ocr = next((f.evidence.get("ocr_text") for f in asset_findings
                        if f.evidence.get("ocr_text") is not None), None)
            vision_description = next((f.evidence.get("vision_description") or ""
                                       for f in asset_findings
                                       if f.evidence.get("vision_description")), "")
            uncertainties = next((list(f.evidence.get("uncertainties", []))
                                  for f in asset_findings
                                  if f.evidence.get("uncertainties")), [])
            adapter = adapter_version = ""
            locator = {}
            und_id = None
            vision_sha = None

        diff, note = _texts_and_notes(status, excerpt, ocr, vision_description,
                                      uncertainties, error_text)
        records.append(AssetCheckEvidence(
            task_id=task_id, asset_id=aid,
            asset_sha256=asset.sha256 if asset else "",
            und_id=und_id, vision_content_sha256=vision_sha,
            object_refs=objects_by_asset.get(aid, []),
            source_document_id=(src.get("document_id")
                                or (locator.get("document_id") if locator else None)),
            source_section_id=(src.get("section_id")
                               or (locator.get("section_id") if locator else None)),
            source_locator=locator,
            caption_or_body_excerpt=excerpt,
            ocr_text=ocr, vision_description=vision_description,
            uncertainties=uncertainties,
            difference_summary=diff, consistency_note=note,
            status=status, finding_ids=[f.finding_id for f in asset_findings],
            check_error=error_text,
            adapter=adapter, adapter_version=adapter_version,
            prompt_version=src.get("prompt_version"),
            model_identifier=src.get("model_identifier")))
    return records


# ---- 处置：构造、依据哈希、有效性 ------------------------------------------


def build_basis_from_evidence(r: AssetCheckEvidence) -> dict[str, str]:
    """按证据记录当前内容构造处置依据哈希（键形见 M.md §3.2）。

    除内容绑定（asset/vision/object）外，同时绑定来源对照上下文
    （原文/图注摘录与来源定位）：处置针对"看过这段对照"做出，摘录或定位
    变化即上下文变化，必须重新处置（OBS-B-001 修复）。
    """
    basis: dict[str, str] = {}
    if r.asset_sha256:
        basis[f"asset:{r.asset_id}"] = r.asset_sha256
    if r.und_id and r.vision_content_sha256:
        basis[f"vision:{r.und_id}"] = r.vision_content_sha256
    for ref in r.object_refs:
        basis[f"object:{ref['object_id']}:v{ref['version']}"] = ref["content_sha256"]
    basis[f"source_excerpt:{r.asset_id}"] = sha256_hex(
        r.caption_or_body_excerpt.encode("utf-8"))
    basis[f"source_locator:{r.asset_id}"] = canonical_hash({
        "document_id": r.source_document_id, "section_id": r.source_section_id,
        "locator": r.source_locator})
    return basis


_CONTENT_KEY_PREFIXES = ("asset:", "vision:", "object:")


def record_check_disposition(*, subject_type: str, subject_id: str,
                             status: ConsistencyStatus, finding_ids: list[str],
                             action: str, note: str, decided_by: str,
                             decided_at: str,
                             basis: dict[str, str]) -> CheckDisposition:
    """构造处置记录：契约校验动作合法性。

    依据缺失拒绝：既不允许空依据，也不允许只有来源上下文而无任何内容绑定
    （无 asset/vision/object 哈希可绑定的证据不可处置，默认拒绝）。
    """
    if not basis:
        raise ContractError("检查依据缺失（无任何哈希可绑定），拒绝记录处置")
    if not any(k.startswith(_CONTENT_KEY_PREFIXES) for k in basis):
        raise ContractError(
            "检查依据缺少内容绑定（asset/vision/object 哈希均缺失），拒绝记录处置")
    return CheckDisposition(
        disposition_id=_new_disposition_id(),
        subject_type=subject_type, subject_id=subject_id, status=status,
        finding_ids=list(finding_ids), action=action, note=note,
        decided_by=decided_by, decided_at=decided_at, basis_hashes=dict(basis))


def disposition_validity(d: CheckDisposition,
                         current_basis: dict[str, str]) -> tuple[bool, str | None]:
    """按当前哈希判定处置是否仍有效（OBS-B-001 修复后校验完整集合）：
    - 处置声明的任一依据键缺失 → 失效；任一哈希不匹配 → 失效；
    - 当前依据出现处置未声明的新键（如新增引用对象）→ 上下文已变化，失效；
    - 全部键存在、值一致且无新增 → 有效。"""
    for key, want in d.basis_hashes.items():
        have = current_basis.get(key)
        if have is None:
            return False, f"依据 {key} 缺失或已变化，处置失效（需重新处置）"
        if have != want:
            return False, f"依据 {key} 哈希不匹配（内容已修订），处置失效（需重新处置）"
    added = sorted(set(current_basis) - set(d.basis_hashes))
    if added:
        return False, (f"出现新增依据 {added[0]}"
                       f"（共 {len(added)} 项未包含在原处置依据中），"
                       "上下文已变化，处置失效（需重新处置）")
    return True, None


def latest_disposition_by_subject(
        dispositions: list[CheckDisposition]) -> dict[tuple[str, str], CheckDisposition]:
    """按 (subject_type, subject_id) 取最新处置（decided_at 字典序；同刻取列表后者）。"""
    latest: dict[tuple[str, str], CheckDisposition] = {}
    for d in dispositions:  # 顺序遍历，后写覆盖；decided_at 更晚者也覆盖
        key = (d.subject_type, d.subject_id)
        cur = latest.get(key)
        if cur is None or d.decided_at >= cur.decided_at:
            latest[key] = d
    return latest


# ---- 处置持久化端口（文件形态；M 可替换为 storage/* 实现） ------------------


class DispositionStore:
    """处置持久化端口：按任务存取（文件/DB 由实现决定，M 接线时可选替换）。"""

    def save(self, task_id: str, d: CheckDisposition) -> None: ...

    def list(self, task_id: str) -> list[CheckDisposition]: ...


class JsonFileDispositionStore(DispositionStore):
    """任务级 JSON 文件存储：upsert by disposition_id（重试幂等）+ 原子写。

    路径：<root>/<task_id>.json。损坏文件拒绝读取（ContractError），不静默重置。
    """

    def __init__(self, root: Path | str):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        if not _TASK_ID_RE.match(task_id or ""):
            raise ValueError(f"非法任务标识：{task_id!r}")
        return self._root / f"{task_id}.json"

    def save(self, task_id: str, d: CheckDisposition) -> None:
        path = self._path(task_id)
        current = self.list(task_id)
        kept = [x for x in current if x.disposition_id != d.disposition_id]
        kept.append(d)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(
            {"dispositions": [x.model_dump() for x in kept]},
            ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def list(self, task_id: str) -> list[CheckDisposition]:
        """读取任务处置历史。

        OBS-B-002 修复：严格区分"文件不存在"（→ 空历史）与"文件已存在但
        结构无效"（→ 拒绝 ContractError）。已存在文件缺 dispositions 字段、
        类型不符或条目畸形时一律拒绝，不按空历史处理——否则后续保存会覆盖
        丢失处置历史。
        """
        path = self._path(task_id)
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
        try:
            raw = json.loads(text)
        except ValueError as e:
            raise ContractError(
                f"任务 {task_id} 的处置记录不是合法 JSON，拒绝读取"
                f"（请人工核查 {path}）：{e}")
        if not isinstance(raw, dict) or not isinstance(raw.get("dispositions"), list):
            raise ContractError(
                f"任务 {task_id} 的处置记录结构无效（须为含 dispositions 列表的"
                f"对象），拒绝读取、不按空历史处理（请人工核查 {path}）")
        try:
            return [CheckDisposition(**x) for x in raw["dispositions"]]
        except (TypeError, ValueError) as e:
            raise ContractError(
                f"任务 {task_id} 的处置记录条目无效，拒绝读取"
                f"（请人工核查 {path}）：{e}")
