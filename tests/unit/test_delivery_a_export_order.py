"""交付A：整理文档来源排序回归（执行单 §7/§14.4——随机对象 ID 不得决定顺序）。

已证实缺陷：export/docx.py 按 sorted(object_versions)（随机 object_id）决定
流程章节与"其他内容"的顺序——同一资料重新导入后顺序漂移。
修复规则（确定性，不依赖随机 ID）：
1. 流程内部步骤顺序属流程关系（position）——既有行为，保持；
2. 流程章节之间、普通章节之间按来源定位（paragraph_index）升序；
3. 有用户保存的显式顺序（explicit_order）→ 完全遵循，残缺指名拒绝；
4. 旧数据缺少来源定位时：稳定兜底 + 文档内可见提示，不静默冒充原文顺序。

导出集成测试用递减分配的 object_id 使旧代码**确定性**失败（sorted 恰为
源顺序的逆序），不是概率性红。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.errors import ExportInconsistentError  # noqa: E402
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.objects import SourceRef  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.export.source_order import order_objects, source_position  # noqa: E402
from brflow.export.docx import export_organized_docx  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402
from tests.unit.test_delivery_a_parser import (  # noqa: E402
    ACC_TITLE,
    ACT_TITLE,
    APPENDIX_TITLE,
    NOIMG_TITLE,
    ORDER_TITLE,
    SAME_TITLE,
    UNSTYLED_TITLE,
    build_delivery_a_manual,
)

DOC_TITLE = "虚构系统操作手册（交付A样例）"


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
    seed = docxkit_root_identies(settings)
    settings.identities_file.write_text(seed, encoding="utf-8")
    return store, engine, settings, load_identities(settings.identities_file)


def docxkit_root_identies(settings) -> str:
    import json

    from pathlib import Path as _P

    root = _P(__file__).resolve().parents[2]
    seed = json.loads((root / "config" / "identities.example.json").read_text(encoding="utf-8"))
    return json.dumps(seed, ensure_ascii=False)


def _obj(oid: str, para: int | None, title: str = "") -> SimpleNamespace:
    loc = {"type": "docx_paragraph", "paragraph_index": para, "heading_path": [title]} \
        if para is not None else {}
    refs = [SourceRef(document_id="doc_x", locator=loc, excerpt_hash="h")] \
        if para is not None else []
    return SimpleNamespace(object_id=oid, title=title, source_refs=refs)


# ---- source_order 模块（纯函数） ----

class TestOrderObjects:
    def test_orders_by_source_paragraph_index(self):
        a, b, c = _obj("obj_aaa", 30, "丙"), _obj("obj_bbb", 2, "甲"), _obj("obj_ccc", 11, "乙")
        ordered, unordered = order_objects([a, b, c])
        assert [o.object_id for o in ordered] == ["obj_bbb", "obj_ccc", "obj_aaa"]
        assert unordered == []

    def test_unpositioned_objects_kept_and_reported(self):
        """无定位对象不得从输出中丢失：稳定排后，同时以 unordered_ids 如实报告。"""
        positioned = _obj("obj_p", 5, "有定位")
        floating = _obj("obj_f", None, "无定位")
        ordered, unordered = order_objects([positioned, floating])
        assert [o.object_id for o in ordered] == ["obj_p", "obj_f"]
        assert unordered == ["obj_f"]
        all_objs, all_unordered = order_objects([floating])
        assert [o.object_id for o in all_objs] == ["obj_f"]
        assert all_unordered == ["obj_f"]

    def test_tie_breaks_on_heading_path_then_title(self):
        # 码点序（非拼音序）：用 ASCII 标题使断言直观
        a = _obj("obj_a", 4, "B节")
        b = _obj("obj_b", 4, "A节")
        ordered, _ = order_objects([a, b])
        assert [o.title for o in ordered] == ["A节", "B节"]

    def test_explicit_order_followed_completely(self):
        a, b, c = _obj("obj_a", 1, "甲"), _obj("obj_b", 2, "乙"), _obj("obj_c", 3, "丙")
        ordered, unordered = order_objects([a, b, c], explicit_order=["obj_c", "obj_a", "obj_b"])
        assert [o.object_id for o in ordered] == ["obj_c", "obj_a", "obj_b"]
        assert unordered == []

    def test_explicit_order_missing_or_unknown_rejected(self):
        a, b = _obj("obj_a", 1, "甲"), _obj("obj_b", 2, "乙")
        with pytest.raises(ExportInconsistentError, match="obj_b"):
            order_objects([a], explicit_order=["obj_a", "obj_b"])   # 未知项
        with pytest.raises(ExportInconsistentError, match="obj_b"):
            order_objects([a, b], explicit_order=["obj_a"])         # 缺失项

    def test_source_position_none_without_locator(self):
        assert source_position(_obj("obj_x", None, "无")) is None
        assert source_position(SimpleNamespace(object_id="o", title="t", source_refs=[])) is None


# ---- 导出集成：章节顺序跟随原文位置，图片不重复 ----

def _build_task(store, engine, settings, registry, task_id="t_a_order"):
    src = build_delivery_a_manual(store.settings.data_root.parent / "a_manual.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def test_export_chapter_order_follows_source_position(env, monkeypatch):
    """递减分配 object_id：旧代码 sorted(ID) 恰为源顺序逆序 → 确定性失败。

    执行单 §7："普通章节与流程交错按来源定位"——顶层流程与普通章节统一按
    原文位置交错排序（流程甲→无图普通章节→流程乙 顺序不得被分组打散），
    前言保留来源位置，流程内部步骤仍按关系 position 展开。
    """
    from brflow.storage import ids as ids_mod

    counter = {"n": 0}

    def descending_id() -> str:
        counter["n"] += 1
        return f"obj_{9999 - counter['n']:04d}"

    monkeypatch.setattr(ids_mod, "new_object_id", descending_id)

    store, engine, settings, registry = env
    _build_task(store, engine, settings, registry)
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_a_order")
    from docx import Document

    doc = Document(str(settings.exports_dir / snap["artifact_root"] / "整理文档.docx"))
    headings1 = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
    # 顶层章节完全按原文位置交错：前言(隐含章节)→1.1流程→1.2普通→2.1流程→
    # 2.2普通→3.1同名×2→4.1附录；普通章节不得被集中挪到末尾
    assert headings1 == [
        DOC_TITLE,          # 前言（文档级说明，来源位置最先）
        ACC_TITLE,
        NOIMG_TITLE,
        ACT_TITLE,
        ORDER_TITLE,
        SAME_TITLE,         # 同名章节按原文先后各一章
        SAME_TITLE,
        APPENDIX_TITLE,
    ], f"顶层章节必须按原文位置交错排序：{headings1}"
    headings2 = [p.text for p in doc.paragraphs if p.style.name == "Heading 2"]
    # 二级标题只来自流程内部步骤（各自流程内按关系 position）
    assert headings2 == [
        "1.1.1 统一收集用户信息并申请账户",
        "1.1.2 模板获取",
        "2.1.1 提交激活请求",
        "2.1.2 确认激活结果",
        UNSTYLED_TITLE,     # 未样式化主题行：并入前节但步骤顺序按原文
    ], f"流程内部步骤顺序必须按关系 position：{headings2}"


def test_export_embeds_each_image_exactly_once(env):
    store, engine, settings, registry = env
    _build_task(store, engine, settings, registry)
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_a_order")
    from docx import Document

    doc = Document(str(settings.exports_dir / snap["artifact_root"] / "整理文档.docx"))
    assert len(doc.inline_shapes) == 3, "三张配图各嵌入一次（重复引用缺陷不得复发）"


def test_export_without_source_position_notice(env):
    """无来源定位的旧数据：稳定兜底排序，但文档内给出可见提示（不静默）。"""
    store, engine, settings, registry = env
    _build_task(store, engine, settings, registry)
    task = store.get_task("t_a_order")
    import json

    from sqlalchemy import text

    # 模拟旧数据：抹去全部对象的来源 locator
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET source_refs='[]' WHERE created_in_task=:t"),
            {"t": "t_a_order"})
    assert task.scope  # scope 不变，仅对象行缺定位
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_a_order")
    from docx import Document

    all_text = "\n".join(
        p.text for p in
        Document(str(settings.exports_dir / snap["artifact_root"] / "整理文档.docx")).paragraphs)
    assert "不代表原文顺序" in all_text, "缺少来源定位时必须在文档中提示顺序不可靠"
