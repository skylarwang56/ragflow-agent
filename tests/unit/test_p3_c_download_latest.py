"""P3 会话 C：下载=最新保存结果 + knowledge.md 解除处置注记耦合测试。

契约依据：.superpowers/sdd/2026-11-10-*/frozen-contract.md §4。
- POST /api/tasks/{id}/export-docx 与 GET /api/tasks/{id}/knowledge.md 恒以
  **当前已保存** scope 版本生成：保存成功立即下载=刚保存版本；未保存/失败时
  下载仍可用（=上一次成功保存版本）；
- 新 knowledge.md 下载不再附带旧人工处置注记（dispositions==[]）；历史产物
  保留不动；正式发布门槛不变（本通道仍为免批准交付）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
_BASE = "http://127.0.0.1:8765"


@pytest.fixture()
def cweb(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head
    from brflow.web.app import create_app

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    app = create_app(store, registry, settings)
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=_BASE) as client:
        yield client, store, settings, registry


@pytest.fixture()
def task_manual(cweb):
    client, store, settings, registry = cweb
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    src = docxkit.build_manual(settings.data_root.parent / "src_manual_dl.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_c_dl", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, store.engine, "t_c_dl", registry.actor("alice"))
    return store.get_task("t_c_dl")


def _export_docx_text(client, task_id) -> str:
    from docx import Document
    from io import BytesIO

    resp = client.post(f"/api/tasks/{task_id}/export-docx")
    assert resp.status_code == 200, resp.text
    dl = client.get(resp.json()["download_url"])
    assert dl.status_code == 200
    doc = Document(BytesIO(dl.content))
    return "\n".join(p.text for p in doc.paragraphs)


def _knowledge(client, task_id):
    from brflow.knowledge.p2_serialization import parse_markdown

    resp = client.get(f"/api/tasks/{task_id}/knowledge.md")
    assert resp.status_code == 200, resp.text
    text = resp.content.decode("utf-8")
    return text, parse_markdown(text)


def test_downloads_reflect_latest_saved_version(cweb, task_manual):
    """保存成功 → 立即下载 DOCX 与 knowledge.md 均为新版本；失败保存不影响
    已保存内容（下载仍为上一次成功保存版本）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    task_id = task_manual.task_id

    # 生成后直接下载 = Agent 结果（旧标题仍在）
    text0, payload0 = _knowledge(client, task_id)
    assert payload0["bundle"]["task_id"] == task_id
    docx0 = _export_docx_text(client, task_id)

    # 编辑保存新标题 → 两个通道立即反映
    obj = next(o for o in client.get(f"/api/tasks/{task_id}/result").json()["objects"])
    new_title = "（虚构）保存后立即可见的标题"
    r = client.patch(f"/api/tasks/{task_id}/objects/{obj['object_id']}",
                     json={"base_version": obj["version"], "title": new_title})
    assert r.status_code == 200, r.text
    text1, payload1 = _knowledge(client, task_id)
    assert new_title in text1
    assert any(u["title"] == new_title for u in payload1["bundle"]["units"])
    assert new_title in _export_docx_text(client, task_id)
    assert text1 != text0 and payload1["bundle"]["business_sha256"] \
        != payload0["bundle"]["business_sha256"]

    # 失败保存（陈旧基准）→ 下载保持当前已保存版本
    stale = client.patch(f"/api/tasks/{task_id}/objects/{obj['object_id']}",
                         json={"base_version": obj["version"], "title": "（虚构）不会生效"})
    assert stale.status_code == 409
    text2, payload2 = _knowledge(client, task_id)
    assert new_title in text2 and "不会生效" not in text2
    assert payload2["bundle"]["business_sha256"] == payload1["bundle"]["business_sha256"]
    docx2 = _export_docx_text(client, task_id)
    assert new_title in docx2 and "不会生效" not in docx2
    # scope 版本未变
    assert store.get_task(task_id).scope["object_versions"][obj["object_id"]] \
        == obj["version"] + 1


def test_new_knowledge_md_download_has_no_dispositions(cweb, task_manual):
    """新下载解除处置注记耦合：存在**当前有效**处置时 knowledge.md 载荷仍
    dispositions==[]（旧实现会把它带进新交付物）；历史导出快照只追加不改写。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    task_id = task_manual.task_id
    _text0, payload0 = _knowledge(client, task_id)
    assert payload0["dispositions"] == []
    snaps0 = store.snapshots_for_task(task_id, "knowledge_markdown")

    # 种入图文冲突（手法同既有检查路由测试）：模拟视觉冲突理解 + OCR_VISION_CONFLICT
    from brflow.models.assets import VisionUnderstanding
    from brflow.models.enums import FindingKind, FindingSeverity
    from brflow.models.review import Finding
    from brflow.pipeline.ingest import document_asset_bindings

    doc = store.get_document(task_manual.document_ids[0])
    aid = list(document_asset_bindings(store, doc).values())[0]
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_{task_id}_c_conflict", asset_id=aid, task_id=task_id,
        source_locator={"document_id": doc.doc_id, "section_id": "sec_c"},
        context_ref={"section_id": "sec_c", "uncertainties": []},
        description="（虚构）截图显示用户列表页面", ocr_text="用户列表（虚构演示）",
        conflict_detected=True, adapter="simulated", adapter_version="p1-sim-1"))
    store.insert_finding(Finding(
        finding_id=f"fnd_{task_id}_c_conflict", task_id=task_id,
        kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="asset", subject_id=aid,
        evidence={"ocr_text": "用户列表（虚构演示）",
                  "vision_description": "（虚构）截图显示用户列表页面"}))

    checks = client.get(f"/api/tasks/{task_id}/checks").json()
    item = next(i for i in checks["items"]
                if i["asset_id"] == aid and i["status"] == "source_conflict")
    posted = client.post(
        f"/api/tasks/{task_id}/checks/asset/{aid}/disposition",
        json={"action": "keep_with_note", "note": "（虚构）保留原文并附警示"})
    assert posted.status_code == 200, posted.text
    disp = posted.json()["disposition"]
    assert disp["valid"] is True, "测试前提：处置必须当前有效（旧耦合会将其带入载荷）"

    text1, payload1 = _knowledge(client, task_id)
    assert payload1["dispositions"] == [], "新下载不得再附带处置注记"
    assert "（虚构）保留原文并附警示" not in text1, \
        "处置注记原文不得出现在新交付物（可读正文或规范块）"
    snaps1 = store.snapshots_for_task(task_id, "knowledge_markdown")
    assert len(snaps1) == len(snaps0) + 1, "历史快照只追加，不改写"
    latest = next(s for s in snaps1 if s["id"] not in {x["id"] for x in snaps0})
    assert latest["manifest"]["disposition_count"] == 0
    # 一致性状态仍如实携带（解耦 ≠ 隐藏现状）：冲突警示保留在 units warnings
    assert any(aid in w for u in payload1["bundle"]["units"] for w in u["warnings"]), \
        "解耦处置注记不得连同一致性警示一起隐藏"
