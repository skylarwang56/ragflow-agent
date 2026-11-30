"""P2 会话 B：图文证据一致性服务测试（唯一写入者：B）。

依据（冻结 p2-contracts-v1 + P2 计划 §5 + 验收清单 §2）：
- Q01/Q02/Q03 三态：冲突可见依据、一致不强行制造冲突、模糊/缺上下文显示不确定；
- Q04：检查失败不是通过（CHECK_FAILED）；
- 处置绑定 basis_hashes，编辑（修订）后失效；
- 机器提示一致 ≠ 人工确认一致；
- 缺失/畸形证据路径默认拒绝（不静默跳过、不冒充通过）。
"""
from __future__ import annotations

import json

import pytest

from brflow.errors import ContractError
from brflow.hashing import canonical_hash
from brflow.knowledge.contracts import (
    ALLOWED_DISPOSITIONS,
    CheckDisposition,
    ConsistencyStatus,
)
from brflow.models.assets import Asset, VisionUnderstanding
from brflow.models.enums import AssetOrigin, FindingKind, FindingSeverity, ObjectType
from brflow.models.hashing import object_content_payload
from brflow.models.objects import ObjectVersion, SourceRef
from brflow.models.review import Finding
from brflow.review.consistency import (
    STATUS_CN,
    JsonFileDispositionStore,
    build_asset_check_evidence,
    build_basis_from_evidence,
    disposition_validity,
    latest_disposition_by_subject,
    record_check_disposition,
)
from tests.unit.delivery_samples import fictional_image_text_trio, fictional_png_bytes

TASK_ID = "task_p2b_demo"


# ---- 样例组装：把 M 的共享图文三态样例转成领域对象 -------------------------


def _trio_domain():
    """冲突/一致/无法确定 三条样例 → (assets, understandings, findings, source_map)。"""
    trio = fictional_image_text_trio()
    assets: list[Asset] = []
    understandings: list[VisionUnderstanding] = []
    findings: list[Finding] = []
    source_map: dict[str, dict] = {}
    for i, item in enumerate(trio):
        aid = item["asset_id"]
        data = fictional_png_bytes(variant=i)
        assets.append(Asset(
            asset_id=aid, kind="image", rel_path=f"assets/{aid}.png",
            sha256=__import__("hashlib").sha256(data).hexdigest(),
            byte_size=len(data), origin=AssetOrigin.SIMULATED,
            access_labels=["demo"]))
        und = VisionUnderstanding(
            und_id=f"und_{aid}", asset_id=aid, task_id=TASK_ID,
            source_locator={"document_id": "doc_p2b_demo",
                            "section_id": f"sec_p2b_{i + 1:02d}"},
            context_ref={"section_id": f"sec_p2b_{i + 1:02d}",
                         "uncertainties": item.get("uncertainties", [])},
            description=item["vision_description"],
            ocr_text=item.get("ocr_text"),
            conflict_detected=item.get("expected_finding") == "ocr_vision_conflict",
            adapter="simulated", adapter_version="p1-sim-1")
        understandings.append(und)
        if item.get("expected_finding") == "ocr_vision_conflict":
            findings.append(Finding(
                finding_id=f"fnd_conflict_{aid}", task_id=TASK_ID,
                kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=aid,
                evidence={"ocr_text": und.ocr_text,
                          "vision_description": und.description,
                          "source_locator": und.source_locator,
                          "context_ref": und.context_ref}))
        if item.get("expected_finding") == "missing_context":
            findings.append(Finding(
                finding_id=f"fnd_ctx_{aid}", task_id=TASK_ID,
                kind=FindingKind.MISSING_CONTEXT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id=aid,
                evidence={"rule": "图片上下文缺失或模型标记不确定，转人工确认",
                          "uncertainties": item.get("uncertainties", [])}))
        source_map[aid] = {
            "excerpt": item["caption_or_body"],
            "document_id": "doc_p2b_demo",
            "section_id": f"sec_p2b_{i + 1:02d}",
        }
    return assets, understandings, findings, source_map


def _one_object(asset_id: str) -> ObjectVersion:
    return ObjectVersion(
        object_id="obj_sec_p2b_01", version=1, otype=ObjectType.SECTION,
        title="（虚构）模板下载说明", body="点击此处进入演示系统的模板下载页。",
        image_refs=[asset_id],
        source_refs=[SourceRef(document_id="doc_p2b_demo",
                               locator={"section_id": "sec_p2b_01"},
                               excerpt_hash="a" * 64)],
        access_labels=["demo"])


# ---- 三态映射与证据绑定 ----------------------------------------------------


def test_conflict_sample_yields_source_conflict_with_visible_evidence():
    assets, unders, findings, source_map = _trio_domain()
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [],
                                         source_map=source_map)
    by_id = {r.asset_id: r for r in records}
    r = by_id["image_conflict_01"]
    assert r.status == ConsistencyStatus.SOURCE_CONFLICT
    assert "模板下载" in r.caption_or_body_excerpt
    assert "用户列表" in (r.ocr_text or "")
    # 证据绑定：资产哈希 + 理解内容哈希 + 来源定位
    asset = next(a for a in assets if a.asset_id == "image_conflict_01")
    assert r.asset_sha256 == asset.sha256
    assert r.vision_content_sha256
    assert r.und_id == "und_image_conflict_01"
    assert r.source_document_id == "doc_p2b_demo"
    assert r.source_section_id == "sec_p2b_01"
    # 简明差异：两侧原文都出现
    assert "模板下载" in r.difference_summary
    assert "用户列表" in r.difference_summary
    assert r.finding_ids == ["fnd_conflict_image_conflict_01"]
    # 模型与提示词如实记录（模拟链路无 prompt 版本 → None，不编造）
    assert r.adapter == "simulated"
    assert r.prompt_version is None
    assert r.model_identifier is None


def test_consistent_sample_is_machine_consistent_not_manual_confirmation():
    assets, unders, findings, source_map = _trio_domain()
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [],
                                         source_map=source_map)
    r = next(r for r in records if r.asset_id == "image_consistent_01")
    assert r.status == ConsistencyStatus.CONFIRMED_CONSISTENT
    assert r.finding_ids == []
    # 机器提示一致必须明确标注非人工确认
    assert "人工" in r.consistency_note
    assert STATUS_CN[ConsistencyStatus.CONFIRMED_CONSISTENT] == "机器提示一致（待人工确认）"


def test_unverifiable_sample_maps_pending_confirm_with_uncertainties():
    assets, unders, findings, source_map = _trio_domain()
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [],
                                         source_map=source_map)
    r = next(r for r in records if r.asset_id == "image_unverifiable_01")
    assert r.status == ConsistencyStatus.PENDING_CONFIRM
    assert "图片模糊" in r.uncertainties
    assert r.ocr_text is None  # 看不清样例不得编造识别文字


def test_empty_observation_is_pending_not_machine_consistent():
    """OBS-B-004：理解记录存在但描述与 OCR 均空（模拟 DOCX 链的真实形态）
    → 不确定（待人工确认）；机器不得在无观察证据时下"一致"结论。
    有观察证据的一致样例不受影响（test_consistent_sample… 为对照）。"""
    assets, unders, findings, source_map = _trio_domain()
    empty = next(u for u in unders
                 if u.asset_id == "image_consistent_01").model_copy(
        update={"description": "", "ocr_text": None})
    unders2 = [empty if u.asset_id == "image_consistent_01" else u
               for u in unders]
    records = build_asset_check_evidence(TASK_ID, unders2, findings, assets,
                                         [], source_map=source_map)
    r = next(r for r in records if r.asset_id == "image_consistent_01")
    assert r.status == ConsistencyStatus.PENDING_CONFIRM
    assert r.status != ConsistencyStatus.CONFIRMED_CONSISTENT


def test_evidence_binds_object_version_and_content_hash():
    assets, unders, findings, source_map = _trio_domain()
    obj = _one_object("image_conflict_01")
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [obj],
                                         source_map=source_map)
    r = next(r for r in records if r.asset_id == "image_conflict_01")
    expected = canonical_hash(object_content_payload(
        obj, {a.asset_id: a.sha256 for a in assets}))
    assert r.object_refs == [{"object_id": "obj_sec_p2b_01", "version": 1,
                              "content_sha256": expected}]


# ---- 失败与缺省路径（默认拒绝，不冒充通过） --------------------------------


def test_missing_asset_record_becomes_check_failed_not_skipped():
    assets, unders, findings, source_map = _trio_domain()
    phantom = VisionUnderstanding(
        und_id="und_phantom", asset_id="ast_missing_01", task_id=TASK_ID,
        context_ref={"section_id": None}, description="（虚构）截图",
        adapter="simulated", adapter_version="p1-sim-1")
    records = build_asset_check_evidence(TASK_ID, [phantom], findings, assets, [],
                                         source_map=source_map)
    r = next(r for r in records if r.asset_id == "ast_missing_01")
    assert r.status == ConsistencyStatus.CHECK_FAILED
    assert "资产" in r.check_error
    assert STATUS_CN[ConsistencyStatus.CHECK_FAILED] == "检查失败"


def test_check_error_marks_check_failed_never_green():
    assets, unders, findings, source_map = _trio_domain()
    records = build_asset_check_evidence(
        TASK_ID, unders, findings, assets, [], source_map=source_map,
        check_errors={"image_consistent_01": "检查模型 404 not_found"})
    r = next(r for r in records if r.asset_id == "image_consistent_01")
    assert r.status == ConsistencyStatus.CHECK_FAILED
    assert "404" in r.check_error


def test_asset_without_understanding_is_unchecked():
    assets, unders, findings, source_map = _trio_domain()
    extra = Asset(asset_id="ast_never_checked", kind="image",
                  rel_path="assets/x.png", sha256="b" * 64, byte_size=10,
                  origin=AssetOrigin.SIMULATED, access_labels=["demo"])
    records = build_asset_check_evidence(TASK_ID, unders, findings,
                                         assets + [extra], [], source_map=source_map)
    r = next(r for r in records if r.asset_id == "ast_never_checked")
    assert r.status == ConsistencyStatus.UNCHECKED
    assert r.check_error is None


def test_conflict_finding_survives_without_understanding_record():
    """仅存量 finding（理解记录缺失/历史任务）也要如实呈现，不静默丢弃。"""
    f = Finding(finding_id="fnd_legacy", task_id=TASK_ID,
                kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id="ast_legacy",
                evidence={"ocr_text": "用户列表", "vision_description": "模板下载页"})
    records = build_asset_check_evidence(TASK_ID, [], [f], [], [])
    r = next(r for r in records if r.asset_id == "ast_legacy")
    assert r.status == ConsistencyStatus.SOURCE_CONFLICT
    assert r.ocr_text == "用户列表"


# ---- 处置：契约校验 + 哈希绑定 + 编辑失效 ----------------------------------


def _conflict_record_with_object():
    assets, unders, findings, source_map = _trio_domain()
    obj = _one_object("image_conflict_01")
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [obj],
                                         source_map=source_map)
    r = next(r for r in records if r.asset_id == "image_conflict_01")
    return assets, unders, findings, obj, r


def test_record_disposition_binds_basis_hashes_and_is_frozen():
    _, _, _, _, r = _conflict_record_with_object()
    basis = build_basis_from_evidence(r)
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="keep_with_note", note="（虚构演示）保留原文与图片并附警示",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis)
    assert isinstance(d, CheckDisposition)
    assert d.status == ConsistencyStatus.SOURCE_CONFLICT
    assert set(d.basis_hashes) == set(basis)
    assert any(k.startswith("object:obj_sec_p2b_01:v1") for k in d.basis_hashes)
    assert any(k.startswith("asset:image_conflict_01") for k in d.basis_hashes)
    assert any(k.startswith("vision:und_image_conflict_01") for k in d.basis_hashes)


def test_check_failed_cannot_keep_with_note():
    d = {"image_conflict_01": "检查模型 500"}
    assets, unders, findings, source_map = _trio_domain()
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [],
                                         source_map=source_map, check_errors=d)
    r = next(r for r in records if r.asset_id == "image_conflict_01")
    with pytest.raises(ContractError):
        record_check_disposition(
            subject_type="asset", subject_id=r.asset_id, status=r.status,
            finding_ids=[], action="keep_with_note", note="试图蒙混",
            decided_by="alice", decided_at="2026-11-02T10:00:00",
            basis=build_basis_from_evidence(r))


def test_machine_consistent_and_unchecked_have_no_disposition_entry():
    _, _, _, _, r = _conflict_record_with_object()
    consistent = r.model_copy(update={"status": ConsistencyStatus.CONFIRMED_CONSISTENT})
    with pytest.raises(ContractError):
        record_check_disposition(
            subject_type="asset", subject_id=consistent.asset_id,
            status=consistent.status, finding_ids=[], action="keep_with_note",
            note="x", decided_by="alice", decided_at="2026-11-02T10:00:00",
            basis=build_basis_from_evidence(consistent))
    unchecked = r.model_copy(update={"status": ConsistencyStatus.UNCHECKED})
    with pytest.raises(ContractError):
        record_check_disposition(
            subject_type="asset", subject_id=unchecked.asset_id,
            status=unchecked.status, finding_ids=[], action="recheck",
            note="x", decided_by="alice", decided_at="2026-11-02T10:00:00",
            basis=build_basis_from_evidence(unchecked))


def test_disposition_invalid_after_object_revision():
    """对象修订产生 v2（哈希变化）→ 旧处置按哈希判定失效，不静默沿用。"""
    assets, unders, findings, obj, r = _conflict_record_with_object()
    basis = build_basis_from_evidence(r)
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="keep_with_note", note="（虚构）保留",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis)
    ok, reason = disposition_validity(d, build_basis_from_evidence(r))
    assert ok and reason is None

    # 修订：v2 正文变化（对象哈希随之变化；资产未动）
    obj_v2 = obj.model_copy(update={"version": 2, "body": "（修订后正文）用户列表页说明。"})
    records2 = build_asset_check_evidence(
        TASK_ID, unders, findings, assets, [obj_v2],
        source_map={"image_conflict_01": {"excerpt": "（修订后）用户列表页说明",
                                          "document_id": "doc_p2b_demo",
                                          "section_id": "sec_p2b_01"}})
    r2 = next(x for x in records2 if x.asset_id == "image_conflict_01")
    ok2, reason2 = disposition_validity(d, build_basis_from_evidence(r2))
    assert not ok2
    assert reason2 and "失效" in reason2  # v1 键已不在当前依据中（缺失或哈希不匹配均算失效）


def test_disposition_validity_default_refuse_on_missing_basis_key():
    _, _, _, _, r = _conflict_record_with_object()
    basis = build_basis_from_evidence(r)
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="pending_manual", note="",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis)
    # 处置声明了当前证据不存在的依据键 → 拒绝（缺键按不匹配处理）
    trimmed = {k: v for k, v in basis.items() if not k.startswith("vision:")}
    ok, reason = disposition_validity(d, trimmed)
    assert not ok and reason


def test_latest_disposition_by_subject_keeps_history_order():
    _, _, _, _, r = _conflict_record_with_object()
    basis = build_basis_from_evidence(r)
    d1 = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="pending_manual", note="先挂起",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis)
    d2 = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="keep_with_note", note="改保留",
        decided_by="alice", decided_at="2026-11-02T11:00:00", basis=basis)
    latest = latest_disposition_by_subject([d1, d2])
    assert latest[("asset", r.asset_id)] is d2


# ---- 处置存储：文件形态、幂等、任务隔离 ------------------------------------


def test_disposition_store_roundtrip_idempotent_and_task_scoped(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    _, _, _, _, r = _conflict_record_with_object()
    basis = build_basis_from_evidence(r)
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="keep_with_note", note="n",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis)
    store.save(TASK_ID, d)
    store.save(TASK_ID, d)  # 同 disposition_id 重复保存（重试）不产生重复行
    assert len(store.list(TASK_ID)) == 1
    store.save("task_other_demo", d)
    assert len(store.list(TASK_ID)) == 1
    assert len(store.list("task_other_demo")) == 1
    assert store.list("task_never_seen") == []
    # 落盘为可读 JSON（可核对、不二进制私有格式）
    raw = json.loads((tmp_path / f"{TASK_ID}.json").read_text(encoding="utf-8"))
    assert raw["dispositions"][0]["disposition_id"] == d.disposition_id


def test_disposition_store_rejects_bad_task_id(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    with pytest.raises(ValueError):
        store.save("../evil", None)


# ---- OBS-B-001 修复证据：依据集合完整性 + 来源上下文绑定 -------------------
# （2026-11-02 监控缺陷：新增引用上下文/摘录或定位变化不使旧处置失效）


def test_disposition_invalid_when_new_object_references_same_asset():
    """同一图片新增引用对象（原对象/图/视觉记录未变）→ 旧处置必须失效。"""
    assets, unders, findings, source_map = _trio_domain()
    obj1 = _one_object("image_conflict_01")
    records = build_asset_check_evidence(TASK_ID, unders, findings, assets, [obj1],
                                         source_map=source_map)
    r1 = next(r for r in records if r.asset_id == "image_conflict_01")
    basis1 = build_basis_from_evidence(r1)
    d = record_check_disposition(
        subject_type="asset", subject_id=r1.asset_id, status=r1.status,
        finding_ids=r1.finding_ids, action="keep_with_note", note="（虚构）保留",
        decided_by="alice", decided_at="2026-11-02T10:00:00", basis=basis1)
    # 新增另一个引用同一图片的对象（上下文变化）
    obj2 = ObjectVersion(
        object_id="obj_sec_p2b_02", version=1, otype=ObjectType.SECTION,
        title="（虚构）另一节的模板说明", body="另一节同样引用该截图（虚构）。",
        image_refs=["image_conflict_01"],
        source_refs=[SourceRef(document_id="doc_p2b_demo",
                               locator={"section_id": "sec_p2b_02"},
                               excerpt_hash="b" * 64)],
        access_labels=["demo"])
    records2 = build_asset_check_evidence(TASK_ID, unders, findings, assets,
                                          [obj1, obj2], source_map=source_map)
    r2 = next(r for r in records2 if r.asset_id == "image_conflict_01")
    ok, reason = disposition_validity(d, build_basis_from_evidence(r2))
    assert not ok
    assert reason and "新增" in reason
    # 原上下文不变时仍有效（对照）
    ok0, _ = disposition_validity(d, basis1)
    assert ok0


def test_disposition_invalid_when_excerpt_or_locator_changes():
    """仅改变来源对照摘录或定位（对象/图/视觉未变）→ 旧处置必须失效。"""
    assets, unders, findings, obj, _ = _conflict_record_with_object()
    records = build_asset_check_evidence(
        TASK_ID, unders, findings, assets, [obj],
        source_map={"image_conflict_01": {"excerpt": "点击此处进入演示系统的模板下载页",
                                          "document_id": "doc_p2b_demo",
                                          "section_id": "sec_p2b_01"}})
    r = next(x for x in records if x.asset_id == "image_conflict_01")
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=r.finding_ids, action="keep_with_note", note="（虚构）保留",
        decided_by="alice", decided_at="2026-11-02T10:00:00",
        basis=build_basis_from_evidence(r))
    ok, _ = disposition_validity(d, build_basis_from_evidence(r))
    assert ok  # 原上下文不变仍有效

    # 仅换摘录文本
    records2 = build_asset_check_evidence(
        TASK_ID, unders, findings, assets, [obj],
        source_map={"image_conflict_01": {"excerpt": "（正文已改写）模板下载入口说明",
                                          "document_id": "doc_p2b_demo",
                                          "section_id": "sec_p2b_01"}})
    r2 = next(x for x in records2 if x.asset_id == "image_conflict_01")
    ok2, reason2 = disposition_validity(d, build_basis_from_evidence(r2))
    assert not ok2 and reason2 and "失效" in reason2

    # 仅换来源定位（section 移动）
    records3 = build_asset_check_evidence(
        TASK_ID, unders, findings, assets, [obj],
        source_map={"image_conflict_01": {"excerpt": "点击此处进入演示系统的模板下载页",
                                          "document_id": "doc_p2b_demo",
                                          "section_id": "sec_moved_99"}})
    r3 = next(x for x in records3 if x.asset_id == "image_conflict_01")
    ok3, reason3 = disposition_validity(d, build_basis_from_evidence(r3))
    assert not ok3 and reason3 and "失效" in reason3


def test_disposition_requires_content_binding_not_context_only():
    """仅存量 finding（无资产/视觉/对象哈希可绑）→ 拒绝处置，不能只凭上下文文本落处置。"""
    f = Finding(finding_id="fnd_legacy2", task_id=TASK_ID,
                kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
                subject_type="asset", subject_id="ast_legacy_only",
                evidence={"ocr_text": "用户列表", "vision_description": "模板下载页"})
    records = build_asset_check_evidence(TASK_ID, [], [f], [], [])
    r = next(r for r in records if r.asset_id == "ast_legacy_only")
    with pytest.raises(ContractError):
        record_check_disposition(
            subject_type="asset", subject_id=r.asset_id, status=r.status,
            finding_ids=r.finding_ids, action="pending_manual", note="",
            decided_by="alice", decided_at="2026-11-02T10:00:00",
            basis=build_basis_from_evidence(r))


# ---- OBS-B-002 修复证据：损坏/缺字段现存文件拒绝，不静默当空历史 -----------


def test_store_rejects_existing_file_without_dispositions_field(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    p = tmp_path / f"{TASK_ID}.json"
    p.write_text("{}", encoding="utf-8")  # 现存文件缺 dispositions 字段
    with pytest.raises(ContractError):
        store.list(TASK_ID)


def test_store_rejects_wrong_type_dispositions(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    p = tmp_path / f"{TASK_ID}.json"
    p.write_text('{"dispositions": "not-a-list"}', encoding="utf-8")
    with pytest.raises(ContractError):
        store.list(TASK_ID)
    p.write_text('[1, 2, 3]', encoding="utf-8")  # 顶层类型错误
    with pytest.raises(ContractError):
        store.list(TASK_ID)


def test_store_save_refuses_and_preserves_original_when_corrupted(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    p = tmp_path / f"{TASK_ID}.json"
    original = '{"dispositions": [{"broken": true}]}'
    p.write_text(original, encoding="utf-8")
    _, _, _, _, r = _conflict_record_with_object()
    d = record_check_disposition(
        subject_type="asset", subject_id=r.asset_id, status=r.status,
        finding_ids=[], action="pending_manual", note="",
        decided_by="alice", decided_at="2026-11-02T10:00:00",
        basis=build_basis_from_evidence(r))
    with pytest.raises(ContractError):
        store.save(TASK_ID, d)  # 读不了就不写（覆盖=丢历史）
    assert p.read_text(encoding="utf-8") == original  # 原文件未变


def test_store_reads_valid_empty_list(tmp_path):
    store = JsonFileDispositionStore(tmp_path)
    p = tmp_path / f"{TASK_ID}.json"
    p.write_text('{"dispositions": []}', encoding="utf-8")
    assert store.list(TASK_ID) == []
