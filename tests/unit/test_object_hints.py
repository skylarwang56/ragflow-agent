"""A 交付：首轮疑点映射 collect_object_hints（TDD 先红后绿）。

覆盖（A.md 交接要求 + frozen-contract.md §1）：
- 首轮信号四码：正文/章节/图像理解/OCR（conflict→ocr_vision_conflict、
  uncertainties→image_context_uncertain、缺章节→missing_context、
  boundary_warnings 与对象级结构 Finding→boundary_uncertain）；
- 证据定位：同图多对象按 context_ref 章节收窄，唯一定位才外显；不能定位 → 内部记录；
- 权限默认拒绝：受限资产/隐藏对象/受限章节警告不外显（不泄漏受限文字）；
- 长文批次恢复：中断→恢复后 hint 与无中断一致（检查点复用，不重复不丢失）；
- 兼容：旧任务/无信号任务 → {}；缺对象版本行/畸形信号 → 跳过不崩溃。

全程 Fake/Scripted 适配器与直构载荷，无网络（conftest 离线守卫）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from brflow.auth.service import load_identities
from brflow.models.assets import Asset, VisionUnderstanding
from brflow.models.documents import ImportedDocument
from brflow.models.enums import (AssetOrigin, FindingKind, FindingResolution,
                                 FindingSeverity, ObjectType, TaskStatus)
from brflow.models.objects import ObjectVersion
from brflow.models.review import Finding
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from brflow.web.object_hints import collect_object_hints
from tests.unit.test_p2_a_chunking import _image, _parsed, _section, _step
from tests.unit.test_p2_m_runner_batch import FakeBatchText, _draft, _own_keys

_ROOT = Path(__file__).resolve().parents[2]
_IDENTITIES = _ROOT / "config" / "identities.example.json"
_CONFLICTS = _ROOT / "examples" / "demo_conflicts" / "parse_result_blinding.json"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'hints.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    registry = load_identities(_IDENTITIES)
    return store, engine, registry


def _aid(ref: str) -> str:
    return "ast_" + "".join(c if c.isalnum() else "_" for c in ref)


def _register_payload(store, payload: dict) -> str:
    """构造载荷直接入库（不落图片字节；资产登记按载荷 images 声明，同内容幂等）。"""
    doc_id = ids.new_doc_id()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename="（虚构）hints_demo.json", format="json",
        parse_payload=payload, payload_sha256=hashlib.sha256(raw).hexdigest(),
        simulated=True, source_label=""))
    for img in payload.get("images", []):
        ref = img.get("asset_ref")
        if not ref or store.get_asset(_aid(ref)) is not None:
            continue
        store.insert_asset(Asset(
            asset_id=_aid(ref), kind="image", rel_path=f"fake/{ref}",
            sha256="0" * 64, byte_size=1, origin=AssetOrigin.SIMULATED,
            access_labels=list(img.get("access_labels", ["general"])),
            source_ref={"demo_ref": ref}))
    return doc_id


def _new_task(store, doc_ids: list[str]) -> str:
    tid = ids.new_task_id()
    store.create_task(BuildTask(task_id=tid, status=TaskStatus.NEW,
                                created_by="alice", document_ids=list(doc_ids)))
    return tid


class ScriptedVision:
    """脚本化视觉 Fake：按 asset_ref 产出理解（uncertainties/conflict/章节可控）。"""

    name, version, simulated = "scripted-vision", "test-1", True

    def __init__(self, by_ref: dict | None = None):
        self._by_ref = dict(by_ref or {})

    def understand(self, asset, context: dict, preset: dict) -> VisionUnderstanding:
        spec = self._by_ref.get(preset.get("asset_ref"), {})
        return VisionUnderstanding(
            und_id=ids.new_und_id(), asset_id=asset.asset_id,
            task_id=context.get("task_id", ""),
            source_locator=preset.get("source_locator", {}),
            context_ref={"section_id": spec.get("section_id", preset.get("section_id")),
                         "document_id": context.get("document_id"),
                         "asset_ref": preset.get("asset_ref"),
                         "uncertainties": list(spec.get("uncertainties", []))},
            description=spec.get("description", "（虚构）图片理解描述"),
            ocr_text=spec.get("ocr_text"),
            conflict_detected=bool(spec.get("conflict", False)),
            adapter=self.name, adapter_version=self.version)


def _step_titled(no, sid, heading_path, para_idx, lines, *, title, image_refs=(), labels=None):
    """显式标题的步骤对象（title 不取首行，便于测试按标题定位对象）。"""
    st = _step(no, sid, heading_path, para_idx, lines, image_refs=image_refs)
    st["title"] = title
    if labels is not None:
        st["access_labels"] = list(labels)
    return st


def _objects_by_title(store, task_id: str) -> dict[str, str]:
    """title → object_id（当前 scope 版本）。"""
    scope = store.get_task(task_id).scope.get("object_versions") or {}
    out = {}
    for oid, ver in scope.items():
        obj = store.get_object(oid, ver)
        if obj is not None:
            out[obj.title] = oid
    return out


def _object_with_image(store, task_id: str, asset_id: str) -> str:
    """唯一直接引用 asset_id 的 scope 对象（测试夹具前提：唯一）。"""
    scope = store.get_task(task_id).scope.get("object_versions") or {}
    hits = [oid for oid, ver in scope.items()
            if asset_id in (store.get_object(oid, ver).image_refs or [])]
    assert len(hits) == 1, f"夹具前提：{asset_id} 应恰被一个对象引用，实际 {hits}"
    return hits[0]


# ---------------------------------------------------------------------------
# 1) 首轮：冲突 + 缺上下文（真实 demo_conflicts 夹具，模拟链路）
# ---------------------------------------------------------------------------

def test_first_round_conflict_and_missing_context(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _register_payload(store, json.loads(_CONFLICTS.read_text(encoding="utf-8")))
    tid = _new_task(store, [doc_id])
    run_task(store, engine, tid, alice)

    hints = collect_object_hints(store, tid, alice)

    # 冲突图：S7 引用 btn_add_subject → ocr_vision_conflict（含 asset_id、v1）
    s7 = _object_with_image(store, tid, _aid("btn_add_subject.svg"))
    (hint,) = hints[s7]
    assert hint == {"code": "ocr_vision_conflict", "message": hint["message"],
                    "asset_id": _aid("btn_add_subject.svg"), "source_version": 1}
    assert "冲突" in hint["message"]
    # 缺上下文图：S8 引用 unknown_context（payload section_id=None）→ missing_context
    s8 = _object_with_image(store, tid, _aid("unknown_context.svg"))
    (hint8,) = hints[s8]
    assert hint8["code"] == "missing_context" and "asset_id" in hint8
    # 无信号对象不出现；纯映射（两次调用结果一致）
    assert set(hints) == {s7, s8}
    assert collect_object_hints(store, tid, alice) == hints


# ---------------------------------------------------------------------------
# 2) 图像理解 uncertainties → image_context_uncertain
# ---------------------------------------------------------------------------

def test_uncertainty_hint_binds_to_referencing_object(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    payload = _parsed([
        _section(1, ["第1章（虚构）"], ["（虚构）章节正文。"]),
        _step_titled(1, "sec_001", ["第1章（虚构）"], 1, ["步骤一（虚构）。"],
                     title="（虚构）S1", image_refs=("u1.svg",)),
    ], images=[_image("u1.svg", "sec_001", 1, ["第1章（虚构）"])])
    doc_id = _register_payload(store, payload)
    tid = _new_task(store, [doc_id])
    vision = ScriptedVision({"u1.svg": {"uncertainties": ["（虚构）图注与正文描述不一致"]}})
    run_task(store, engine, tid, alice, adapters={"vision": vision})

    s1 = _object_with_image(store, tid, _aid("u1.svg"))
    hints = collect_object_hints(store, tid, alice)
    assert list(hints) == [s1]
    (hint,) = hints[s1]
    assert hint["code"] == "image_context_uncertain"
    assert "（虚构）图注与正文描述不一致" in hint["message"]
    assert hint["asset_id"] == _aid("u1.svg")
    assert hint["source_version"] == 1


# ---------------------------------------------------------------------------
# 3) 同图不同上下文：证据能定位才外显
# ---------------------------------------------------------------------------

def _two_steps_share_image_payload():
    return _parsed([
        _section(1, ["第1章（虚构）"], ["（虚构）章节一正文。"]),
        _step_titled(1, "sec_001", ["第1章（虚构）"], 1, ["步骤一（虚构）。"],
                     title="（虚构）S1", image_refs=("shared.svg",)),
        _section(2, ["第2章（虚构）"], ["（虚构）章节二正文。"]),
        _step_titled(2, "sec_002", ["第2章（虚构）"], 2, ["步骤二（虚构）。"],
                     title="（虚构）S2", image_refs=("shared.svg",)),
    ], images=[_image("shared.svg", "sec_001", 1, ["第1章（虚构）"])])


def test_same_image_two_contexts_section_evidence_locates(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _register_payload(store, _two_steps_share_image_payload())
    tid = _new_task(store, [doc_id])
    run_task(store, engine, tid, alice, adapters={"vision": ScriptedVision(
        {"shared.svg": {"uncertainties": ["（虚构）不确定描述"]}})})

    by_title = _objects_by_title(store, tid)
    hints = collect_object_hints(store, tid, alice)
    # 理解记录章节 = sec_001（载荷图片所在章节）→ 只落在 S1，不串到 S2
    assert list(hints) == [by_title["（虚构）S1"]]
    assert hints[by_title["（虚构）S1"]][0]["code"] == "image_context_uncertain"


def test_same_image_two_contexts_unresolvable_stays_internal(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _register_payload(store, _two_steps_share_image_payload())
    tid = _new_task(store, [doc_id])
    vision = ScriptedVision({"shared.svg": {"section_id": None,
                                            "uncertainties": ["（虚构）不确定"]}})
    run_task(store, engine, tid, alice, adapters={"vision": vision})

    # 两个对象都引用该图且证据无章节 → 不能唯一定位 → 一律不外显
    assert collect_object_hints(store, tid, alice) == {}


# ---------------------------------------------------------------------------
# 4) boundary_warnings：段落定位 → 章节级回退；受限章节保守丢弃
# ---------------------------------------------------------------------------

def _warnings_payload():
    payload = _parsed([
        _step_titled(1, "sec_001", ["第1章（虚构）"], 11, ["步骤一（虚构）。"], title="（虚构）S1"),
        {**_step_titled(2, "sec_002", ["第2章（虚构）"], 5, ["（虚构）流程总述。"],
                        title="（虚构）C1"),
         "otype": "process", "key": "C1",
         "relations": [{"step_key": "S2", "position": 1, "conditions": {}},
                       {"step_key": "S3", "position": 2, "conditions": {}}]},
        _step_titled(2, "sec_002", ["第2章（虚构）"], 12, ["步骤二（虚构）。"], title="（虚构）S2"),
        _step_titled(3, "sec_002", ["第2章（虚构）"], 13, ["步骤三（虚构）。"], title="（虚构）S3"),
        _step_titled(5, "sec_003", ["第3章（虚构）"], 21, ["受控步骤（虚构）。"],
                     title="（虚构）S5", labels=["blinded_sim"]),
        _step_titled(7, "sec_003", ["第3章（虚构）"], 22, ["普通步骤（虚构）。"], title="（虚构）S7"),
    ])
    payload["boundary_warnings"] = [
        {"section_id": "sec_001", "step_key": "S1", "paragraph_index": 11,
         "heading_path": ["第1章（虚构）"], "title": "（虚构）S1",
         "rule": "possible_unstyled_theme",
         "message": "（虚构）编号层级不深于所属章节，疑似独立主题被并入",
         "needs_manual_split": True},
        {"section_id": "sec_002", "step_key": "S9", "paragraph_index": 999,
         "heading_path": ["第2章（虚构）"], "title": "（虚构）S9",
         "rule": "numbering_mismatch",
         "message": "（虚构）编号前缀与所属章节不一致，疑似其他主题内容并入",
         "needs_manual_split": True},
        {"section_id": "sec_003", "step_key": "S5", "paragraph_index": 21,
         "heading_path": ["第3章（虚构）"], "title": "（虚构）S5",
         "rule": "possible_unstyled_theme",
         "message": "（虚构）受控章节边界警告（含受限步骤标题）",
         "needs_manual_split": True},
    ]
    return payload


def test_boundary_warning_binds_paragraph_then_section_level(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _register_payload(store, _warnings_payload())
    tid = _new_task(store, [doc_id])
    run_task(store, engine, tid, alice)

    by_title = _objects_by_title(store, tid)
    hints = collect_object_hints(store, tid, alice)
    # w1：paragraph_index 恰命中 S1 → 绑 S1（消息保留警告原文）
    (h1,) = hints[by_title["（虚构）S1"]]
    assert h1 == {"code": "boundary_uncertain", "source_version": 1,
                  "message": h1["message"]}
    assert "疑似独立主题" in h1["message"]
    # w2：段落无命中 → 章节级对象优先（C1 流程对象）
    (h2,) = hints[by_title["（虚构）C1"]]
    assert h2["code"] == "boundary_uncertain" and "疑似其他主题" in h2["message"]
    # 无警告对象不出现
    assert by_title["（虚构）S2"] not in hints


def test_boundary_warning_restricted_section_hidden_from_partial_actor(env):
    store, engine, registry = env
    alice, carol = registry.actor("alice"), registry.actor("carol")
    doc_id = _register_payload(store, _warnings_payload())
    tid = _new_task(store, [doc_id])
    run_task(store, engine, tid, alice)
    by_title = _objects_by_title(store, tid)

    # alice（含 blinded_sim）：sec_003 警告外显并按段落绑定 S5
    alice_hints = collect_object_hints(store, tid, alice)
    (h5,) = alice_hints[by_title["（虚构）S5"]]
    assert "受控章节边界警告" in h5["message"] and h5["code"] == "boundary_uncertain"

    # carol（仅 general）：sec_003 存在不可见对象 → 该警告整体保守丢弃（不泄漏标题文字），
    # 但全一般章节的警告（w1→S1）照常外显——是选择性丢弃而非整体关闭
    carol_hints = collect_object_hints(store, tid, carol)
    assert by_title["（虚构）S5"] not in carol_hints
    assert all("受控章节" not in h["message"]
               for hs in carol_hints.values() for h in hs)
    assert "疑似独立主题" in carol_hints[by_title["（虚构）S1"]][0]["message"]


# ---------------------------------------------------------------------------
# 5) Finding 通道：回退、去重、对象级结构异常、已决议跳过、draft 配对不外显
# ---------------------------------------------------------------------------

def _insert_step_object(store, object_id: str, *, image_refs=(), labels=("general",),
                        task_id: str):
    store.insert_object(ObjectVersion(
        object_id=object_id, version=1, otype=ObjectType.STEP,
        title=f"（虚构）{object_id}", body="（虚构）正文。",
        image_refs=list(image_refs), applicability={},
        source_refs=[], access_labels=list(labels),
        created_in_task=task_id), content_hash="0" * 64)


def _craft_task(store, task_id: str, object_versions: dict) -> None:
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.PENDING_REVIEW,
                                created_by="alice", document_ids=[],
                                scope={"object_versions": dict(object_versions),
                                       "relations": {}}))


def _finding(task_id, kind, subject_type, subject_id, *, version=None,
             resolution=FindingResolution.OPEN, evidence=None, labels=None):
    return Finding(finding_id=ids.new_finding_id(), task_id=task_id, kind=kind,
                   severity=FindingSeverity.BLOCKING, subject_type=subject_type,
                   subject_id=subject_id, subject_version=version,
                   subject_labels=labels, evidence=evidence or {},
                   resolution=resolution)


def test_finding_channels_fallback_dedup_and_object_binding(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    store.insert_asset(Asset(asset_id="ast_fb", kind="image", rel_path="fake/fb",
                             sha256="0" * 64, byte_size=1, origin=AssetOrigin.SIMULATED,
                             access_labels=["general"], source_ref={}))
    _craft_task(store, "task_fb", {"obj_a": 1, "obj_b": 1})
    _insert_step_object(store, "obj_a", image_refs=["ast_fb"], task_id="task_fb")
    _insert_step_object(store, "obj_b", task_id="task_fb")

    # 回退：同资产 conflict finding（无理解行）→ obj_a 出 hint
    store.insert_finding(_finding("task_fb", FindingKind.OCR_VISION_CONFLICT, "asset", "ast_fb",
                                  evidence={"vision_description": "（虚构）回退描述"}))
    hints = collect_object_hints(store, "task_fb", alice)
    assert [h["code"] for h in hints["obj_a"]] == ["ocr_vision_conflict"]
    assert "（虚构）回退描述" in hints["obj_a"][0]["message"]

    # 去重：补理解行后，同资产 finding 不再重复出 hint（理解通道唯一）
    store.insert_understanding(VisionUnderstanding(
        und_id=ids.new_und_id(), asset_id="ast_fb", task_id="task_fb",
        context_ref={"section_id": None, "document_id": None, "uncertainties": ["（虚构）不确定"]},
        description="（虚构）理解描述", ocr_text=None, conflict_detected=False,
        adapter="fake", adapter_version="0"))
    hints = collect_object_hints(store, "task_fb", alice)
    assert [h["code"] for h in hints["obj_a"]] == ["image_context_uncertain"]
    assert len(hints["obj_a"]) == 1

    # 对象级结构 finding → boundary_uncertain（source_version=subject_version）
    store.insert_finding(_finding("task_fb", FindingKind.MISSING_STEP, "object", "obj_b",
                                  version=1, evidence={"code": "missing_step", "flow_key": "f1"}))
    hints = collect_object_hints(store, "task_fb", alice)
    assert hints["obj_b"] == [{"code": "boundary_uncertain", "source_version": 1,
                               "message": hints["obj_b"][0]["message"]}]
    before = len(hints["obj_b"])
    # 已决议 finding 不再外显
    store.insert_finding(_finding("task_fb", FindingKind.MISSING_STEP, "object", "obj_b",
                                  version=1, resolution=FindingResolution.RESOLVED_BY_REVISION,
                                  evidence={"code": "missing_step"}))
    assert len(collect_object_hints(store, "task_fb", alice)["obj_b"]) == before
    # draft 配对（duplicate/version_conflict）缺可靠对象关联 → 不外显
    store.insert_finding(_finding("task_fb", FindingKind.DUPLICATE_CANDIDATE, "draft",
                                  "draft[0]~draft[1]", labels=[["general"], ["general"]],
                                  evidence={}))
    store.insert_finding(_finding("task_fb", FindingKind.VERSION_CONFLICT, "draft",
                                  "draft[0]~draft[1]", labels=[["general"], ["general"]],
                                  evidence={}))
    hints = collect_object_hints(store, "task_fb", alice)
    assert {h["code"] for h in hints["obj_a"]} == {"image_context_uncertain"}
    assert {h["code"] for h in hints["obj_b"]} == {"boundary_uncertain"}


# ---------------------------------------------------------------------------
# 6) 权限默认拒绝与畸形容忍
# ---------------------------------------------------------------------------

def test_restricted_evidence_default_deny(env):
    store, engine, registry = env
    alice, carol = registry.actor("alice"), registry.actor("carol")
    store.insert_asset(Asset(asset_id="ast_sec", kind="image", rel_path="fake/sec",
                             sha256="0" * 64, byte_size=1, origin=AssetOrigin.SIMULATED,
                             access_labels=["blinded_sim"], source_ref={}))
    _craft_task(store, "task_sec", {"obj_pub": 1})
    _insert_step_object(store, "obj_pub", image_refs=["ast_sec"], task_id="task_sec")
    store.insert_understanding(VisionUnderstanding(
        und_id=ids.new_und_id(), asset_id="ast_sec", task_id="task_sec",
        context_ref={"section_id": None, "uncertainties": ["（受限）不确定说明"]},
        description="（受限）描述", ocr_text=None, conflict_detected=False,
        adapter="fake", adapter_version="0"))

    # alice 可见受限资产 → hint 正常；carol 不可见 → 不泄漏（无任何 hint）
    assert collect_object_hints(store, "task_sec", alice)["obj_pub"][0]["asset_id"] == "ast_sec"
    assert collect_object_hints(store, "task_sec", carol) == {}

    # 对象级 finding 绑定可见对象：对 carol 仍外显（对象可见、证据无受限文字）
    store.insert_finding(_finding("task_sec", FindingKind.MISSING_STEP, "object", "obj_pub",
                                  version=1, evidence={"code": "missing_step"}))
    assert [h["code"] for h in collect_object_hints(store, "task_sec", carol)["obj_pub"]] \
        == ["boundary_uncertain"]
    assert {h["code"] for h in collect_object_hints(store, "task_sec", alice)["obj_pub"]} \
        == {"image_context_uncertain", "boundary_uncertain"}

    # 其他任务的理解/发现不串任务（task 域隔离）；未知资产在库层即被 FK 拒绝，
    # 读取侧仍保留防御（不崩溃）
    store.insert_understanding(VisionUnderstanding(
        und_id=ids.new_und_id(), asset_id="ast_sec", task_id="task_other",
        context_ref={"uncertainties": ["（虚构）其他任务理解"]}, description="x",
        adapter="fake", adapter_version="0"))
    assert {h["code"] for h in collect_object_hints(store, "task_sec", alice)["obj_pub"]} \
        == {"image_context_uncertain", "boundary_uncertain"}

    # 缺任务 / 无 actor → 默认拒绝
    assert collect_object_hints(store, "task_absent", alice) == {}
    assert collect_object_hints(store, "task_sec", None) == {}


def test_hidden_object_receives_no_hints(env):
    store, engine, registry = env
    alice, carol = registry.actor("alice"), registry.actor("carol")
    _craft_task(store, "task_hidden", {"obj_blind": 1})
    _insert_step_object(store, "obj_blind", labels=["blinded_sim"], task_id="task_hidden")
    store.insert_finding(_finding("task_hidden", FindingKind.MISSING_STEP, "object", "obj_blind",
                                  version=1, evidence={"code": "missing_step"}))
    assert collect_object_hints(store, "task_hidden", alice)["obj_blind"]
    assert collect_object_hints(store, "task_hidden", carol) == {}


# ---------------------------------------------------------------------------
# 7) 长文批次：中断恢复后 hint 与无中断一致（检查点复用，不重复不丢失）
# ---------------------------------------------------------------------------

def _big_payload_with_image():
    sec1 = _section(1, ["第1章（虚构）"], ["（虚构演示）流程总述正文。" * 80,
                                          "（虚构演示）步骤一正文。" * 80])
    s1 = _step(1, "sec_001", ["第1章（虚构）"], 5,
               ["（虚构演示）步骤一详情。" * 80], image_refs=("big.svg",))
    sec2 = _section(2, ["第2章（虚构）"], ["（虚构演示）步骤二正文。" * 80])
    s2 = _step(2, "sec_002", ["第2章（虚构）"], 15, ["（虚构演示）步骤二详情。" * 80])
    return _parsed([sec1, s1, sec2, s2],
                   images=[_image("big.svg", "sec_001", 5, ["第1章（虚构）"])])


def _batch_script(image_refs=True):
    def script(batch_id, content):
        keys = _own_keys(content)
        out = [_draft(k, f"（虚构）{k} 整理正文。", source_keys=[k]) for k in keys]
        if image_refs and out:
            out[0]["image_refs"] = [i["asset_ref"] for i in content.get("images", [])]
        return out
    return script


def test_longtext_batch_recovery_hints_stable(env, settings):
    store, engine, registry = env
    alice = registry.actor("alice")
    settings.qwen_max_input_chars = 5000   # 硬上限（<载荷估算 → 批次路径；>单批装配）
    settings.longtext_target_chars = 1500  # 批目标 → 拆多批，单批装配仍 < 硬上限

    def script_crash(batch_id, content):
        if batch_id.endswith("0002"):
            raise RuntimeError("（虚构）批次模型调用超时")
        return _batch_script()(batch_id, content)

    # 基线：无中断
    doc_id = _register_payload(store, _big_payload_with_image())
    tid_ok = _new_task(store, [doc_id])
    run_task(store, engine, tid_ok, alice,
             adapters={"text": FakeBatchText(_batch_script()),
                       "vision": ScriptedVision({"big.svg": {"uncertainties": ["（虚构）长文图不确定"]}})})
    hints_ok = collect_object_hints(store, tid_ok, alice)

    # 恢复：批2崩溃 → failed → 换好脚本续跑（vision 检查点复用，不再调模型）
    doc_id2 = _register_payload(store, _big_payload_with_image())
    tid_r = _new_task(store, [doc_id2])
    with pytest.raises(Exception, match="超时"):
        run_task(store, engine, tid_r, alice,
                 adapters={"text": FakeBatchText(script_crash),
                           "vision": ScriptedVision({"big.svg": {"uncertainties": ["（虚构）长文图不确定"]}})})
    assert store.get_task(tid_r).status == TaskStatus.FAILED
    run_task(store, engine, tid_r, alice,
             adapters={"text": FakeBatchText(_batch_script()),
                       "vision": ScriptedVision()})

    def normalize(hints, tid):
        """对象 ID 随机 → 按对象标题归一比较 (code, message, asset_id, source_version)。"""
        title_of = {oid: store.get_object(oid, 1).title
                    for oid in (store.get_task(tid).scope.get("object_versions") or {})}
        out: dict[str, list] = {}
        for oid, hs in hints.items():
            out.setdefault(title_of.get(oid, oid), []).extend(
                (h["code"], h["message"], h.get("asset_id"), h.get("source_version"))
                for h in hs)
        return {k: sorted(v) for k, v in out.items()}

    hints_r = collect_object_hints(store, tid_r, alice)
    # 恢复后疑点存在且恰一次（不因恢复重复）
    img_hints = [h for hs in hints_r.values() for h in hs
                 if h.get("asset_id") == _aid("big.svg")]
    assert len(img_hints) == 1 and img_hints[0]["code"] == "image_context_uncertain"
    # 与无中断基线一致（按标题归一；对象 ID 随机）
    assert normalize(hints_r, tid_r) == normalize(hints_ok, tid_ok)


# ---------------------------------------------------------------------------
# 8) 兼容：旧任务/无信号 → {}；scope 引用缺失版本行 → 跳过
# ---------------------------------------------------------------------------

def test_legacy_and_empty_signals_compat(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _register_payload(store, json.loads(
        (_ROOT / "examples" / "demo" / "parse_result_manual.json").read_text(encoding="utf-8")))
    tid = _new_task(store, [doc_id])
    run_task(store, engine, tid, alice)
    # 干净演示载荷：无冲突/不确定/缺上下文/边界警告 → 无 hint
    assert collect_object_hints(store, tid, alice) == {}

    # scope 引用不存在的对象行 → 跳过不崩溃
    _craft_task(store, "task_broken", {"obj_ghost": 7})
    assert collect_object_hints(store, "task_broken", alice) == {}
