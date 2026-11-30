"""P3 会话 C 增量：图文内嵌标记（冻结契约 §2a/§3 第二次冻结增补，2026-11-10）。

- 标记语法：body 中一行 trim 后恰为 ``{{img:<asset_id>}}`` 即插入位；其余行
  为普通段落；标记随正文原样落库。
- 一图一位：同一 asset_id 至多一个标记；引用须任务内已登记且操作者可见。
- 单一事实源：body 含标记时以标记出现顺序规范化 image_refs；集合不一致 →
  400（指明差异）；body 含标记而仅提交 image_refs → 400（冻结文案）。
- edit-with-images：``{{img:#n}}`` 占位标记引用本次上传第 n 张新图（n 从 0
  起），服务端替换为实际 asset_id 后落库；body 标记顺序为准，images 用于
  解析上传项与校验引用。
- 兼容：body 无任何标记 = 旧格式，行为与现状完全一致。
- 失败语义不变：409 版本冲突 / 403 权限 / 400 其余；任一失败整体不生效。
"""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402
from brflow.pipeline.ingest import document_asset_bindings  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
_BASE = "http://127.0.0.1:8765"

FROZEN_REFS_ONLY_MSG = "该对象正文含图文内嵌标记，请在编辑框中一并调整图文位置"


def _marker(aid: str) -> str:
    return "{{img:" + aid + "}}"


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
    client, store, settings, registry = cweb
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    src = docxkit.build_manual(settings.data_root.parent / "src_inline_markers.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_c_marker", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, store.engine, "t_c_marker", registry.actor("alice"))
    return store.get_task("t_c_marker")


# ---------------------------------------------------------------- 工具

def _png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


def _doc_image_ids(store, task) -> list[str]:
    ids = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        ids.extend(document_asset_bindings(store, d).values())
    return ids


def _pick(cweb, task, with_image: bool) -> dict:
    client, store, _, _ = cweb
    body = client.get(f"/api/tasks/{task.task_id}/result").json()
    if with_image:
        return next(o for o in body["objects"] if o["image_refs"])
    return next(o for o in body["objects"] if not o["image_refs"])


def _saved_object(client, task_id: str, object_id: str) -> dict:
    objs = client.get(f"/api/tasks/{task_id}/result").json()["objects"]
    return next(o for o in objs if o["object_id"] == object_id)


def _scope_fingerprint(store, task_id) -> str:
    return json.dumps(store.get_task(task_id).scope, ensure_ascii=False, sort_keys=True)


def _asset_file_names(settings) -> set[str]:
    return {p.name for p in Path(settings.assets_dir).glob("img_*")}


def _multipart(edit, files=()):
    """同 test_p3_c_edit_with_images._multipart：data 必须 dict 形态。"""
    payload = edit if isinstance(edit, str) else json.dumps(edit, ensure_ascii=False)
    if files:
        uploads = [("files", (name, payload_bytes, "application/octet-stream"))
                   for name, payload_bytes in files]
        return {"data": {"edit": payload}, "files": uploads}
    return {"data": {"edit": payload}}


# ------------------------------------------------------- PATCH 标记规范化

def test_patch_marker_body_normalizes_refs_to_body_order(cweb, task_manual):
    """回归（用户指定）：图片相同、提交顺序不同 → 以 body 标记出现顺序为准
    规范化 image_refs；body 原样落库。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = ("（虚构）第一段说明。\n" + _marker(a2) + "\n（虚构）第二段说明。\n"
            + _marker(a1) + "\n（虚构）第三段说明。")
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1, a2], "reason": "（虚构）拖图到两段之间"})
    assert resp.status_code == 200, resp.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    assert [r["asset_id"] for r in saved["image_refs"]] == [a2, a1], \
        "必须以 body 标记顺序为准，而非提交顺序"
    assert saved["body"] == body, "body 必须原样落库（含标记）"


def test_patch_marker_set_mismatch_names_body_only_asset(cweb, task_manual):
    """body 标记集合 ⊃ 提交 refs → 400，报错指明 body 独有资产；整体不生效。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    before = _scope_fingerprint(store, "t_c_marker")
    body = "段一。\n" + _marker(a1) + "\n段二。\n" + _marker(a2) + "\n段三。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1]})
    assert resp.status_code == 400, resp.text
    assert a2 in resp.json()["detail"], "必须指明 body 独有的 a2"
    assert _scope_fingerprint(store, "t_c_marker") == before, "失败不得改动 scope"


def test_patch_marker_set_mismatch_names_refs_only_asset(cweb, task_manual):
    """提交 refs ⊃ body 标记集合 → 400，报错指明提交独有资产。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n" + _marker(a1) + "\n段二。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1, a2]})
    assert resp.status_code == 400, resp.text
    assert a2 in resp.json()["detail"], "必须指明提交独有的 a2"


def test_patch_refs_only_on_marker_base_rejected_with_frozen_text(cweb, task_manual):
    """基准 body 含标记而仅提交 image_refs 不提交 body → 400 冻结文案。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n" + _marker(a1) + "\n段二。\n" + _marker(a2) + "\n段三。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1, a2]})
    assert resp.status_code == 200, resp.text
    ver = resp.json()["version"]
    before = _scope_fingerprint(store, "t_c_marker")
    resp2 = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": ver, "image_refs": [a2, a1]})
    assert resp2.status_code == 400, resp2.text
    assert resp2.json()["detail"] == FROZEN_REFS_ONLY_MSG
    assert _scope_fingerprint(store, "t_c_marker") == before


def test_patch_title_only_edit_on_marker_object_allowed(cweb, task_manual):
    """仅改标题（继承含标记 body 与 refs）→ 放行，标记原样保留。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n" + _marker(a1) + "\n段二。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1]})
    assert resp.status_code == 200
    ver = resp.json()["version"]
    resp2 = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": ver, "title": "（虚构）新标题"})
    assert resp2.status_code == 200, resp2.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    assert saved["title"] == "（虚构）新标题"
    assert saved["body"] == body, "继承的 body（含标记）不变"
    assert [r["asset_id"] for r in saved["image_refs"]] == [a1]


def test_patch_duplicate_marker_rejected(cweb, task_manual):
    """一图一位：同一 asset_id 出现两个标记 → 400，不落库。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n" + _marker(a1) + "\n段二。\n" + _marker(a1) + "\n段三。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a1]})
    assert resp.status_code == 400, resp.text
    assert a1 in resp.json()["detail"]


def test_patch_body_without_markers_keeps_legacy_behavior(cweb, task_manual):
    """回归：body 无标记 = 旧格式——refs 按提交顺序原样保存，不做规范化。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "（虚构）普通正文。\n第二段。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": [a2, a1]})
    assert resp.status_code == 200, resp.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    assert [r["asset_id"] for r in saved["image_refs"]] == [a2, a1]
    assert saved["body"] == body


def test_patch_plain_body_with_empty_refs_clears_inline_images(cweb, task_manual):
    """把内嵌图全部拖出（body 无标记 + refs=[]）→ 清空，属合法保存。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    marked = "段一。\n" + _marker(a1) + "\n段二。"
    resp = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": marked,
              "image_refs": [a1]})
    assert resp.status_code == 200
    ver = resp.json()["version"]
    resp2 = client.patch(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}",
        json={"base_version": ver, "body": "段一。\n段二。", "image_refs": []})
    assert resp2.status_code == 200, resp2.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    assert saved["image_refs"] == []
    assert _marker(a1) not in saved["body"]


# ------------------------------------------------- edit-with-images 占位

def test_edit_with_images_replaces_placeholder_with_real_asset_id(cweb, task_manual):
    """{{img:#0}} 占位标记替换为实际新 asset_id 后落库；refs 以 body 标记
    顺序为准；新图入任务资产台账并落盘。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n{{img:#0}}\n段二。\n" + _marker(a1) + "\n段三。"
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"upload_index": 0}, {"asset_id": a1}]},
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 200, resp.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    refs = [r["asset_id"] for r in saved["image_refs"]]
    doc_ids = {i["asset_id"] for d in
               client.get("/api/tasks/t_c_marker/result").json()["documents"]
               for i in d["images"]}
    new_ids = [r for r in refs if r not in doc_ids]
    assert len(new_ids) == 1, f"恰好一张新图入 refs：{refs}"
    new_id = new_ids[0]
    assert refs == [new_id, a1], "refs 以 body 标记顺序为准（新图在前）"
    assert f"{{img:{new_id}}}" in saved["body"], "占位必须替换为实际 asset_id"
    assert "{{img:#0}}" not in saved["body"], "占位不得残留"
    assert new_id in (store.get_task("t_c_marker").scope.get("task_assets") or []), \
        "新图必须入任务上传台账"


def test_edit_with_images_placeholder_index_out_of_range_rejected(cweb, task_manual):
    """{{img:#3}} 超出本次上传范围 → 400；整体不生效（不落盘/不登记/不改
    scope）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n{{img:#3}}\n段二。"
    before_scope = _scope_fingerprint(store, "t_c_marker")
    before_files = _asset_file_names(settings)
    before_assets = len(store.list_assets())
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"upload_index": 0}]},
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 400, resp.text
    assert _scope_fingerprint(store, "t_c_marker") == before_scope
    assert _asset_file_names(settings) == before_files, "失败不得遗留新图文件"
    assert len(store.list_assets()) == before_assets, "失败不得新增资产行"


def test_edit_with_images_marker_set_must_match_images_slots(cweb, task_manual):
    """body 标记集合（占位替换后）须与 images 槽位一致 → 不一致 400。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n{{img:#0}}\n段二。\n" + _marker(a1) + "\n段三。"
    before_scope = _scope_fingerprint(store, "t_c_marker")
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"upload_index": 0}]},  # 缺 a1 槽位
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 400, resp.text
    assert a1 in resp.json()["detail"], "必须指明 body 独有的 a1"
    assert _scope_fingerprint(store, "t_c_marker") == before_scope


def test_edit_with_images_duplicate_placeholder_rejected(cweb, task_manual):
    """一图一位对占位同样适用：同一 #n 出现两个占位标记 → 400。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n{{img:#0}}\n段二。\n{{img:#0}}\n段三。"
    before_scope = _scope_fingerprint(store, "t_c_marker")
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"upload_index": 0}]},
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 400, resp.text
    assert _scope_fingerprint(store, "t_c_marker") == before_scope


def test_edit_with_images_body_marker_order_wins_over_slots_order(cweb, task_manual):
    """images 槽位顺序与 body 标记顺序不同 → 以 body 标记顺序落库
    （images 仅用于解析上传项与校验引用）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "段一。\n{{img:#0}}\n段二。\n" + _marker(a1) + "\n段三。"
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"asset_id": a1}, {"upload_index": 0}]},
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 200, resp.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    refs = [r["asset_id"] for r in saved["image_refs"]]
    doc_ids = {i["asset_id"] for d in
               client.get("/api/tasks/t_c_marker/result").json()["documents"]
               for i in d["images"]}
    new_id = next(r for r in refs if r not in doc_ids)
    assert refs == [new_id, a1], "body 标记顺序（新图在前）为准"


def test_edit_with_images_without_markers_keeps_slots_order(cweb, task_manual):
    """回归：body 无标记时 refs = images 槽位顺序（现状不变）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    body = "（虚构）普通正文，无内嵌标记。"
    resp = client.post(
        f"/api/tasks/t_c_marker/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "body": body,
                      "images": [{"asset_id": a1}, {"upload_index": 0}]},
                     files=[("new.png", _png_bytes())]))
    assert resp.status_code == 200, resp.text
    saved = _saved_object(client, "t_c_marker", obj["object_id"])
    refs = [r["asset_id"] for r in saved["image_refs"]]
    doc_ids = {i["asset_id"] for d in
               client.get("/api/tasks/t_c_marker/result").json()["documents"]
               for i in d["images"]}
    new_id = next(r for r in refs if r not in doc_ids)
    assert refs == [a1, new_id], "无标记 = 旧格式，槽位顺序即 refs 顺序"
