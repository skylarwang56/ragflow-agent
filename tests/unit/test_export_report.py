"""审核报告导出测试（计划 Task 14）：离线单文件 HTML/MD/JSON、转义、
对象清单 ACL 过滤、不推进任务状态、快照/尝试留痕。

环境复用 Task 11/12 的 env/_import 模式：真实跑通示例任务到 pending_review
后导出报告。

补充用例 test_report_filters_objects_beyond_acl：钉住计划核心语义
"对象清单按 can_see 过滤（不可见 → 占位，不泄漏 ID/标题）"——计划的 3 个
测试未覆盖该分支，属实现者补充（已在任务记录中注明）。
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.hashing import canonical_hash
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'report.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((Path(__file__).resolve().parents[2] / "config" / "identities.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, settings, registry


def _run_demo_to_pending(store, engine, registry, example: str, payload_name: str) -> str:
    """导入示例 payload + 资产，run_task 到 pending_review，返回 task_id。"""
    import hashlib

    from brflow.models.assets import Asset
    from brflow.models.documents import ImportedDocument
    from brflow.models.enums import AssetOrigin
    from brflow.storage import ids

    payload_path = EXAMPLES / example / payload_name
    assets_dir = EXAMPLES / example / "assets"
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return task_id


@pytest.fixture()
def env_with_pending_task(env):
    """demo 正常路径任务：6 个对象全部 pending_review，无 finding。"""
    store, engine, settings, registry = env
    task_id = _run_demo_to_pending(store, engine, registry, "demo", "parse_result_manual.json")
    return store, engine, settings, registry, task_id


@pytest.fixture()
def env_with_conflict_task(env):
    """demo_conflicts 冲突任务：5 个对象（S5 标签 blinded_sim）+ 3 条 blocking finding。"""
    store, engine, settings, registry = env
    task_id = _run_demo_to_pending(store, engine, registry, "demo_conflicts",
                                   "parse_result_blinding.json")
    return store, engine, settings, registry, task_id


def _blinded_object_id(store, task_id: str) -> str:
    """scope 中带 blinded_sim 标签的对象 ID（demo_conflicts 的 S5）。"""
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        if store.get_object(oid, ver).access_labels == ["blinded_sim"]:
            return oid
    raise AssertionError("示例数据中未找到 blinded_sim 对象")


# ---- 计划用例 1：HTML 单文件离线 + 转义 ----

def test_report_html_offline_and_escaped(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report

    carol = registry.actor("carol")
    path = export_report(store, engine, settings, carol, task_id, fmt="html")
    html = path.read_text(encoding="utf-8")
    assert "SIMULATED" in html
    assert "cdn" not in html.lower() and "<script" not in html.lower()
    assert "http://" not in html and "https://" not in html
    assert "<b>登录系统（虚构）</b>" not in html  # 正文标题不作为原始 HTML 注入


# ---- 计划用例 2：MD/JSON 同数据源 ----

def test_report_md_and_json(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report

    p_md = export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="md")
    p_json = export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="json")

    data = json.loads(p_json.read_text(encoding="utf-8"))
    assert data["task_id"] == task_id and "objects" in data and "findings" in data
    assert "# 审核报告" in p_md.read_text(encoding="utf-8")
    # 留痕（计划核心语义）：每次导出一个 kind=report 快照（manifest 记报告数据 +
    # manifest_hash）+ 一条 created attempt；文件落在 exports_dir/<snapshot>/ 下
    snaps = store.snapshots_for_task(task_id, "report")
    assert len(snaps) == 2 and all(s["artifact_status"] == "ready" for s in snaps)
    for s in snaps:
        assert s["manifest"]["task_id"] == task_id
        assert s["manifest_hash"] == canonical_hash(s["manifest"])
        assert (settings.exports_dir / s["artifact_root"]).is_dir()
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT outcome, snapshot_id FROM export_attempts WHERE task_id=:t "
            "ORDER BY id"), {"t": task_id}).all()
    assert len(rows) == 2 and all(o == "created" and s for o, s in rows)


# ---- 计划用例 3：报告不推进任务状态 ----

def test_report_does_not_change_task_status(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.report import export_report

    export_report(store, engine, settings, registry.actor("bob"), task_id, fmt="html")
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW


# ---- 补充用例：对象清单按 can_see 过滤，不泄漏 ID/标题 ----

def test_report_filters_objects_beyond_acl(env_with_conflict_task):
    """carol 仅 general 标签：blinded_sim 对象必须过滤为占位（无 ID/标题/版本）。

    Findings 按计划为全量（含 evidence），不在此断言范围内。
    """
    store, engine, settings, registry, task_id = env_with_conflict_task
    from brflow.export.report import export_report

    blinded_oid = _blinded_object_id(store, task_id)

    data = json.loads(export_report(store, engine, settings, registry.actor("carol"),
                                    task_id, fmt="json").read_text(encoding="utf-8"))
    visible = [o for o in data["objects"] if o.get("object_id")]
    hidden = [o for o in data["objects"] if not o.get("object_id")]
    assert len(visible) == 4 and len(hidden) == 1
    assert hidden[0] == {"object_id": None, "note": "无权限（已过滤）"}
    assert all(o.get("title") != "执行揭盲操作（虚构）" for o in data["objects"])
    assert all(o.get("object_id") != blinded_oid for o in data["objects"])

    # HTML 同样不得出现被过滤对象的 ID 与标题
    html = export_report(store, engine, settings, registry.actor("carol"),
                         task_id, fmt="html").read_text(encoding="utf-8")
    assert "执行揭盲操作（虚构）" not in html and blinded_oid not in html
    assert "无权限（已过滤）" in html

    # 对照：有权限者（bob 含 blinded_sim 标签）同一数据源可见全部 5 个对象
    data_bob = json.loads(export_report(store, engine, settings, registry.actor("bob"),
                                        task_id, fmt="json").read_text(encoding="utf-8"))
    assert len(data_bob["objects"]) == 5
    assert all(o.get("object_id") for o in data_bob["objects"])
