"""CLI 查询文本渲染单测（PR-4）：formal 三形态的渲染分支。

e2e 只能覆盖 formal 空集（无发布通道）；visible/filtered 形态经直插 PUBLISHED
的 service 返回结构（tests/unit/test_query_service.py 用例 5b）在此渲染层钉住：
空集/过滤 → 中文说明行（过滤附计数，不泄漏内容）；非空 → 每载荷一行 JSON。
"""
import json

from brflow.cli import _render_query


def test_render_query_formal_empty():
    out = _render_query({"complete": False, "results": [], "reason": "P0 无发布能力：x"})
    assert "模式：formal" in out and "空集" in out and "P0 无发布能力：x" in out
    assert "已过滤" not in out


def test_render_query_formal_filtered_shows_count_only():
    out = _render_query({"complete": False, "results": [],
                         "reason": "目标存在已发布内容，但当前身份不可见，已按权限过滤",
                         "filtered_count": 2})
    assert "空集" in out and "已过滤" in out and "2" in out
    # 过滤形态只给计数：不渲染任何对象内容
    assert "揭盲" not in out and "object_id" not in out


def test_render_query_formal_visible_json_lines():
    payload = {"object_id": "obj_x", "version": 1, "title": "已发布公开步骤（虚构）",
               "body": "正文", "otype": "step", "applicability": {}, "images": []}
    out = _render_query({"complete": True, "results": [payload]})
    assert "模式：formal" in out and "1" in out
    # 载荷以 JSON 行完整呈现（可机器复核，不丢字段）
    assert json.dumps(payload, ensure_ascii=False, sort_keys=True) in out
