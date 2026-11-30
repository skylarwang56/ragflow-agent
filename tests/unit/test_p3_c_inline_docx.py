"""P3 会话 C 增量：DOCX 导出按图文内嵌标记位置嵌图（冻结契约 §2a）。

- 有标记对象：标记行原位嵌入图片+图注（页面/DOCX/MD 三处同序的 DOCX 侧）；
  图号按文档内出现顺序连续编号；
- 旧格式对象（body 无标记）：维持现状——全部配图按 refs 顺序附在正文后，
  图号沿用原图号规则（图1..图N 按 refs 顺序）；
- 标记引用了该对象 image_refs 之外的资产 → 引用一致性报错，不静默跳过
  （默认拒绝纪律；保存路径已保证 refs==标记集合，漂移即数据异常）。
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

    src = docxkit.build_manual(settings.data_root.parent / "src_inline_docx.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_c_docx", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, store.engine, "t_c_docx", registry.actor("alice"))
    return store.get_task("t_c_docx")


# ---------------------------------------------------------------- 工具

def _marker(aid: str) -> str:
    return "{{img:" + aid + "}}"


def _doc_image_ids(store, task) -> list[str]:
    ids = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        ids.extend(document_asset_bindings(store, d).values())
    return ids


def _pick_no_image(cweb, task) -> dict:
    client, _, _, _ = cweb
    body = client.get(f"/api/tasks/{task.task_id}/result").json()
    return next(o for o in body["objects"] if not o["image_refs"])


def _patch_marker_object(client, task_id: str, obj: dict, body: str,
                         refs: list[str]) -> None:
    resp = client.patch(
        f"/api/tasks/{task_id}/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "body": body,
              "image_refs": refs, "reason": "（虚构）图文顺序调整"})
    assert resp.status_code == 200, resp.text


def _export_docx_bytes(client, task_id: str) -> bytes:
    resp = client.post(f"/api/tasks/{task_id}/export-docx")
    assert resp.status_code == 200, resp.text
    dl = client.get(resp.json()["download_url"])
    assert dl.status_code == 200
    return dl.content


def _doc_sequence(data: bytes) -> list[tuple[str, str]]:
    """正文级内容序列：("image", "") 图片段 / ("text", 文本) 段落（表格内容
    不在 doc.paragraphs 顶层，不影响对象正文断言）。"""
    from docx import Document
    from docx.oxml.ns import qn
    from io import BytesIO

    doc = Document(BytesIO(data))
    seq = []
    for p in doc.paragraphs:
        if p._element.findall(".//" + qn("w:drawing")):
            seq.append(("image", ""))
        elif p.text.strip():
            seq.append(("text", p.text.strip()))
    return seq


def _index_of(seq: list[tuple[str, str]], text: str) -> int:
    for i, (kind, value) in enumerate(seq):
        if kind == "text" and text in value:
            return i
    raise AssertionError(f"序列中找不到文本：{text!r}")


# ------------------------------------------------------------- API 级行为

def test_docx_image_embedded_between_paragraphs_per_marker(cweb, task_manual):
    """验收主场景（DOCX 侧）：图拖到两段之间并保存 → 导出 DOCX 中图片在
    两段之间，图注紧随其后。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, _ = _doc_image_ids(store, task_manual)
    obj = _pick_no_image(cweb, task_manual)
    _patch_marker_object(
        client, "t_c_docx", obj,
        "（虚构）开头段。\n" + _marker(a1) + "\n（虚构）中间段。\n（虚构）结尾段。",
        [a1])
    seq = _doc_sequence(_export_docx_bytes(client, "t_c_docx"))
    i = _index_of(seq, "（虚构）开头段。")
    assert seq[i + 1][0] == "image", "标记位置必须嵌图"
    assert seq[i + 2][1].startswith("图1"), "图注紧随图片"
    assert "（虚构）中间段。" in seq[i + 3][1], "图片之后是第二段"


def test_docx_marker_order_numbering_follows_document_order(cweb, task_manual):
    """图号按文档内出现顺序连续编号：body 标记顺序 [a2, a1] → 第一张图 图1、
    第二张图 图2。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick_no_image(cweb, task_manual)
    _patch_marker_object(
        client, "t_c_docx", obj,
        "（虚构）段甲。\n" + _marker(a2) + "\n（虚构）段乙。\n" + _marker(a1)
        + "\n（虚构）段丙。",
        [a2, a1])
    seq = _doc_sequence(_export_docx_bytes(client, "t_c_docx"))
    i = _index_of(seq, "（虚构）段甲。")
    assert seq[i + 1][0] == "image"
    assert seq[i + 2][1].startswith("图1")
    assert seq[i + 3][1] == "（虚构）段乙。"
    assert seq[i + 4][0] == "image"
    assert seq[i + 5][1].startswith("图2"), "第二张图按出现顺序编为 图2"
    assert seq[i + 6][1] == "（虚构）段丙。"


def test_docx_old_format_keeps_images_after_body_and_refs_order(cweb, task_manual):
    """回归（旧格式）：body 无标记 → 全部配图按 refs 顺序附在正文后，图号
    沿用原图号规则（图1、图2 按 refs 顺序），正文内不出现图片。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick_no_image(cweb, task_manual)
    resp = client.patch(
        f"/api/tasks/t_c_docx/objects/{obj['object_id']}",
        json={"base_version": obj["version"],
              "body": "（虚构）旧格式第一段。\n（虚构）旧格式第二段。",
              "image_refs": [a2, a1]})
    assert resp.status_code == 200, resp.text
    seq = _doc_sequence(_export_docx_bytes(client, "t_c_docx"))
    i_first = _index_of(seq, "（虚构）旧格式第一段。")
    i_last = _index_of(seq, "（虚构）旧格式第二段。")
    assert not any(k == "image" for k, _ in seq[i_first:i_last + 1]), \
        "旧格式正文段落之间不得出现图片"
    # 本对象区间：最后一段正文之后、来源简注（无则文档末尾）之前
    i_src = next((i for i in range(i_last + 1, len(seq))
                  if seq[i][0] == "text" and seq[i][1].startswith("来源：")),
                 len(seq))
    region = seq[i_last + 1:i_src]
    assert len(region) == 4, "本对象恰为：图、图注、图、图注"
    assert region[0][0] == "image"
    assert region[1][1].startswith("图1"), "图1 = refs[0]（a2）"
    assert region[2][0] == "image"
    assert region[3][1].startswith("图2"), "图2 = refs[1]（a1）"


# ------------------------------------------------------- 渲染函数直测

def _fake_png(tmp_path: Path, name: str, color) -> Path:
    from PIL import Image

    p = tmp_path / name
    Image.new("RGB", (24, 24), color).save(p, "PNG")
    return p


def _fake_asset(aid: str, rel_path) -> "object":
    from brflow.models.assets import Asset
    from brflow.models.enums import AssetOrigin
    from brflow.hashing import sha256_hex

    data = Path(rel_path).read_bytes()
    return Asset(asset_id=aid, rel_path=str(rel_path),
                 sha256=sha256_hex(data), byte_size=len(data),
                 origin=AssetOrigin.SIMULATED)


def _fake_object(body: str, refs: list[str]) -> "object":
    from brflow.models.enums import ObjectType
    from brflow.models.objects import ObjectVersion

    return ObjectVersion(object_id="obj_docx", version=2, otype=ObjectType.SECTION,
                         title="（虚构）标题", body=body, image_refs=refs)


def test_render_inline_and_leftover_refs(tmp_path):
    """混合：a1 内嵌于两段之间；a2 未被标记引用（历史漂移防御路径）→ 依
    旧规则附在正文后，图号接续文档顺序（内嵌 图1、剩余 图2）。组合方式与
    _render_object 一致：render_body_inline + _add_images(skip_ids)。"""
    from docx import Document as new_document
    from io import BytesIO

    from brflow.export.docx import _add_images, render_body_inline

    p1 = _fake_png(tmp_path, "a1.png", (10, 20, 30))
    p2 = _fake_png(tmp_path, "a2.png", (40, 50, 60))
    assets = {"ast_a1": _fake_asset("ast_a1", p1),
              "ast_a2": _fake_asset("ast_a2", p2)}
    obj = _fake_object("前段。\n{{img:ast_a1}}\n后段。", ["ast_a1", "ast_a2"])
    doc = new_document()
    next_n = render_body_inline(doc, obj, assets, {})
    assert next_n == 2, "内嵌 1 张后下一图号为 2"
    _add_images(doc, obj, assets, {}, skip_ids=frozenset({"ast_a1"}),
                figure_start=next_n)
    buf = io.BytesIO()
    doc.save(buf)
    seq = _doc_sequence(buf.getvalue())
    i = _index_of(seq, "前段。")
    assert seq[i + 1][0] == "image", "a1 按标记原位嵌入"
    assert seq[i + 2][1].startswith("图1")
    assert seq[i + 3][1] == "后段。"
    assert seq[i + 4][0] == "image", "a2 未被标记引用，附在正文后"
    assert seq[i + 5][1].startswith("图2"), "图号接续文档顺序"


def test_render_marker_not_in_refs_raises(tmp_path):
    """标记引用了 image_refs 之外的资产 → ExportInconsistentError（不静默
    跳过、不外泄未授权内容）。"""
    from docx import Document as new_document

    import pytest as _pytest

    from brflow.errors import ExportInconsistentError
    from brflow.export.docx import render_body_inline

    p1 = _fake_png(tmp_path, "a1.png", (10, 20, 30))
    assets = {"ast_a1": _fake_asset("ast_a1", p1)}
    obj = _fake_object("前段。\n{{img:ast_ghost}}\n后段。", ["ast_a1"])
    doc = new_document()
    with _pytest.raises(ExportInconsistentError) as exc:
        render_body_inline(doc, obj, assets, {})
    assert "ast_ghost" in str(exc.value)
