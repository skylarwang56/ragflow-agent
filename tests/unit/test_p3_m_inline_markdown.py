"""P3 集成（M）：知识 Markdown 图文内嵌标记渲染（C4 接手实现）。

冻结契约（frozen-contract.md §2a/§4，用户 2026-11-11 确认口径）：
- 有标记时正文标记顺序为唯一权威；编译把 ``{{img:<asset_id>}}`` 独立行
  原位渲染为既有资产图片引用（``![图注]({{asset_url:<id>}})``）；
- ``UnitPart.body`` 保留原文（标记不改动）；
- 覆盖普通对象与单流程前置正文（process preamble 路径）；
- 无标记 = 旧格式，行为完全不变（正文后附图）；
- 标记引用与登记资产不一致 → 默认拒绝（缺图阻断，不静默降级）；
- 业务哈希确定性：同输入同哈希；标记位置变化 → 哈希随内容变化。

M 为 knowledge/compiler.py 与 render.py 本次修改的唯一写入者（用户
2026-11-11 授权："如由你接手，也请明确唯一写入者"；台账 R10）。
"""
from __future__ import annotations

import hashlib

import pytest

from brflow.errors import ContractError
from brflow.knowledge.compiler import compile_bundle
from brflow.knowledge.contracts import (
    ApprovalRef,
    asset_url_token,
    is_asset_url_token,
)
from brflow.models.assets import Asset, AssetOrigin
from brflow.models.enums import ObjectType, ReviewState
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.knowledge import render
from brflow.review.workbench import is_image_marker_line as wb_is_marker
from brflow.export.knowledge_markdown import markdown_export_payload
from tests.unit.delivery_samples import FAKE_PNG_BYTES, FAKE_PNG_SHA256

# ---------------------------------------------------------------------------
# 虚构输入构造（M 自建，沿用 test_delivery_b_compile.py 的夹具口径）
# ---------------------------------------------------------------------------


def _src(para: int, doc_id: str = "doc_m_demo") -> object:
    from brflow.models.objects import SourceRef

    return SourceRef(
        document_id=doc_id,
        locator={"type": "docx_paragraph", "paragraph_index": para,
                 "heading_path": ["虚构手册"]},
        excerpt_hash=hashlib.sha256(f"{doc_id}:{para}".encode()).hexdigest(),
    )


def _sec(oid, title, body, *, para=1, image_refs=(), labels=("general",)):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.SECTION, title=title,
        body=body, image_refs=list(image_refs), applicability={},
        source_refs=[_src(para)], access_labels=list(labels),
        review_state=ReviewState.APPROVED, created_in_task="task_m_demo")


def _step(oid, title, body, *, para=2, labels=("general",)):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.STEP, title=title,
        body=body, image_refs=[], applicability={},
        source_refs=[_src(para)], access_labels=list(labels),
        review_state=ReviewState.APPROVED, created_in_task="task_m_demo")


def _proc(oid, title, *, body="", image_refs=(), para=1):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.PROCESS, title=title,
        body=body, image_refs=list(image_refs), applicability={},
        source_refs=[_src(para)], access_labels=["general"],
        review_state=ReviewState.APPROVED, created_in_task="task_m_demo")


def _asset(aid, *, caption=None):
    cap = caption if caption is not None else f"（{aid} 虚构图注）"
    return Asset(
        asset_id=aid, kind="image",
        rel_path=f"assets/demo/{aid}.png", sha256=FAKE_PNG_SHA256,
        byte_size=len(FAKE_PNG_BYTES), origin=AssetOrigin.REAL,
        source_ref={"caption": cap}, access_labels=["general"])


def _rel(flow, step, pos):
    return FlowStepRef(flow_object_id=flow, flow_version=1,
                       step_object_id=step, step_version=1,
                       position=pos, conditions={})


DEMO_ASSETS_ROOT = "C:\\brflow-m-demo\\data\\assets"


def _inputs(objects, *, relations=(), assets=()):
    approvals = [ApprovalRef(object_id=o.object_id, version=o.version,
                             record_hash=f"rec-{o.object_id}-v{o.version}",
                             decided_by="rev-m-1",
                             decided_at="2026-11-11T09:00:00+08:00")
                 for o in objects]
    from brflow.knowledge.contracts import CompileInputs

    return CompileInputs(
        task_id="task_m_demo", actor="M", objects=list(objects),
        flow_relations=list(relations), assets=list(assets),
        assets_root=DEMO_ASSETS_ROOT, asset_consistency={},
        approvals=approvals, unit_overrides=[], max_unit_chars=20000,
        source_sha256="c" * 64)


# ---------------------------------------------------------------------------
# 普通对象：标记原位渲染、UnitPart.body 原文保留、以正文标记顺序为准
# ---------------------------------------------------------------------------


def test_section_inline_marker_renders_between_paragraphs():
    body = "第一段：确认受试者信息（虚构演示）。\n{{img:img_m_01}}\n第二段：核对完成后继续（虚构演示）。"
    obj = _sec("sec_m_001", "1.1 确认受试者（虚构演示）", body,
               image_refs=["img_m_01"])
    bundle = compile_bundle(_inputs([obj], assets=[_asset("img_m_01")]))
    unit = bundle.units[0]
    lines = unit.body_text.splitlines()
    i_p1 = next(i for i, ln in enumerate(lines) if ln.startswith("第一段"))
    i_img = next(i for i, ln in enumerate(lines) if "asset_url:img_m_01" in ln)
    i_p2 = next(i for i, ln in enumerate(lines) if ln.startswith("第二段"))
    assert i_p1 < i_img < i_p2, f"图片应渲染在两段之间：{lines}"
    tok = asset_url_token("img_m_01")
    assert lines[i_img] == f"![（img_m_01 虚构图注）]({tok})"
    assert is_asset_url_token(tok)
    # 不再追加尾部图片行（占位只出现一次）
    assert sum("asset_url:img_m_01" in ln for ln in lines) == 1
    # UnitPart.body 保留原文（标记不改动）
    assert unit.parts[0].body == body
    assert "{{img:img_m_01}}" in unit.parts[0].body
    assert "{{img:" not in unit.body_text.replace("{{img:", "", 0) or \
        "{{img:" not in unit.body_text  # 渲染正文无标记残留
    assert unit.asset_refs == ["img_m_01"]


def test_marker_order_follows_body_not_image_refs():
    body = ("开头段（虚构）。\n{{img:img_m_02}}\n中段（虚构）。\n{{img:img_m_01}}\n结尾段（虚构）。")
    obj = _sec("sec_m_002", "1.2 顺序权威（虚构演示）", body,
               image_refs=["img_m_01", "img_m_02"])
    bundle = compile_bundle(_inputs([obj], assets=[_asset("img_m_01"),
                                                   _asset("img_m_02")]))
    text = bundle.units[0].body_text
    assert text.index("asset_url:img_m_02") < text.index("asset_url:img_m_01"), \
        "渲染顺序必须以正文标记出现顺序为准（而非 image_refs 顺序）"


def test_old_format_without_markers_keeps_trailing_images():
    body = "旧格式正文：只有一段（虚构演示）。"
    obj = _sec("sec_m_003", "1.3 旧格式（虚构演示）", body,
               image_refs=["img_m_01"])
    bundle = compile_bundle(_inputs([obj], assets=[_asset("img_m_01")]))
    unit = bundle.units[0]
    lines = unit.body_text.splitlines()
    assert unit.parts[0].body == body
    assert lines[-1] == f"![（img_m_01 虚构图注）]({asset_url_token('img_m_01')})", \
        "旧格式：图片仍按引用顺序渲染在正文后（行为不变）"
    assert "{{img:" not in unit.body_text


# ---------------------------------------------------------------------------
# 单流程前置正文：process preamble 路径
# ---------------------------------------------------------------------------


def test_process_preamble_inline_marker():
    flow = _proc("proc_m_001", "流程A 完整操作（虚构演示）",
                 body="流程前置说明第一段（虚构）。\n{{img:img_m_01}}\n流程前置说明第二段（虚构）。",
                 image_refs=["img_m_01"])
    s1 = _step("step_m_001", "步骤1（虚构演示）", "步骤1正文（虚构）。", para=3)
    s2 = _step("step_m_002", "步骤2（虚构演示）", "步骤2正文（虚构）。", para=4)
    bundle = compile_bundle(_inputs([flow, s1, s2],
                                    relations=[_rel("proc_m_001", "step_m_001", 1),
                                               _rel("proc_m_001", "step_m_002", 2)],
                                    assets=[_asset("img_m_01")]))
    unit = bundle.units[0]
    lines = unit.body_text.splitlines()
    i_pre1 = next(i for i, ln in enumerate(lines) if ln.startswith("流程前置说明第一段"))
    i_img = next(i for i, ln in enumerate(lines) if "asset_url:img_m_01" in ln)
    i_pre2 = next(i for i, ln in enumerate(lines) if ln.startswith("流程前置说明第二段"))
    assert i_pre1 < i_img < i_pre2, f"前置正文图片应原位渲染：{lines}"
    # 前置配图不再尾部重复；步骤 part 不受影响
    assert sum("asset_url:img_m_01" in ln for ln in lines) == 1
    assert "步骤1正文（虚构）。" in unit.body_text


def test_process_preamble_without_markers_unchanged():
    flow = _proc("proc_m_002", "流程B 旧格式（虚构演示）",
                 body="流程前置说明（虚构，无标记）。",
                 image_refs=["img_m_01"])
    s1 = _step("step_m_003", "步骤1（虚构演示）", "步骤1正文（虚构）。", para=3)
    bundle = compile_bundle(_inputs([flow, s1],
                                    relations=[_rel("proc_m_002", "step_m_003", 1)],
                                    assets=[_asset("img_m_01")]))
    text = bundle.units[0].body_text
    body_pos = text.index("流程前置说明（虚构，无标记）。")
    img_pos = text.index("asset_url:img_m_01")
    assert body_pos < img_pos, "旧格式前置正文：配图仍渲染在前置块之后"


# ---------------------------------------------------------------------------
# 默认拒绝：引用不一致 / 未登记资产
# ---------------------------------------------------------------------------


def test_marker_not_in_image_refs_rejected():
    body = "段落一（虚构）。\n{{img:img_m_99}}\n段落二（虚构）。"
    obj = _sec("sec_m_004", "1.4 引用不一致（虚构演示）", body,
               image_refs=["img_m_01"])
    with pytest.raises(ContractError):
        compile_bundle(_inputs([obj], assets=[_asset("img_m_01"),
                                              _asset("img_m_99")]))


def test_marker_references_unregistered_asset_rejected():
    body = "段落一（虚构）。\n{{img:img_m_77}}\n段落二（虚构）。"
    obj = _sec("sec_m_005", "1.5 未登记资产（虚构演示）", body,
               image_refs=["img_m_77"])
    with pytest.raises(ContractError):
        compile_bundle(_inputs([obj], assets=[_asset("img_m_01")]))


def test_duplicate_marker_rejected():
    body = "段落一（虚构）。\n{{img:img_m_01}}\n段落二（虚构）。\n{{img:img_m_01}}\n段落三（虚构）。"
    obj = _sec("sec_m_006", "1.6 重复标记（虚构演示）", body,
               image_refs=["img_m_01"])
    with pytest.raises(ContractError):
        compile_bundle(_inputs([obj], assets=[_asset("img_m_01")]))


# ---------------------------------------------------------------------------
# 业务哈希与 Markdown 回读
# ---------------------------------------------------------------------------


def test_business_hash_deterministic_and_content_sensitive():
    body_marked = "段落一（虚构）。\n{{img:img_m_01}}\n段落二（虚构）。"
    obj_a = _sec("sec_m_007", "1.7 哈希（虚构演示）", body_marked,
                 image_refs=["img_m_01"])
    b1 = compile_bundle(_inputs([obj_a], assets=[_asset("img_m_01")]))
    b2 = compile_bundle(_inputs([obj_a], assets=[_asset("img_m_01")]))
    assert b1.business_sha256 == b2.business_sha256
    obj_b = _sec("sec_m_007", "1.7 哈希（虚构演示）",
                 "段落一（虚构）。\n段落二（虚构）。\n{{img:img_m_01}}",
                 image_refs=["img_m_01"])
    b3 = compile_bundle(_inputs([obj_b], assets=[_asset("img_m_01")]))
    assert b1.business_sha256 != b3.business_sha256, "标记位置变化必须反映进业务哈希"


def test_markdown_payload_readback_has_image_between_paragraphs():
    body = "第一段（虚构）。\n{{img:img_m_01}}\n第二段（虚构）。"
    obj = _sec("sec_m_008", "1.8 回读（虚构演示）", body,
               image_refs=["img_m_01"])
    bundle = compile_bundle(_inputs([obj], assets=[_asset("img_m_01")]))
    payload, manifest = markdown_export_payload(bundle)
    text = payload.decode("utf-8")
    lines = text.splitlines()
    i_p1 = next(i for i, ln in enumerate(lines) if ln.startswith("第一段"))
    i_img = next(i for i, ln in enumerate(lines) if "asset_url:img_m_01" in ln)
    i_p2 = next(i for i, ln in enumerate(lines) if ln.startswith("第二段"))
    assert i_p1 < i_img < i_p2
    assert is_asset_url_token(asset_url_token("img_m_01"))
    # 校验器已把正文占位绑定到登记资产（bundle 交叉校验通过才构造成功）
    assert manifest["business_sha256"] == bundle.business_sha256


# ---------------------------------------------------------------------------
# render 层与 workbench 层标记语法一致性（契约钉死，防两处正则漂移）
# ---------------------------------------------------------------------------


def test_render_and_workbench_marker_syntax_agree():
    corpus = [
        "{{img:ast_x}}",
        "  {{img:ast_x}}  ",
        "{{img:ast_x}} 尾随文字",
        "前导文字 {{img:ast_x}}",
        "{{img:}}",
        "{{img:ast x}}",
        "{{ IMG:ast_x }}",
        "普通段落",
        "",
    ]
    for line in corpus:
        assert (render.is_image_marker_line(line) is not None) == \
            (wb_is_marker(line) is not None), f"两处标记判定必须一致：{line!r}"
