"""报告 findings 资源级 ACL + F1 断链长期方案永久测试（P1 批次 1b PR-2）。

口径（用户已确认 2026-10-28）：finding 计数与类型对 viewer+ 保持透明；
evidence 与主体标识按查看者资源 ACL 过滤为占位；draft 配对 finding 在生成时
持久化配对资源映射（subject_labels），消解与展示均优先用持久化映射，
历史行（映射为 NULL）回退 stage_results 现场解析。

依据：docs/superpowers/plans/2026-10-28-brflow-p1-real-parsing.md 批次 1b Task 2；
docs/1.0.0.1/交付说明.md §1.2（含 F1 补记）。
"""
import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.errors import PermissionDeniedError
from brflow.export.report import export_report
from brflow.models.enums import FindingKind, FindingResolution, FindingSeverity
from brflow.models.review import Finding
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.review.service import resolve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from brflow.models.tasks import BuildTask
from brflow.models.enums import TaskStatus

ROOT = Path(__file__).resolve().parents[2]
BLINDING = ROOT / "examples/demo_conflicts/parse_result_blinding.json"

_FILTERED_EVIDENCE_NOTE = "证据已按权限过滤"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    seed["users"] += [
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]},
    ]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _build_blinding_conflict_task(store, engine, registry, tmp_path: Path, task_id: str):
    """受限资产 finding：s5_unblind.svg（blinded_sim）的阻断 OCR_VISION_CONFLICT。"""
    payload = json.loads(BLINDING.read_text(encoding="utf-8"))
    next(i for i in payload["images"]
         if i["asset_ref"] == "s5_unblind.svg")["conflict_with_context"] = True
    shutil.copytree(BLINDING.parent / "assets", tmp_path / "assets")
    variant = tmp_path / "restricted_conflict.json"
    variant.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    doc_id = register_document(store, store.settings, variant)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _build_restricted_pair_task(store, engine, registry, tmp_path: Path, task_id: str):
    """双 blinded_sim 草稿 → VERSION_CONFLICT 阻断 finding（subject_type=draft）。"""
    payload = {
        "simulated": True,
        "document": {"filename": "restricted-fiction.json", "format": "json"},
        "sections": [], "images": [],
        "proposed_objects": [
            {"otype": "step", "key": "secretA", "title": "Restricted fictional step",
             "body": "Same fictional instruction", "access_labels": ["blinded_sim"],
             "applicability": {"version": "A"}},
            {"otype": "step", "key": "secretB", "title": "Restricted fictional step",
             "body": "Same fictional instruction", "access_labels": ["blinded_sim"],
             "applicability": {"version": "B"}},
        ],
    }
    path = tmp_path / "restricted_pair.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    doc_id = register_document(store, store.settings, path)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return next(f for f in store.findings_for_task(task_id)
                if f.kind == FindingKind.VERSION_CONFLICT)


def _report_dict(env, tmp_path, actor_id, task_id):
    store, engine, settings, registry = env
    path = export_report(store, engine, settings, registry.actor(actor_id),
                         task_id, fmt="json")
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---- 报告 findings 证据过滤（透明计数 + 资源级占位） ----

def test_report_hides_blinded_asset_evidence_from_general_viewer(env, tmp_path):
    """carol（仅 general）：任务含两条 OCR 冲突——general 资产的证据完整展示，
    blinded_sim 资产的主体与证据过滤为占位；计数与类型保持透明。"""
    store, engine, settings, registry = env
    task = _build_blinding_conflict_task(store, engine, registry, tmp_path, "task_acl_a1")
    data = _report_dict(env, tmp_path, "carol", task.task_id)
    conflicts = [f for f in data["findings"] if f["kind"] == "ocr_vision_conflict"]
    assert len(conflicts) == 2  # 计数与类型保持透明
    visible = [f for f in conflicts if f["subject"] is not None]
    hidden = [f for f in conflicts if f["subject"] is None]
    assert len(visible) == 1 and len(hidden) == 1
    assert visible[0]["evidence"].get("ocr_text")
    assert hidden[0]["subject_note"] == "涉及不可见资源，已过滤"
    assert hidden[0]["evidence"] == {"note": _FILTERED_EVIDENCE_NOTE}
    assert "s5_unblind" not in json.dumps(data, ensure_ascii=False)


def test_report_shows_blinded_asset_evidence_to_permitted_reviewer(env, tmp_path):
    store, engine, settings, registry = env
    task = _build_blinding_conflict_task(store, engine, registry, tmp_path, "task_acl_a2")
    data = _report_dict(env, tmp_path, "bob", task.task_id)  # bob 含 blinded_sim 标签
    conflicts = [f for f in data["findings"] if f["kind"] == "ocr_vision_conflict"]
    assert len(conflicts) == 2
    assert all(f["subject"].startswith("ast_") for f in conflicts)
    assert all("ocr_text" in f["evidence"] for f in conflicts)


def test_report_hides_blinded_draft_pair_subject_and_evidence(env, tmp_path):
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_a3")
    data = _report_dict(env, tmp_path, "carol", finding.task_id)
    rows = [f for f in data["findings"] if f["kind"] == "version_conflict"]
    assert len(rows) == 1
    assert rows[0]["subject"] is None
    assert rows[0]["evidence"] == {"note": _FILTERED_EVIDENCE_NOTE}
    assert "Restricted fictional step" not in json.dumps(data, ensure_ascii=False)
    permitted = _report_dict(env, tmp_path, "bob", finding.task_id)
    prow = next(f for f in permitted["findings"] if f["kind"] == "version_conflict")
    assert prow["subject"] == finding.subject_id
    assert "draft_a" in prow["evidence"]


# ---- F1 断链长期方案：配对映射持久化 ----

def test_migration_0003_gives_dbs_subject_labels_column(settings):
    """§11.3 存量库同等保护：升级到 head 后 findings 含 subject_labels 列
    （旧库经 0003 补列；读侧行为见 legacy fallback 测试）。"""
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    from sqlalchemy import inspect as sa_inspect
    cols = {c["name"] for c in sa_inspect(engine).get_columns("findings")}
    assert "subject_labels" in cols


def test_draft_pair_finding_persists_subject_labels(env, tmp_path):
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_p1")
    assert finding.subject_labels == [["blinded_sim"], ["blinded_sim"]]


def test_draft_pair_resolvable_after_stage_results_loss(env, tmp_path):
    """持久化映射消除断链：stage_results 畸形后，持久化映射优先，
    持 permitted 标签者仍可消解（不再依赖现场解析）。"""
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_p2")
    with engine.begin() as conn:
        conn.execute(text("UPDATE build_tasks SET stage_results=:s WHERE id=:t"),
                     {"s": json.dumps({"text:drafts": "corrupted"}),
                      "t": finding.task_id})
    resolve(store, engine, registry.actor("bob"), finding.finding_id,
            FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.KEEP_BOTH


def test_restricted_cannot_resolve_via_persisted_labels(env, tmp_path):
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_p3")
    with engine.begin() as conn:
        conn.execute(text("UPDATE build_tasks SET stage_results=:s WHERE id=:t"),
                     {"s": "{}", "t": finding.task_id})
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("limited"), finding.finding_id,
                FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.OPEN


def test_legacy_pair_finding_still_uses_stage_results_fallback(env, tmp_path):
    """历史行（subject_labels 为 NULL，迁移 0003 前落库）回退 stage_results：
    有标签者可消解、受限者拒绝——迁移后旧库行为不回退。"""
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_p4")
    with engine.begin() as conn:
        conn.execute(text("UPDATE findings SET subject_labels=NULL WHERE id=:i"),
                     {"i": finding.finding_id})
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("limited"), finding.finding_id,
                FindingResolution.KEEP_BOTH)
    resolve(store, engine, registry.actor("bob"), finding.finding_id,
            FindingResolution.KEEP_BOTH)


def test_malformed_persisted_labels_defaults_to_deny(env, tmp_path):
    """持久化映射畸形（非"两元素标签列表"结构）→ 不可解析 → 默认拒绝。"""
    store, engine, settings, registry = env
    finding = _build_restricted_pair_task(store, engine, registry, tmp_path, "task_acl_p5")
    store.insert_finding(Finding(
        finding_id="fnd_acl_malformed", task_id=finding.task_id,
        kind=FindingKind.VERSION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="draft", subject_id="draft[0]~draft[1]",
        subject_labels=["oops"]))
    with pytest.raises(PermissionDeniedError):
        resolve(store, engine, registry.actor("bob"), "fnd_acl_malformed",
                FindingResolution.KEEP_BOTH)
