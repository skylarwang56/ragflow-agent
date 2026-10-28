"""package 导出资源级 ACL 永久测试（P1 批次 1b PR-3，交付说明 §1.7a）。

口径（用户已确认 2026-10-28）：reviewer+ 角色门禁之上，范围内对象逐一
可见性判定；存在调用者不可见对象 → 阻断导出（ExportInconsistentError 指名
对象与标签），不静默剔除——闭包完整性优先，与 F2 语义一致。

依据：docs/superpowers/plans/2026-10-28-brflow-p1-real-parsing.md 批次 1b Task 3。
"""
import json
from pathlib import Path

import pytest

from brflow.auth.service import load_identities
from brflow.errors import ExportInconsistentError, PermissionDeniedError
from brflow.export.package import export_package
from brflow.models.enums import FindingKind, FindingResolution, TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.review.service import approve, resolve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

ROOT = Path(__file__).resolve().parents[2]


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


def _approved_blinded_task(store, engine, registry, tmp_path: Path, task_id: str):
    """双 blinded_sim 草稿任务：bob 消解阻断 finding 并批准两对象 → approved。"""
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
    finding = next(f for f in store.findings_for_task(task_id)
                   if f.kind == FindingKind.VERSION_CONFLICT)
    resolve(store, engine, registry.actor("bob"), finding.finding_id,
            FindingResolution.KEEP_BOTH)
    task = store.get_task(task_id)
    for oid, ver in task.scope["object_versions"].items():
        approve(store, engine, registry.actor("bob"), oid, ver)
    return store.get_task(task_id)


def test_package_blocked_when_scope_object_invisible(env, tmp_path):
    store, engine, settings, registry = env
    task = _approved_blinded_task(store, engine, registry, tmp_path, "task_pkgacl_a")
    with pytest.raises(ExportInconsistentError, match="不可见"):
        export_package(store, engine, settings, registry.actor("limited"), task.task_id)
    assert task.status == TaskStatus.APPROVED  # 阻断不推进状态


def test_package_succeeds_for_fully_visible_reviewer(env, tmp_path):
    store, engine, settings, registry = env
    task = _approved_blinded_task(store, engine, registry, tmp_path, "task_pkgacl_b")
    result = export_package(store, engine, settings, registry.actor("bob"), task.task_id)
    assert result["reused"] is False and result["snapshot_id"]


def test_package_scope_override_invisible_also_blocked(env, tmp_path):
    """显式 scope_override 同样过资源级 ACL（不因绕过任务 scope 而豁免）。"""
    store, engine, settings, registry = env
    task = _approved_blinded_task(store, engine, registry, tmp_path, "task_pkgacl_c")
    blinded = [oid for oid, _ in task.scope["object_versions"].items()]
    with pytest.raises(ExportInconsistentError, match="不可见"):
        export_package(store, engine, settings, registry.actor("limited"),
                       task.task_id, scope_override={blinded[0]: 1})
