from brflow.models.assets import VisionUnderstanding
from brflow.models.enums import FindingKind, FindingSeverity
from brflow.pipeline.checkers import run_checks
from brflow.storage import ids


def _u(asset_id, *, conflict=False, section="sec1"):
    return VisionUnderstanding(und_id=ids.new_und_id(), asset_id=asset_id, task_id="t",
                               context_ref={"section_id": section},
                               description="描述", ocr_text="文字", conflict_detected=conflict,
                               adapter="sim-vision", adapter_version="0.1.0")


def test_conflict_and_missing_context():
    us = [_u("ast_a", conflict=True), _u("ast_b", section=None)]
    findings, needs_ctx = run_checks("task_1", {"images": []}, us, [])
    kinds = {f.kind for f in findings}
    assert FindingKind.OCR_VISION_CONFLICT in kinds
    assert FindingKind.MISSING_CONTEXT in kinds
    assert all(f.severity == FindingSeverity.BLOCKING for f in findings)
    assert needs_ctx == {"ast_b"}
    ev = next(f for f in findings if f.kind == FindingKind.OCR_VISION_CONFLICT).evidence
    assert "ocr_text" in ev and "vision_description" in ev


def test_duplicate_candidate_vs_version_conflict():
    drafts = [
        {"otype": "step", "title": "系统备份（虚构）", "body": "执行系统备份并验证（虚构）", "applicability": {"env": "A"}},
        {"otype": "step", "title": "系统备份（虚构）", "body": "执行系统备份并验证（虚构）", "applicability": {"env": "B"}},
    ]
    findings, _ = run_checks("task_1", {"images": []}, [], drafts)
    kinds = [f.kind for f in findings]
    assert FindingKind.VERSION_CONFLICT in kinds
    assert FindingKind.DUPLICATE_CANDIDATE in kinds
    assert findings[0].evidence["rule"] == "相似但条件不同，不得自动合并"


def test_clean_drafts_no_findings():
    drafts = [{"otype": "step", "title": "A（虚构）", "body": "完全不同", "applicability": {}}]
    findings, needs = run_checks("task_1", {"images": []}, [], drafts)
    assert findings == [] and needs == set()
