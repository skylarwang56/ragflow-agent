"""整理文档导出 ACL 回归（OBS-M-015；R 会话专属测试）。

OBS-M-015 / P1：Word 导出漏检图片可见性——资产校验只查登记/路径/哈希，
不查 access_labels；对象可见但引用图片受限时会导出受限图片。修复要求：
图片进入导出集合前执行既有资源可见性检查；不可见或无法解析即拒绝，
不能导出部分文档；免批准语义保持。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.errors import PermissionDeniedError  # noqa: E402
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.export.docx import export_organized_docx  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    seed["users"] += [
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]}]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    return store, engine, settings, load_identities(settings.identities_file)


@pytest.fixture()
def task(env):
    store, engine, settings, registry = env
    src = docxkit.build_manual(store.settings.data_root.parent / "src_manual_acl.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_acl", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "t_acl", registry.actor("alice"))
    return store.get_task("t_acl")


def _first_referenced_asset(store, task) -> tuple[str, str]:
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj.image_refs:
            return obj.object_id, obj.image_refs[0]
    raise AssertionError("任务中未找到带配图的对象")


def _set_asset_labels(store, engine, aid: str, labels: list[str]) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE assets SET access_labels=:l WHERE id=:a"),
                     {"l": json.dumps(labels), "a": aid})


def test_export_rejects_invisible_image_and_produces_no_ready_artifact(env, task):
    """对象可见但引用图片受限：部分权限者导出被拒，无 ready 产物；
    全权限者正常导出（免批准语义保持）。"""
    store, engine, settings, registry = env
    obj_id, aid = _first_referenced_asset(store, task)
    _set_asset_labels(store, engine, aid, ["blinded_sim"])

    with pytest.raises(PermissionDeniedError, match=aid):
        export_organized_docx(store, engine, registry.actor("limited"), "t_acl")
    # 拒绝路径不产出任何快照（更没有 ready 产物——不导出部分文档）
    assert store.snapshots_for_task("t_acl", "docx") == []

    # 对照：全权限者正常导出，且文档确实嵌入了该图片
    snap = export_organized_docx(store, engine, registry.actor("alice"), "t_acl")
    assert snap["artifact_status"] == "ready"
    from docx import Document

    doc = Document(str(Path(settings.exports_dir) / snap["artifact_root"] / "整理文档.docx"))
    assert len(doc.inline_shapes) == 2


def test_export_rejects_unlabeled_asset_default_deny(env, task):
    """资产标签缺失/未标注（无法解析授权）→ 默认拒绝，全权限操作者也不例外。"""
    store, engine, settings, registry = env
    _, aid = _first_referenced_asset(store, task)
    _set_asset_labels(store, engine, aid, [])

    with pytest.raises(PermissionDeniedError, match=aid):
        export_organized_docx(store, engine, registry.actor("alice"), "t_acl")
    assert store.snapshots_for_task("t_acl", "docx") == []
