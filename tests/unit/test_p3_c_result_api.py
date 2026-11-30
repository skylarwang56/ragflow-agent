"""P3 会话 C：结果 API 扩展测试（hints 防御式接线 + available_images）。

契约依据：.superpowers/sdd/2026-11-10-*/frozen-contract.md §1。
- objects[].hints：A 的 web/object_hints.collect_object_hints 映射接线（C 侧防御式：
  模块缺失/签名异常/运行异常 → 全部对象 hints=[]，不阻断结果读取）；
- available_images：任务级图片候选（按 asset_id 去重、仅当前任务内且操作者可见，
  每项至少 asset_id、url；description 有则给）；
- 无信号/旧任务 → hints=[]，向后兼容。
"""
import json
import sys
import types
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
    seed["users"] += [
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]}]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    app = create_app(store, registry, settings)
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=_BASE) as client:
        yield client, store, settings, registry


@pytest.fixture()
def task_manual(cweb):
    """虚构手册 → rules 模式跑完 → pending_review 任务（两张 general 配图）。"""
    client, store, settings, registry = cweb
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    src = docxkit.build_manual(settings.data_root.parent / "src_manual_result.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_c_result", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, store.engine, "t_c_result", registry.actor("alice"))
    task = store.get_task("t_c_result")
    assert task.status == TaskStatus.PENDING_REVIEW
    return task


def _doc_image_asset_ids(store, task):
    from brflow.pipeline.ingest import document_asset_bindings

    ids = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        ids.extend(document_asset_bindings(store, d).values())
    return ids


# ---------------------------------------------------------------- hints 接线


def test_result_objects_carry_hints_default_empty(cweb, task_manual):
    """无信号任务（rules 模式手册，模拟视觉无 uncertainties/conflict）：
    A 模块在位时 collect_object_hints 返回 {} → 全部对象 hints=[]，响应向后
    兼容；available_images 字段存在。"""
    client, store, _, _ = cweb
    body = client.get("/api/tasks/t_c_result/result").json()
    assert body["objects"], "手册任务必须产出对象"
    for obj in body["objects"]:
        assert obj["hints"] == []
    assert "available_images" in body


def test_result_hints_wired_from_real_object_hints_module(cweb, task_manual):
    """A 真模块接线（信号端到端）：种入冲突理解 → 引用该资产的对象出现
    ocr_vision_conflict 提示（含 asset_id）；无信号对象仍 hints=[]。"""
    from brflow.models.assets import VisionUnderstanding
    from brflow.pipeline.ingest import document_asset_bindings

    client, store, _, _ = cweb
    doc = store.get_document(task_manual.document_ids[0])
    aid = list(document_asset_bindings(store, doc).values())[0]
    store.insert_understanding(VisionUnderstanding(
        und_id="und_t_c_result_conflict", asset_id=aid, task_id="t_c_result",
        source_locator={"document_id": doc.doc_id, "section_id": "sec_r"},
        context_ref={"document_id": doc.doc_id, "section_id": "sec_r",
                     "uncertainties": []},
        description="（虚构）截图显示用户列表页面", ocr_text="用户列表（虚构演示）",
        conflict_detected=True, adapter="simulated", adapter_version="p1-sim-1"))
    body = client.get("/api/tasks/t_c_result/result").json()
    with_hint = [o for o in body["objects"]
                 if any(h.get("code") == "ocr_vision_conflict" for h in o["hints"])]
    assert len(with_hint) == 1, "冲突提示必须恰好落在引用该图片的唯一对象上"
    hint = next(h for h in with_hint[0]["hints"]
                if h["code"] == "ocr_vision_conflict")
    assert hint["asset_id"] == aid
    assert isinstance(hint["message"], str) and hint["message"]
    assert isinstance(hint.get("source_version"), int)


def test_result_hints_wired_from_object_hints_module(cweb, task_manual, monkeypatch):
    """A 模块就绪后：映射结果逐对象透传（含 asset_id/source_version 字段）。"""
    client, store, _, _ = cweb
    target = task_manual.scope["object_versions"]
    first_oid = sorted(target)[0]
    hint = {"code": "image_context_uncertain", "message": "图片归属不明确",
            "asset_id": "ast_example", "source_version": 1}
    fake = types.ModuleType("brflow.web.object_hints")
    fake.collect_object_hints = lambda store, task_id, actor: {first_oid: [hint]}
    monkeypatch.setitem(sys.modules, "brflow.web.object_hints", fake)
    body = client.get("/api/tasks/t_c_result/result").json()
    by_id = {o["object_id"]: o for o in body["objects"]}
    assert by_id[first_oid]["hints"] == [hint]
    for oid, obj in by_id.items():
        if oid != first_oid:
            assert obj["hints"] == []


def test_result_hints_defensive_on_module_error(cweb, task_manual, monkeypatch):
    """A 模块运行异常或返回形状不符 → hints=[]（不把异常冒充信号，不阻断读取）。"""
    client, store, _, _ = cweb

    def _boom(store, task_id, actor):
        raise RuntimeError("A 模块内部异常（模拟）")

    fake = types.ModuleType("brflow.web.object_hints")
    fake.collect_object_hints = _boom
    monkeypatch.setitem(sys.modules, "brflow.web.object_hints", fake)
    body = client.get("/api/tasks/t_c_result/result").json()
    assert all(o["hints"] == [] for o in body["objects"])

    fake2 = types.ModuleType("brflow.web.object_hints")
    fake2.collect_object_hints = lambda store, task_id, actor: "not-a-dict"
    monkeypatch.setitem(sys.modules, "brflow.web.object_hints", fake2)
    body2 = client.get("/api/tasks/t_c_result/result").json()
    assert all(o["hints"] == [] for o in body2["objects"])

    # 条目畸形（缺 code/message / 非对象）被过滤，合法条目保留
    first_oid = sorted(task_manual.scope["object_versions"])[0]
    fake3 = types.ModuleType("brflow.web.object_hints")
    fake3.collect_object_hints = lambda store, task_id, actor: {
        first_oid: [{"code": "missing_context", "message": "缺少上下文（虚构）"},
                    {"code": "x"}, "junk", 42]}
    monkeypatch.setitem(sys.modules, "brflow.web.object_hints", fake3)
    body3 = client.get("/api/tasks/t_c_result/result").json()
    by_id = {o["object_id"]: o for o in body3["objects"]}
    assert by_id[first_oid]["hints"] == [{"code": "missing_context",
                                          "message": "缺少上下文（虚构）"}]


# ---------------------------------------------------------------- available_images


def test_available_images_dedupe_visibility_and_shape(cweb, task_manual):
    """候选按 asset_id 去重；受限图片对无权限操作者不出现（默认拒绝）；
    每项至少 asset_id+url；有理解时带 description。"""
    client, store, settings, registry = cweb
    asset_ids = _doc_image_asset_ids(store, task_manual)
    assert len(asset_ids) == 2

    body = client.get("/api/tasks/t_c_result/result").json()
    imgs = body["available_images"]
    ids = [i["asset_id"] for i in imgs]
    assert sorted(ids) == sorted(asset_ids)
    assert len(ids) == len(set(ids)), "必须按 asset_id 去重"
    for item in imgs:
        assert item["url"] == f"/api/assets/{item['asset_id']}"
        assert isinstance(item.get("description", ""), str)

    # 同图被多对象引用仍只出现一次
    victim = next(o for o in body["objects"] if not o["image_refs"])
    rich = next(o for o in body["objects"] if o["image_refs"])
    shared = rich["image_refs"][0]["asset_id"]
    from brflow.review.workbench import apply_object_edit

    apply_object_edit(store, store.engine, registry.actor("alice"), "t_c_result",
                      victim["object_id"], victim["version"],
                      image_refs=[shared, asset_ids[0]])
    body2 = client.get("/api/tasks/t_c_result/result").json()
    ids2 = [i["asset_id"] for i in body2["available_images"]]
    assert ids2.count(shared) == 1, "同图多对象引用必须只出现一次"

    # 可见性：一张改为受限标签后，general-only 操作者看不到它（对象引用同步隐藏）
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE assets SET access_labels=:l WHERE id=:i"),
                     {"l": '["blinded_sim"]', "i": asset_ids[1]})
    settings.web_actor = "carol"
    body3 = client.get("/api/tasks/t_c_result/result").json()
    ids3 = [i["asset_id"] for i in body3["available_images"]]
    assert asset_ids[1] not in ids3 and asset_ids[0] in ids3
    for obj in body3["objects"]:
        assert all(ref["asset_id"] != asset_ids[1] for ref in obj["image_refs"])
    # 有权限者不受影响
    settings.web_actor = "bob"
    body4 = client.get("/api/tasks/t_c_result/result").json()
    assert asset_ids[1] in [i["asset_id"] for i in body4["available_images"]]


def test_result_backward_compat_fields_preserved(cweb, task_manual):
    """旧字段不缺失：documents/flows/findings/hidden_object_ids/missing_object_refs
    等既有响应键保持，旧消费者不受新增字段影响。"""
    client, _, _, _ = cweb
    body = client.get("/api/tasks/t_c_result/result").json()
    for key in ("task_id", "status", "simulated", "processing_snapshot",
                "documents", "objects", "flows", "findings",
                "hidden_object_ids", "missing_object_refs"):
        assert key in body, f"既有字段 {key} 不得缺失"
    obj = body["objects"][0]
    for key in ("object_id", "version", "otype", "title", "body", "applicability",
                "review_state", "image_refs", "source_refs"):
        assert key in obj
