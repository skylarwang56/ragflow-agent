"""整理文档 DOCX 导出测试（W3）：免批准新通道 + 引用一致性 + 文档内容核对。

边界依据：用户启动 Prompt §三3/§四（不点任何批准按钮也能下载；不偷偷生成批准
记录；校验对象/版本存在性、关系与图片引用一致性、内容权限及文件完整性；
共享步骤在各流程保持必要上下文；导出绑定具体结果版本、不覆盖历史下载文件）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.errors import (ExportInconsistentError, PermissionDeniedError)  # noqa: E402
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.export.docx import export_organized_docx  # noqa: E402
from brflow.export.files import recover_pending  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples" / "demo" / "parse_result_manual.json"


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


def _build_docx_task(store, engine, settings, registry, task_id="t_docx"):
    src = docxkit.build_manual(store.settings.data_root.parent / "src_manual.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _build_demo_task(store, engine, settings, registry, task_id="t_demo"):
    doc_id = register_document(store, settings, DEMO)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def test_export_without_any_approval_succeeds_and_leaves_no_review_records(env):
    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    assert snap["artifact_status"] == "ready"
    assert snap["kind"] == "docx"
    assert Path(snap["artifact_root"]).name.startswith("snap_")
    # 不推进任务状态（新通道不动正式审核状态机）
    assert store.get_task("t_docx").status == TaskStatus.PENDING_REVIEW
    # 不产生任何批准记录（未偷偷 auto-approve）
    task = store.get_task("t_docx")
    ids = list(task.scope["object_versions"])
    assert store.approvals_for(ids) == []
    # 文件真实存在
    f = settings.exports_dir / snap["artifact_root"] / "整理文档.docx"
    assert f.is_file() and f.stat().st_size > 1000


def test_docx_content_structure_and_assets(env):
    from docx import Document

    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    f = settings.exports_dir / snap["artifact_root"] / "整理文档.docx"
    doc = Document(str(f))
    headings1 = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
    assert "受试者数据查询流程（虚构）" in headings1
    assert "数据导出流程（虚构）" in headings1
    headings2 = [p.text for p in doc.paragraphs if p.style.name == "Heading 2"]
    assert any("登录系统" in t for t in headings2)
    # 两张 PNG 图片真实嵌入
    assert len(doc.inline_shapes) == 2
    # 表格还原为真实表格（3 行 2 列）
    assert len(doc.tables) == 1
    table = doc.tables[0]
    assert table.rows[0].cells[0].text == "格式"
    assert table.rows[1].cells[1].text == "表格文件（虚构）"
    assert table.rows[2].cells[1].text == "文档文件（虚构）"
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "整理文档" in all_text
    assert "虚构手册" in all_text or "manual" in all_text  # 来源文件名简注
    # 共享步骤场景不适用本载荷：DOCX 确定性解析不自动合并（5 步各出现一次；
    # 跨流程共享步骤的完整呈现由演示载荷测试覆盖）
    assert sum(1 for t in headings2 if "输入查询条件" in t) == 1
    # 来源简注（章节定位，不堆内部 ID）
    assert "受试者数据查询流程（虚构）" in all_text


def test_shared_step_context_and_svg_placeholder(env):
    from docx import Document

    store, engine, settings, registry = env
    _build_demo_task(store, engine, settings, registry)  # 演示载荷资产为 SVG
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_demo")
    f = settings.exports_dir / snap["artifact_root"] / "整理文档.docx"
    doc = Document(str(f))
    # SVG 不可嵌入：不假装嵌入，以图注占位说明
    assert len(doc.inline_shapes) == 0
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "未嵌入" in all_text and ".svg" in all_text
    # 复核条件条目呈现（P2 中 S2 的条件化引用）
    assert "导出前复核查询条件" in all_text
    # 共享步骤 S2 被引用 3 次（P1 一次、P2 无条件+条件化各一次）：每个引用流程
    # 均完整呈现（不因去重删上下文）
    headings2 = [p.text for p in doc.paragraphs if p.style.name == "Heading 2"]
    assert sum(1 for t in headings2 if "输入查询条件" in t) == 3


def test_missing_object_version_rejected(env):
    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    task = store.get_task("t_docx")
    broken_scope = dict(task.scope)
    broken_scope["object_versions"] = dict(task.scope["object_versions"])
    broken_scope["object_versions"]["obj_missing"] = 7
    # 直接改库构造"引用缺失"场景（模拟半批损坏）
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE build_tasks SET scope=:s WHERE id='t_docx'"),
                     {"s": json.dumps(broken_scope)})
    with pytest.raises(ExportInconsistentError, match="obj_missing"):
        export_organized_docx(store, engine, registry.actor("carol"), "t_docx")


def test_invisible_object_blocks_export(env):
    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    # 将一个对象改为受限标签（模拟含受限资料的任务）
    task = store.get_task("t_docx")
    oid, ver = next(iter(task.scope["object_versions"].items()))
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET access_labels=:l WHERE object_id=:o AND version=:v"),
            {"l": '["blinded_sim"]', "o": oid, "v": ver})
    with pytest.raises(PermissionDeniedError):
        export_organized_docx(store, engine, registry.actor("limited"), "t_docx")
    # 有权限者可正常导出
    snap = export_organized_docx(store, engine, registry.actor("alice"), "t_docx")
    assert snap["artifact_status"] == "ready"


def test_flow_closure_missing_step_version_rejected(env):
    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    task = store.get_task("t_docx")
    flow_id = next(iter(task.scope["relations"]))
    broken = dict(task.scope)
    broken["object_versions"] = dict(task.scope["object_versions"])
    # 把流程引用的某个步骤版本从 scope 中移除（闭包破坏）
    from brflow.storage.repo import Store as _S
    rels = store.get_flow_relations(flow_id, task.scope["relations"][flow_id])
    victim = rels[0].step_object_id
    broken["object_versions"].pop(victim)
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE build_tasks SET scope=:s WHERE id='t_docx'"),
                     {"s": json.dumps(broken)})
    with pytest.raises(ExportInconsistentError, match=victim):
        export_organized_docx(store, engine, registry.actor("carol"), "t_docx")


def test_repeat_export_creates_new_files_not_overwrite(env):
    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    s1 = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    s2 = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    assert s1["id"] != s2["id"]
    assert s1["artifact_root"] != s2["artifact_root"]
    f1 = settings.exports_dir / s1["artifact_root"] / "整理文档.docx"
    f2 = settings.exports_dir / s2["artifact_root"] / "整理文档.docx"
    assert f1.is_file() and f2.is_file()
    # 同内容业务清单 → business_hash 一致（幂等比较语义），但快照各自独立
    assert s1["business_hash"] == s2["business_hash"]


def test_export_binds_scope_versions_after_edit(env):
    """编辑后导出绑定新版本：business_hash 变化、文档呈现修订后内容。"""
    from docx import Document

    from brflow.review.workbench import apply_object_edit

    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    s1 = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    task = store.get_task("t_docx")
    s1_scope = dict(s1["manifest"]["scope"]["object_versions"])
    step = next(iter(s1_scope))
    apply_object_edit(store, engine, registry.actor("alice"), "t_docx",
                      step, s1_scope[step], title="修订后的步骤标题")
    s2 = export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    assert s1["business_hash"] != s2["business_hash"]
    assert s2["manifest"]["scope"] == store.get_task("t_docx").scope
    f = settings.exports_dir / s2["artifact_root"] / "整理文档.docx"
    doc = Document(str(f))
    assert any("修订后的步骤标题" == p.text for p in doc.paragraphs)
    # 旧导出文件不受影响（历史不覆盖）
    f1 = settings.exports_dir / s1["artifact_root"] / "整理文档.docx"
    assert "修订后的步骤标题" not in [p.text for p in Document(str(f1)).paragraphs]


def test_crash_before_ready_recovers(env):
    from brflow.export import docx as docx_export

    store, engine, settings, registry = env
    _build_docx_task(store, engine, settings, registry)
    orig = docx_export.write_artifact

    def crashing_write(*a, **kw):
        kw["crash_after"] = "replace"
        return orig(*a, **kw)

    docx_export.write_artifact = crashing_write
    try:
        with pytest.raises(RuntimeError):
            export_organized_docx(store, engine, registry.actor("carol"), "t_docx")
    finally:
        docx_export.write_artifact = orig
    snap = next(s for s in _docx_snapshots(store, "t_docx")
                if s["artifact_status"] == "preparing")
    recovered = recover_pending(store, settings.exports_dir)
    assert snap["id"] not in recovered  # 文件完好 → 直接补 ready
    refreshed = next(s for s in _docx_snapshots(store, "t_docx") if s["id"] == snap["id"])
    assert refreshed["artifact_status"] == "ready"


def _docx_snapshots(store, task_id):
    return store.snapshots_for_task(task_id, "docx")
