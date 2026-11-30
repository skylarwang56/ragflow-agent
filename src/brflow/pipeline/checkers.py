import difflib

from ..models.assets import VisionUnderstanding
from ..models.enums import (FindingKind, FindingResolution, FindingSeverity)
from ..models.review import Finding
from ..storage import ids


def _similar(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, a.strip(), b.strip()).ratio() >= 0.85


def run_checks(task_id, parsed: dict,
               understandings: list[VisionUnderstanding],
               drafts: list[dict]) -> tuple[list[Finding], set[str]]:
    """纯函数：仅生成 Findings 与 needs_context 资产集合，永不自动改写、不落库
    （落库由 Task 11 在同事务完成；needs_context 集合由调用方处理状态转换）。"""
    findings: list[Finding] = []
    needs_context: set[str] = set()
    for u in understandings:
        if u.conflict_detected:
            findings.append(Finding(
                finding_id=ids.new_finding_id(), task_id=task_id,
                kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=u.asset_id,
                evidence={"ocr_text": u.ocr_text, "vision_description": u.description,
                          "source_locator": u.source_locator, "context_ref": u.context_ref,
                          "rule": "视觉描述与 OCR/上下文冲突，转人工确认"}))
        if u.context_ref.get("section_id") is None or u.context_ref.get("uncertainties"):
            findings.append(Finding(
                finding_id=ids.new_finding_id(), task_id=task_id,
                kind=FindingKind.MISSING_CONTEXT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=u.asset_id,
                evidence={"rule": "图片上下文缺失或模型标记不确定，转人工确认",
                          "uncertainties": u.context_ref.get("uncertainties", [])}))
            needs_context.add(u.asset_id)
    for i in range(len(drafts)):
        for j in range(i + 1, len(drafts)):
            a, b = drafts[i], drafts[j]
            if _similar(a.get("title", "") + a.get("body", ""), b.get("title", "") + b.get("body", "")):
                same_cond = a.get("applicability") == b.get("applicability")
                if not same_cond:
                    # 相似但条件不同：阻断并明确"不得自动合并"（AGENTS.md §3）
                    findings.append(Finding(
                        finding_id=ids.new_finding_id(), task_id=task_id,
                        kind=FindingKind.VERSION_CONFLICT, severity=FindingSeverity.BLOCKING,
                        subject_type="draft", subject_id=f"draft[{i}]~draft[{j}]",
                        subject_labels=[_draft_labels(a), _draft_labels(b)],
                        evidence={"draft_a": a.get("title"), "draft_b": b.get("title"),
                                  "applicability_a": a.get("applicability"),
                                  "applicability_b": b.get("applicability"),
                                  "rule": "相似但条件不同，不得自动合并"}))
                # 相似候选成对报告：条件相同仅提示（info），条件不同同时给出候选对供人工对照
                findings.append(Finding(
                    finding_id=ids.new_finding_id(), task_id=task_id,
                    kind=FindingKind.DUPLICATE_CANDIDATE, severity=FindingSeverity.INFO,
                    subject_type="draft", subject_id=f"draft[{i}]~draft[{j}]",
                    subject_labels=[_draft_labels(a), _draft_labels(b)],
                    evidence={"draft_a": a.get("title"), "draft_b": b.get("title"),
                              "applicability_a": a.get("applicability"),
                              "applicability_b": b.get("applicability"),
                              "rule": "相似候选，仅提示，不自动合并"}))
    return findings, needs_context


def _draft_labels(draft: dict) -> list:
    """草稿资源标签（配对映射持久化用）；缺失/畸形记空列表——空标签在
    可见性判定中等价"不可见"（默认拒绝），与 stage_results 回退语义一致。"""
    labels = draft.get("access_labels") if isinstance(draft, dict) else None
    return list(labels) if isinstance(labels, list) else []


def check_flow_completeness(flow_id, flow_version, locked_versions: dict,
                            approved_keys: set, visible_keys: set) -> list[dict]:
    """返回缺项列表：locked_versions 为流程版本锁定的 {step_obj: step_ver}。
    不可见的步骤不泄漏对象 ID；未批准的给出 (object_id, version) 供上游补审。"""
    missing = []
    for step_id, ver in sorted(locked_versions.items()):
        key = (step_id, ver)
        if key not in visible_keys:
            missing.append({"step_object_id": None, "reason": "no_permission"})
        elif key not in approved_keys:
            missing.append({"step_object_id": step_id, "version": ver, "reason": "not_approved"})
    return missing
