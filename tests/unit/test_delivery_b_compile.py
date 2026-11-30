"""B 交付：完整主题编译器测试（执行单 §8/§14.5，§15 为当前事实基准）。

验证边界（全部虚构数据，无真实 IRTON 正文/图片/凭据）：
- 一个完整业务主题一个 unit：账号申请两子节同 unit、完整正文、不按 512 裁剪；
- 条件/来源/配图引用/冲突警示不丢失；
- 流程内部按关系 position 排序；共享步骤在各流程完整展开、条件不串；
- 缺资产、超长、未批准、版本歧义、闭包破损、ACL 缺失均明确阻断（不静默拆片/放行）；
- 纯函数：不改输入、可重复编译得到同一业务哈希。
"""
from __future__ import annotations

import copy

import pytest

from brflow.errors import ContractError
from brflow.knowledge.compiler import COMPILER_STRATEGY_VERSION, compile_bundle
from brflow.knowledge.contracts import (
    ApprovalRef,
    CompileInputs,
    ConsistencyStatus,
    UnitOverride,
    asset_url_token,
    compute_business_hash,
    is_asset_url_token,
)
from brflow.models.assets import Asset, AssetOrigin
from brflow.models.enums import ObjectType, ReviewState
from brflow.models.objects import ObjectVersion, SourceRef
from brflow.models.relations import FlowStepRef
from tests.unit.delivery_samples import FAKE_PNG_BYTES, FAKE_PNG_SHA256

# ---------------------------------------------------------------------------
# 虚构输入构造（B 自建；不改动 delivery_samples.py）
# ---------------------------------------------------------------------------


def _src(para: int, doc_id: str = "doc_b_demo") -> SourceRef:
    import hashlib

    return SourceRef(
        document_id=doc_id,
        locator={"type": "docx_paragraph", "paragraph_index": para,
                 "heading_path": ["虚构手册"]},
        excerpt_hash=hashlib.sha256(f"{doc_id}:{para}".encode()).hexdigest(),
    )


def _sec(oid, title, body, *, para=1, image_refs=(), labels=("general",),
         state=ReviewState.APPROVED, applicability=None):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.SECTION, title=title, body=body,
        image_refs=list(image_refs), applicability=dict(applicability or {}),
        source_refs=[_src(para)], access_labels=list(labels), review_state=state,
        created_in_task="task_b_demo")


def _step(oid, title, body, *, para=1, labels=("general",), image_refs=(),
          applicability=None):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.STEP, title=title, body=body,
        image_refs=list(image_refs), applicability=dict(applicability or {}),
        source_refs=[_src(para)], access_labels=list(labels),
        review_state=ReviewState.APPROVED, created_in_task="task_b_demo")


def _proc(oid, title, *, para=1, labels=("general",), applicability=None,
          body="", image_refs=()):
    return ObjectVersion(
        object_id=oid, version=1, otype=ObjectType.PROCESS, title=title,
        body=body, image_refs=list(image_refs),
        applicability=dict(applicability or {}),
        source_refs=[_src(para)], access_labels=list(labels),
        review_state=ReviewState.APPROVED, created_in_task="task_b_demo")


def _asset(aid, *, labels=("general",), caption="（虚构图注）", rel_path=None):
    return Asset(
        asset_id=aid, kind="image",
        rel_path=rel_path if rel_path is not None else f"assets/demo/{aid}.png",
        sha256=FAKE_PNG_SHA256, byte_size=len(FAKE_PNG_BYTES),
        origin=AssetOrigin.REAL, source_ref={"caption": caption},
        access_labels=list(labels))


def _rel(flow, step, pos, *, conditions=None, flow_v=1, step_v=1):
    return FlowStepRef(flow_object_id=flow, flow_version=flow_v,
                       step_object_id=step, step_version=step_v,
                       position=pos, conditions=dict(conditions or {}))


# 虚构资产根目录（仅测试字符串，不存在对应真实目录）
DEMO_ASSETS_ROOT = "C:\\brflow-b-demo\\data\\assets"


def _inputs(objects, *, relations=(), assets=(), consistency=None, approvals=None,
            overrides=(), max_chars=20000, source_sha="b" * 64, actor="B",
            task_id="task_b_demo", assets_root=DEMO_ASSETS_ROOT):
    if approvals is None:
        approvals = [ApprovalRef(object_id=o.object_id, version=o.version,
                                 record_hash=f"rec-{o.object_id}-v{o.version}",
                                 decided_by="rev-b-1",
                                 decided_at="2026-10-30T09:00:00+08:00")
                     for o in objects]
    return CompileInputs(
        task_id=task_id, actor=actor, objects=list(objects),
        flow_relations=list(relations), assets=list(assets),
        assets_root=assets_root,
        asset_consistency=dict(consistency or {}), approvals=list(approvals),
        unit_overrides=list(overrides), max_unit_chars=max_chars,
        source_sha256=source_sha)


ACCOUNT_BODY = (
    "一、统一收集用户信息并申请账户（虚构演示正文）："
    "操作者填写演示申请表并发送申请邮件，按演示模板抄送，可与中心同时申请。\n"
    "二、中心和用户新增用模板获取（虚构演示正文）："
    "从演示系统的下载路径获取模板，上线邮件中提供另一获取方式。\n"
)


def _account_inputs(**kw):
    """账号申请完整 section（两子节在正文内）+ 无图附录 + 一张冲突图。"""
    objs = [
        _sec("sec_b_001", "1.1 账号申请（虚构演示）", ACCOUNT_BODY,
             para=3, image_refs=["img_b_01"]),
        _sec("sec_b_002", "附录A 模板下载地址（虚构演示）",
             "演示模板统一存放于演示系统下载页（无图主题，虚构正文）。", para=9),
    ]
    return _inputs(objs, assets=[_asset("img_b_01")],
                   consistency={"img_b_01": ConsistencyStatus.SOURCE_CONFLICT},
                   **kw)


# ---------------------------------------------------------------------------
# 完整主题编译：两子节同 unit、不裁剪、警示与引用保留
# ---------------------------------------------------------------------------


def test_account_theme_is_one_unit_with_both_subsections_full_text():
    bundle = compile_bundle(_account_inputs())
    # 两个顶层 section → 恰两个 unit；账号申请一个 unit，无单步/子节碎片
    assert [u.unit_id for u in bundle.units] == ["unit_sec_b_001", "unit_sec_b_002"]
    account = bundle.units[0]
    # 两个子节完整原文都在同一 unit 的正文与 part 中（不按 512 裁剪）
    assert "一、统一收集用户信息并申请账户" in account.body_text
    assert "二、中心和用户新增用模板获取" in account.body_text
    assert "可与中心同时申请" in account.body_text
    assert "上线邮件中提供另一获取方式" in account.body_text
    assert len(account.body_text) >= len(ACCOUNT_BODY)
    assert ACCOUNT_BODY.strip() in account.parts[0].body


def test_asset_placeholder_and_conflict_warning_preserved():
    bundle = compile_bundle(_account_inputs())
    account, appendix = bundle.units
    # 配图引用：占位格式合法、指向已登记资产
    assert account.asset_refs == ["img_b_01"]
    tok = asset_url_token("img_b_01")
    assert tok in account.body_text and is_asset_url_token(tok)
    # 冲突警示如实保留（正文 ⚠ 行 + unit.warnings + 资产状态）
    assert any("⚠" in w or "图文" in w for w in [account.body_text.splitlines()[-1]])
    assert account.warnings and "source_conflict" in account.warnings[0]
    asset = bundle.assets[0]
    assert asset.asset_id == "img_b_01"
    assert asset.consistency == ConsistencyStatus.SOURCE_CONFLICT
    assert asset.source_caption == "（虚构图注）"
    # 无图主题：不引用任何资产、无占位、无警示
    assert appendix.asset_refs == [] and appendix.warnings == []
    assert "{{asset_url:" not in appendix.body_text


def test_no_512_crop_for_long_topic():
    long_body = "长主题正文（虚构）。" + "x" * 3000 + "。结尾标记。"
    bundle = compile_bundle(_inputs(
        [_sec("sec_b_long", "长主题（虚构）", long_body, para=2)], max_chars=None))
    assert long_body in bundle.units[0].body_text
    assert len(bundle.units[0].body_text) > 3000


def test_conditions_sources_and_applicability_preserved():
    objs = [_sec("sec_b_cond", "带条件主题（虚构）",
                 "正文说明（虚构）：仅演示环境可用。", para=4,
                 applicability={"env": "demo"})]
    bundle = compile_bundle(_inputs(objs))
    unit = bundle.units[0]
    assert unit.applicability == {"env": "demo"}
    assert unit.source_refs == objs[0].source_refs
    assert unit.parts[0].source_refs == objs[0].source_refs
    assert unit.access_labels == ["general"]


# ---------------------------------------------------------------------------
# 流程：按关系 position 排序；共享步骤完整展开、条件不串
# ---------------------------------------------------------------------------


def _flow_inputs():
    objs = [
        _proc("proc_b_1", "数据导出流程（虚构）", para=10),
        _step("st_b_a", "发送申请（虚构）", "步骤A正文（虚构）。", para=11),
        _step("st_b_b", "获取模板（虚构）", "步骤B正文（虚构）。", para=12,
              image_refs=["img_b_01"]),
    ]
    rels = [
        _rel("proc_b_1", "st_b_a", 2, conditions={"after": "center_apply"}),
        _rel("proc_b_1", "st_b_b", 1),
    ]
    return _inputs(objs, relations=rels, assets=[_asset("img_b_01")],
                   consistency={"img_b_01": ConsistencyStatus.UNCHECKED})


def test_flow_parts_ordered_by_relation_position_not_input_order():
    bundle = compile_bundle(_flow_inputs())
    assert [u.unit_id for u in bundle.units] == ["unit_proc_b_1"]
    unit = bundle.units[0]
    # 关系 position：st_b_b=1 在前，st_b_a=2 在后（与对象给出顺序相反）
    assert [p.title for p in unit.parts] == ["获取模板（虚构）", "发送申请（虚构）"]
    assert [p.position for p in unit.parts] == [1, 2]
    # 步骤条件保存在流程关系落地处（part.applicability.flow_conditions）
    assert unit.parts[1].applicability.get("flow_conditions") == {"after": "center_apply"}
    # unit 级溯源包含流程与步骤对象
    assert [r.object_id for r in unit.object_refs] == ["proc_b_1", "st_b_b", "st_b_a"]


def test_shared_step_expanded_in_both_flows_without_condition_mixing():
    objs = [
        _proc("proc_b_1", "流程一（虚构）", para=20),
        _proc("proc_b_2", "流程二（虚构）", para=30),
        _step("st_shared", "共享步骤（虚构）", "共享步骤正文（虚构）。", para=21),
    ]
    rels = [
        _rel("proc_b_1", "st_shared", 1, conditions={"ctx": "flow_one"}),
        _rel("proc_b_2", "st_shared", 3, conditions={"ctx": "flow_two"}),
    ]
    bundle = compile_bundle(_inputs(objs, relations=rels))
    assert [u.unit_id for u in bundle.units] == ["unit_proc_b_1", "unit_proc_b_2"]
    for unit, ctx in zip(bundle.units, ("flow_one", "flow_two")):
        assert "共享步骤正文（虚构）。" in unit.body_text
        assert unit.parts[0].applicability.get("flow_conditions") == {"ctx": ctx}


# ---------------------------------------------------------------------------
# M 指示修复项①：process 自身正文与配图完整保留，并纳入资产闭包检查
# ---------------------------------------------------------------------------


def test_process_own_body_and_images_preserved_in_unit():
    proc = _proc("proc_b_own", "下单流程（虚构）", para=30,
                 body="流程总述正文（虚构）：本流程覆盖演示下单全步骤。",
                 image_refs=["img_b_flow"])
    step = _step("st_b_own", "下单步骤（虚构）", "步骤正文（虚构）。", para=31)
    bundle = compile_bundle(_inputs(
        [proc, step], relations=[_rel("proc_b_own", "st_b_own", 1)],
        assets=[_asset("img_b_flow")]))
    unit = bundle.units[0]
    # 流程自身正文进入检索正文（不丢失）
    assert "流程总述正文（虚构）：本流程覆盖演示下单全步骤。" in unit.body_text
    # 流程自身配图：占位进入正文、引用进入 unit 与 bundle 资产清单
    assert asset_url_token("img_b_flow") in unit.body_text
    assert unit.asset_refs == ["img_b_flow"]
    assert [a.asset_id for a in bundle.assets] == ["img_b_flow"]
    # 步骤仍为有序 parts（流程正文是主题级内容，不冒充步骤）
    assert [p.title for p in unit.parts] == ["下单步骤（虚构）"]


def test_process_image_included_in_asset_closure_check():
    # 流程级 image_refs 指向未登记资产 → 与对象级同等缺图阻断
    proc = _proc("proc_b_miss2", "缺图流程（虚构）", para=33,
                 image_refs=["img_b_404"])
    step = _step("st_b_miss2", "步骤（虚构）", "步骤正文（虚构）。", para=34)
    with pytest.raises(ContractError, match="img_b_404"):
        compile_bundle(_inputs(
            [proc, step], relations=[_rel("proc_b_miss2", "st_b_miss2", 1)]))


# ---------------------------------------------------------------------------
# M 指示修复项②：主题/步骤/流程关系适用条件明确渲染进检索正文（保留归属）
# ---------------------------------------------------------------------------


def test_conditions_rendered_with_attribution():
    proc = _proc("proc_b_cond", "条件流程（虚构）", para=40,
                 applicability={"env": "demo"})
    step = _step("st_b_cond", "条件步骤（虚构）", "步骤正文（虚构）。", para=41,
                 applicability={"role": "演示角色"})
    rel = _rel("proc_b_cond", "st_b_cond", 1,
               conditions={"parallel_with": "center_apply"})
    text = compile_bundle(_inputs([proc, step], relations=[rel])).units[0].body_text
    # 主题条件、步骤条件、流程关系条件各自归属渲染，值 JSON 原样（不推导业务规则）
    assert "适用条件（主题）：" in text and '"env": "demo"' in text
    assert "适用条件（步骤）：" in text and '"role": "演示角色"' in text
    assert "适用条件（流程关系）：" in text and '"parallel_with": "center_apply"' in text
    # 结构化字段保持机器可读（part.applicability 归属不变）
    unit = compile_bundle(_inputs([proc, step], relations=[rel])).units[0]
    assert unit.applicability == {"env": "demo"}
    assert unit.parts[0].applicability == {
        "role": "演示角色", "flow_conditions": {"parallel_with": "center_apply"}}


def test_section_conditions_rendered_once_at_unit_level():
    # 单成员章节：条件属于主题本身，unit 级渲染一次，不重复出 part 级行
    objs = [_sec("sec_b_cond2", "条件主题（虚构）", "正文（虚构）。", para=45,
                 applicability={"env": "demo"})]
    text = compile_bundle(_inputs(objs)).units[0].body_text
    assert "适用条件（主题）：" in text
    assert text.count('"env": "demo"') == 1


def test_merged_unit_conditions_keep_member_attribution():
    # 多成员合并：不出现"适用条件（主题）"，各成员条件挂回各自 part
    objs = [
        _sec("sec_b_cm1", "章节甲（虚构）", "甲正文（虚构）。", para=50,
             applicability={"env": "demo"}),
        _sec("sec_b_cm2", "章节乙（虚构）", "乙正文（虚构）。", para=51,
             applicability={"env": "prod"}),
    ]
    ov = UnitOverride(override_id="ov_b_cond", action="merge",
                      object_ids=["sec_b_cm1", "sec_b_cm2"],
                      unit_title="合并条件主题（虚构）")
    text = compile_bundle(_inputs(objs, overrides=[ov])).units[0].body_text
    assert "适用条件（主题）" not in text
    assert '"env": "demo"' in text and '"env": "prod"' in text
    assert text.count("适用条件（章节）：") == 2


# ---------------------------------------------------------------------------
# M 三次复核缺陷修复：多 process 合并 / process+section 混合合并时，
# 各流程成员自身的条件、正文、配图必须按成员归属保留（结构与正文双保留）
# ---------------------------------------------------------------------------


def test_merged_multi_process_conditions_bodies_images_preserved():
    proc1 = _proc("proc_b_m1", "流程甲（虚构）", para=60,
                  body="甲流程总述（虚构）：覆盖演示环境申请。",
                  image_refs=["img_b_m1"], applicability={"env": "demo"})
    st1 = _step("st_b_m1", "甲步骤（虚构）", "甲步骤正文（虚构）。", para=61)
    proc2 = _proc("proc_b_m2", "流程乙（虚构）", para=62,
                  body="乙流程总述（虚构）：覆盖演示环境发布。",
                  image_refs=["img_b_m2"], applicability={"env": "prod"})
    st2 = _step("st_b_m2", "乙步骤（虚构）", "乙步骤正文（虚构）。", para=63)
    ov = UnitOverride(override_id="ov_b_mproc", action="merge",
                      object_ids=["proc_b_m1", "proc_b_m2"],
                      unit_title="合并流程主题（虚构）")
    bundle = compile_bundle(_inputs(
        [proc1, st1, proc2, st2],
        relations=[_rel("proc_b_m1", "st_b_m1", 1),
                   _rel("proc_b_m2", "st_b_m2", 1)],
        assets=[_asset("img_b_m1"), _asset("img_b_m2")], overrides=[ov]))
    unit = bundle.units[0]
    text = unit.body_text
    # 各流程成员条件进入正文，归属到各自流程成员（值 JSON 原样，不推导）
    assert "适用条件（流程）：" in text
    assert '"env": "demo"' in text and '"env": "prod"' in text
    # 各流程成员正文与配图按成员归属保留（带各自 H2，不混入主题级前置）
    assert "## 流程甲（虚构）" in text and "## 流程乙（虚构）" in text
    assert "甲流程总述（虚构）：覆盖演示环境申请。" in text
    assert "乙流程总述（虚构）：覆盖演示环境发布。" in text
    assert asset_url_token("img_b_m1") in text and asset_url_token("img_b_m2") in text
    # 结构化保留：每个流程成员条件都在自身 part（修复前第二流程条件在 Bundle 丢失）
    by_title = {p.title: p for p in unit.parts}
    assert by_title["流程甲（虚构）"].applicability == {"env": "demo"}
    assert by_title["流程乙（虚构）"].applicability == {"env": "prod"}
    # 成员顺序：甲流程、甲步骤、乙流程、乙步骤；position 连续
    assert [p.title for p in unit.parts] == [
        "流程甲（虚构）", "甲步骤（虚构）", "流程乙（虚构）", "乙步骤（虚构）"]
    assert [p.position for p in unit.parts] == [1, 2, 3, 4]
    # 配图进 unit 引用与 bundle 资产清单（闭包校验覆盖流程成员配图）
    assert unit.asset_refs == ["img_b_m1", "img_b_m2"]
    assert {a.asset_id for a in bundle.assets} == {"img_b_m1", "img_b_m2"}
    # 多成员 unit 不出主题级条件行（条件归各成员，不混归属）
    assert "适用条件（主题）" not in text


def test_mixed_section_process_merge_keeps_each_member_conditions():
    sec = _sec("sec_b_mix1", "混合章节（虚构）", "章节正文（虚构）。", para=70,
               applicability={"scope": "chapter"})
    proc = _proc("proc_b_mix2", "混合流程（虚构）", para=71,
                 body="混合流程总述（虚构）：覆盖申请动作。",
                 applicability={"env": "stage"})
    st = _step("st_b_mix", "混合步骤（虚构）", "混合步骤正文（虚构）。", para=72)
    ov = UnitOverride(override_id="ov_b_mix", action="merge",
                      object_ids=["sec_b_mix1", "proc_b_mix2"],
                      unit_title="混合主题（虚构）")
    unit = compile_bundle(_inputs(
        [sec, proc, st], relations=[_rel("proc_b_mix2", "st_b_mix", 1)],
        overrides=[ov])).units[0]
    text = unit.body_text
    # 章节条件归章节、流程条件归流程成员，各成一行
    assert "适用条件（章节）：" in text and '"scope": "chapter"' in text
    assert "适用条件（流程）：" in text and '"env": "stage"' in text
    assert "混合流程总述（虚构）：覆盖申请动作。" in text
    assert "## 混合流程（虚构）" in text
    # 结构化：章节与流程成员条件分别保留在各自 part
    by_title = {p.title: p for p in unit.parts}
    assert by_title["混合章节（虚构）"].applicability == {"scope": "chapter"}
    assert by_title["混合流程（虚构）"].applicability == {"env": "stage"}
    assert [p.title for p in unit.parts] == [
        "混合章节（虚构）", "混合流程（虚构）", "混合步骤（虚构）"]
    assert "适用条件（主题）" not in text


# ---------------------------------------------------------------------------
# 阻断路径：缺图 / 超长 / 未批准 / 版本歧义 / 闭包 / ACL / 输入异常
# ---------------------------------------------------------------------------


def test_missing_asset_blocks_compile():
    objs = [_sec("sec_b_miss", "缺图主题（虚构）", "正文（虚构）。", para=5,
                 image_refs=["img_b_404"])]
    with pytest.raises(ContractError, match="img_b_404"):
        compile_bundle(_inputs(objs))


def test_overlong_unit_blocks_explicitly():
    body = "y" * 500
    with pytest.raises(ContractError, match="超长|超过"):
        compile_bundle(_inputs([_sec("sec_b_big", "超长主题（虚构）", body, para=6)],
                               max_chars=100))


def test_unapproved_object_rejected_state_and_record_double_check():
    objs = [_sec("sec_b_ap", "待审主题（虚构）", "正文（虚构）。", para=7,
                 state=ReviewState.PENDING_REVIEW)]
    # 状态侧不通过：即使有批准记录也拒绝（双查）
    with pytest.raises(ContractError, match="sec_b_ap"):
        compile_bundle(_inputs(objs))
    # 记录侧不通过：状态 approved 但缺批准记录同样拒绝
    objs_ok = [_sec("sec_b_ap2", "无记录主题（虚构）", "正文（虚构）。", para=7)]
    with pytest.raises(ContractError, match="sec_b_ap2"):
        compile_bundle(_inputs(objs_ok, approvals=[]))


def test_duplicate_or_ambiguous_versions_rejected():
    o1 = _sec("sec_b_v", "主题（虚构）", "正文v1（虚构）。", para=8)
    o2 = _sec("sec_b_v", "主题（虚构）", "正文v2（虚构）。", para=8)
    with pytest.raises(ContractError, match="sec_b_v"):
        compile_bundle(_inputs([o1, o2]))
    dup = _sec("sec_b_dup", "重复对象（虚构）", "正文（虚构）。", para=8)
    with pytest.raises(ContractError, match="sec_b_dup"):
        compile_bundle(_inputs([dup, dup.model_copy()]))


def test_flow_closure_and_orphan_steps_rejected():
    proc = _proc("proc_b_x", "流程（虚构）", para=40)
    step = _step("st_b_x", "步骤（虚构）", "步骤正文（虚构）。", para=41)
    # 闭包：关系引用不在 scope 的流程对象
    bad_rel = _rel("proc_b_missing", "st_b_x", 1)
    with pytest.raises(ContractError, match="proc_b_missing"):
        compile_bundle(_inputs([proc, step], relations=[bad_rel]))
    # 闭包：步骤版本与 scope 不一致
    bad_ver = _rel("proc_b_x", "st_b_x", 1, step_v=2)
    with pytest.raises(ContractError, match="st_b_x"):
        compile_bundle(_inputs([proc, step], relations=[bad_ver]))
    # 孤儿步骤：无任何流程关系 → 阻断（不静默丢弃、不默认单步成 unit）
    with pytest.raises(ContractError, match="st_b_x"):
        compile_bundle(_inputs([step]))


def test_access_labels_default_deny_and_intersection():
    # 空标签对象：默认拒绝语义下不可发布
    unlabeled = _sec("sec_b_nl", "无标签主题（虚构）", "正文（虚构）。", para=50,
                     labels=())
    with pytest.raises(ContractError, match="sec_b_nl"):
        compile_bundle(_inputs([unlabeled]))
    # 资产标签更严：交集为空 → 阻断
    objs = [_sec("sec_b_acl", "受限图主题（虚构）", "正文（虚构）。", para=51,
                 image_refs=["img_b_r"], labels=("crc",))]
    with pytest.raises(ContractError, match="img_b_r|交集"):
        compile_bundle(_inputs(objs, assets=[_asset("img_b_r", labels=("general",))]))
    # 交集非空：unit 标签 = 成员对象与引用资产的交集
    objs2 = [_sec("sec_b_acl2", "交集主题（虚构）", "正文（虚构）。", para=52,
                  image_refs=["img_b_g"], labels=("general", "crc"))]
    bundle = compile_bundle(_inputs(objs2, assets=[_asset("img_b_g")]))
    assert bundle.units[0].access_labels == ["general"]


def test_input_shapes_rejected():
    with pytest.raises(ContractError):
        compile_bundle(_inputs([]))  # 空 scope
    with pytest.raises(ContractError):
        compile_bundle(_inputs([_sec("sec_b_s", "主题（虚构）", "正文（虚构）。")],
                               actor=""))
    with pytest.raises(ContractError):
        compile_bundle(_inputs([_sec("sec_b_s2", "主题（虚构）", "正文（虚构）。")],
                               source_sha=""))
    objs = [_sec("sec_b_c", "主题（虚构）", "正文（虚构）。", para=60,
                 image_refs=["img_b_c"])]
    # 重复资产 ID
    with pytest.raises(ContractError):
        compile_bundle(_inputs(objs, assets=[_asset("img_b_c"), _asset("img_b_c")]))
    # asset_consistency 指向未登记资产
    with pytest.raises(ContractError, match="img_b_ghost"):
        compile_bundle(_inputs(objs, assets=[_asset("img_b_c")],
                               consistency={"img_b_ghost": ConsistencyStatus.UNCHECKED}))


# ---------------------------------------------------------------------------
# 人工边界修正（unit_overrides）：最小确定性语义
# ---------------------------------------------------------------------------


def test_override_merges_two_sections_into_one_unit():
    objs = [
        _sec("sec_b_m1", "主题甲（虚构）", "甲正文（虚构）。", para=70),
        _sec("sec_b_m2", "主题乙（虚构）", "乙正文（虚构）。", para=71),
    ]
    ov = UnitOverride(override_id="ov_b_1", action="merge",
                      object_ids=["sec_b_m1", "sec_b_m2"],
                      unit_title="合并主题（虚构）")
    bundle = compile_bundle(_inputs(objs, overrides=[ov]))
    assert [u.unit_id for u in bundle.units] == ["unit_ov_b_1"]
    unit = bundle.units[0]
    assert unit.title == "合并主题（虚构）"
    assert "甲正文（虚构）。" in unit.body_text and "乙正文（虚构）。" in unit.body_text


def test_override_validation_errors():
    objs = [_sec("sec_b_o1", "主题（虚构）", "正文（虚构）。", para=80)]
    # 未知对象
    with pytest.raises(ContractError, match="sec_b_missing"):
        compile_bundle(_inputs(objs, overrides=[UnitOverride(
            override_id="ov_x", action="merge", object_ids=["sec_b_o1", "sec_b_missing"])]))
    # regroup 必须给 unit_title
    with pytest.raises(ContractError, match="unit_title"):
        compile_bundle(_inputs(objs, overrides=[UnitOverride(
            override_id="ov_y", action="regroup", object_ids=["sec_b_o1"])]))
    # 同一对象进入两个 override → 冲突
    ov1 = UnitOverride(override_id="ov_1", action="split", object_ids=["sec_b_o1"])
    ov2 = UnitOverride(override_id="ov_2", action="merge", object_ids=["sec_b_o1"])
    with pytest.raises(ContractError, match="多个边界修正|冲突"):
        compile_bundle(_inputs(objs, overrides=[ov1, ov2]))


# ---------------------------------------------------------------------------
# 契约 v2：资产路径相对化、来源 URL 透传、批准证据快照
# ---------------------------------------------------------------------------


def test_absolute_asset_relpath_relativized_to_posix():
    root = DEMO_ASSETS_ROOT
    objs = [_sec("sec_b_abs", "绝对路径主题（虚构）", "正文（虚构）。", para=90,
                 image_refs=["img_b_abs"])]
    a = _asset("img_b_abs", rel_path=root + r"\assets\demo\img_b_abs.png")
    bundle = compile_bundle(_inputs(objs, assets=[a], assets_root=root))
    assert bundle.assets[0].rel_path == "assets/demo/img_b_abs.png"


def test_asset_path_outside_root_rejected():
    root = DEMO_ASSETS_ROOT
    objs = [_sec("sec_b_esc", "越界路径主题（虚构）", "正文（虚构）。", para=91,
                 image_refs=["img_b_esc"])]
    a = _asset("img_b_esc", rel_path="C:\\other-place\\evil.png")
    with pytest.raises(ContractError, match="越界|资产路径"):
        compile_bundle(_inputs(objs, assets=[a], assets_root=root))


def test_source_urls_preserved_not_falsely_rejected():
    # 契约 v2 复核点2：源文正文中的 URL 属原文内容，原样保留
    body = ("演示模板下载页：https://demo.example.invalid/manual"
            "（虚构演示地址，源文原文）")
    bundle = compile_bundle(_inputs(
        [_sec("sec_b_url", "含链接主题（虚构）", body, para=95)]))
    assert "https://demo.example.invalid/manual" in bundle.units[0].body_text


def test_inline_markdown_image_with_url_target_rejected():
    # 正文内联 Markdown 图片目标非占位符 → 契约校验器拒绝（防绕过发布期核验）
    body = "正文带内联图：![x](https://demo.example.invalid/a.png)（虚构）"
    with pytest.raises(ContractError, match="占位"):
        compile_bundle(_inputs(
            [_sec("sec_b_md", "内联图主题（虚构）", body, para=96)]))


def test_approval_evidence_snapshot_carried_and_covering():
    bundle = compile_bundle(_account_inputs())
    covered = {(a.object_id, a.version) for a in bundle.approvals}
    refs = {(r.object_id, r.version)
            for u in bundle.units for r in u.object_refs}
    assert covered == refs  # 覆盖 unit 内全部对象版本
    assert all(a.record_hash.startswith("rec-") and a.decided_by == "rev-b-1"
               and a.decided_at for a in bundle.approvals)


# ---------------------------------------------------------------------------
# 纯函数性质：不改输入、确定性、策略版本
# ---------------------------------------------------------------------------


def test_compile_is_pure_and_deterministic():
    inputs = _account_inputs()
    before = copy.deepcopy(inputs.model_dump(mode="json"))
    b1 = compile_bundle(inputs)
    b2 = compile_bundle(inputs)
    assert inputs.model_dump(mode="json") == before  # 输入未被修改
    assert b1.business_sha256 == b2.business_sha256  # compiled_at 不参与业务哈希
    assert b1.business_sha256 == compute_business_hash(b1.units, b1.assets)
    assert b1.compiler_strategy_version == COMPILER_STRATEGY_VERSION
    assert b1.source_sha256 == "b" * 64
