"""M runner 批次化接线测试（OBS-A-010 / M.md §13.4；TDD 先红后绿）。

覆盖（分段集成工作单四.3）：
- 路径判定：适配器具备 ``batch_draft_objects`` 且单次整理预估输入超过
  ``settings.qwen_max_input_chars`` → 批次路径；SimulatedText（无该方法）
  或阈值未超 → P1 单文档路径原样保留；
- 批次执行经真实 executor（清单/逐批检查点/恢复），聚合经真实 aggregate；
- OBS-A-010 三元组：草稿最终对象标识 = (doc_id, batch_id, 局部 key)，
  跨批同名 key 为不同对象；流程关系同批优先命中，跨批唯一命中重指向；
- 聚合异常 → Finding 映射（missing_step→MISSING_STEP；duplicate_key/
  duplicate_overlap→DUPLICATE_CANDIDATE(INFO)；其余→BATCH_ANOMALY(BLOCKING)）；
- 批次失败 → 任务 failed；恢复跳过已完成批次（零重复模型调用）；
- AdapterCall 逐批落库（usage/attempts/prompt_version/input_fingerprint 来自
  持久化清单条目）；
- OBS-M-006：聚合异常 Finding 主体可解析（对象/来源层）→ 可见性 → 合法人工
  消解 → 批准闸门；无匹配标签操作者默认拒绝；
- OBS-M-007：模型身份按真实适配器接口（``model`` 属性）取得；
- OBS-M-008：截断子批/子批恢复/清单重建的调用指纹绑定**当前**清单条目；
- OBS-M-009：旧 P1 文档级完成标记优先于批次路径判定（恢复零重复调用）。

全程虚构数据 + Fake 适配器，无真实网络；真实 Qwen 批次链路由 A 的
MockTransport 测试覆盖（test_p2_a_chain.py、test_p2_m_runner_qwen_model.py）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from brflow.auth.service import can_see, load_identities
from brflow.errors import PermissionDeniedError, StateTransitionError
from brflow.models.actor import ActorContext
from brflow.models.enums import (FindingKind, FindingResolution, FindingSeverity,
                                 Role, TaskStatus)
from brflow.models.review import Finding
from brflow.models.tasks import BuildTask
from brflow.review.findings_acl import ensure_participants_visible, participant_labels
from brflow.review.service import approve as approve_object
from brflow.review.service import resolve as resolve_finding
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from tests.unit.test_delivery_a_parser import build_delivery_a_manual

_IDENTITIES = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"


class FakeBatchText:
    """批次整理 Fake：按 batch_id 脚本化产出；usage/prompt_version 如实入账。"""

    name = "fake-batch-text"
    version = "test-1"
    simulated = True
    model_identifier = "fake-batch-model"
    batch_prompt_version = "p2-prompt-v1"

    def __init__(self, script):
        self._script = script          # (batch_id, content) -> drafts（可抛异常）
        self.calls: list[str] = []

    def batch_draft_objects(self, content, understandings):
        batch_id = content["batch"]["batch_id"]
        self.calls.append(batch_id)
        return self._script(batch_id, content)

    def call_metadata(self):
        return {"prompt_version": self.batch_prompt_version,
                "usage": {"model": self.model_identifier,
                          "prompt_tokens": 11, "completion_tokens": 7},
                "attempts": 1}

    def draft_objects(self, parsed, understandings):  # pragma: no cover - 防回退哨兵
        raise AssertionError("批次路径不得回退 P1 单文档 draft_objects")


def _draft(key, body, otype="step", *, relations=None, with_key=True,
           source_keys=None, image_refs=None, labels=("general",)):
    d = {"otype": otype, "title": f"（虚构）{key}", "body": body,
         "image_refs": list(image_refs or []),
         "access_labels": list(labels),
         "applicability": {}, "relations": list(relations or [])}
    if with_key:
        d["key"] = key
    if source_keys is not None:
        d["source_keys"] = source_keys
    return d


def _own_keys(content):
    return [e["key"] for e in content["source_evidence"]]


def _big_parsed():
    from tests.unit.test_p2_a_chunking import _parsed, _section
    sec1 = _section(1, ["第1章"], ["（虚构演示）流程总述正文。" * 40,
                                  "（虚构演示）步骤一正文。" * 40])
    sec2 = _section(2, ["第2章"], ["（虚构演示）步骤二正文。" * 40])
    return _parsed([sec1, sec2])


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'runner_batch.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    registry = load_identities(_IDENTITIES)
    return store, engine, registry


def _register_task(env, settings, tmp_path, name):
    store, engine, registry = env
    docx_path = build_delivery_a_manual(tmp_path / name / f"{name}.docx")
    doc_id = register_document(store, settings, docx_path, fictional=True)
    task_id = f"task_runner_batch_{name}"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    return store, engine, task_id, doc_id


def test_multi_batch_creates_distinct_objects_for_same_local_key(env, settings,
                                                                 tmp_path):
    """多批 happy path：跨批同名 key → 两个对象（A-010 三元组）；流程关系同批
    优先命中；AdapterCall 逐批落库（usage/prompt_version/清单哈希）。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "multi")
    settings.qwen_max_input_chars = 5000  # 硬上限（<估算 6626+视觉 → 批次路径）
    settings.longtext_target_chars = 2500  # 批目标 < 硬上限：为装配开销（上下文/视觉）留余量

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id.endswith("0001"):
            return [
                _draft("f1", "流程总述（虚构）。", otype="process",
                       relations=[{"step_key": "s1", "position": 1,
                                   "conditions": {"note": "（虚构）演示条件"}}],
                       source_keys=keys),
                _draft("s1", "步骤一（虚构，批1）。", source_keys=keys)]
        if batch_id.endswith("0002"):
            return [_draft("s1", "步骤一同名键（虚构，批2，不同对象）。",
                           source_keys=keys)]
        return [_draft("s3", "步骤三（虚构，批3）。", source_keys=keys)]

    fake = FakeBatchText(script)
    bob = load_identities(_IDENTITIES).actor("bob")
    task = run_task(store, engine, task_id, bob, adapters={"text": fake})
    assert task.status == TaskStatus.PENDING_REVIEW

    results = store.get_task(task_id).stage_results
    manifest = results[f"text:{doc_id}:batches"]
    batch_ids = [b["batch_id"] for b in manifest["batches"]]
    assert len(batch_ids) >= 2, "夹具前提：必须分出多批"
    assert all(results[f"text:{doc_id}:batch:{bid}"]["status"] == "done"
               for bid in batch_ids)
    agg = results[f"text:{doc_id}:batch:aggregate"]
    assert agg["drafts"], "聚合接受的草稿必须进入检查点"

    # A-010：跨批同名局部 key → 两个不同对象（不同 obj_id、不同正文）
    scope = store.get_task(task_id).scope["object_versions"]
    objects = [store.get_object(oid, ver) for oid, ver in scope.items()]
    s1 = [o for o in objects if o.title == "（虚构）s1"]
    assert len(s1) == 2, f"跨批同名 key 必须是两个对象：{[o.title for o in objects]}"
    assert len({o.object_id for o in s1}) == 2
    assert {o.body for o in s1} == {"步骤一（虚构，批1）。",
                                    "步骤一同名键（虚构，批2，不同对象）。"}

    # 流程关系：f1 的 step 引用命中同批（批1）的 s1 对象，不越权接入批2 同名对象
    f1 = next(o for o in objects if o.title == "（虚构）f1")
    rels = store.get_flow_relations(f1.object_id, 1)
    assert len(rels) == 1 and rels[0].position == 1
    step_obj = store.get_object(rels[0].step_object_id, rels[0].step_version)
    assert step_obj.body == "步骤一（虚构，批1）。", \
        "流程关系必须同批优先命中（A-010 三元组重指向）"

    # AdapterCall：逐批一条，绑定清单条目哈希与版本
    calls = store.list_adapter_calls(task_id)
    text_calls = [c for c in calls if c.stage == "text"
                  and c.adapter == "fake-batch-text"]
    assert len(text_calls) == len(batch_ids)
    by_key = {c.checkpoint_item_key: c for c in text_calls}
    for bid in batch_ids:
        c = by_key[f"text:{doc_id}:batch:{bid}"]
        assert c.model_identifier == "fake-batch-model"
        assert c.prompt_version == "p2-prompt-v1"
        assert c.usage.get("prompt_tokens") == 11
        entry = next(b for b in manifest["batches"] if b["batch_id"] == bid)
        assert c.input_fingerprint == entry["input_sha256"]


def test_batch_failure_fails_task_and_resume_skips_done_batches(env, settings,
                                                                tmp_path):
    """批2 崩溃 → 任务 failed（已完成批检查点保留）；恢复跳过批1，零重复调用。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "crash")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def bad_script(batch_id, content):
        if batch_id.endswith("0002"):
            raise RuntimeError("（虚构）批次模型调用超时")
        return [_draft("s_ok", "（虚构）已完成批草稿。", source_keys=_own_keys(content))]

    bob = load_identities(_IDENTITIES).actor("bob")
    with pytest.raises(StateTransitionError, match="超时") as excinfo:
        run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(bad_script)})
    assert "batch_0002" in str(excinfo.value), "报错必须指名失败批次"
    assert store.get_task(task_id).status == TaskStatus.FAILED
    first_results = store.get_task(task_id).stage_results
    done_first = [b["batch_id"] for b in first_results[f"text:{doc_id}:batches"]["batches"]
                  if first_results.get(f"text:{doc_id}:batch:{b['batch_id']}", {})
                  .get("status") == "done"]
    assert done_first, "崩溃前完成批必须已持久化"

    resumed_calls: list[str] = []

    def resume_script(batch_id, content):
        resumed_calls.append(batch_id)
        assert not batch_id.endswith("0001"), "已完成批不得重复调用模型"
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）恢复批草稿。",
                       source_keys=_own_keys(content))]

    task = run_task(store, engine, task_id, bob,
                    adapters={"text": FakeBatchText(resume_script)})
    assert task.status == TaskStatus.PENDING_REVIEW
    assert "batch_0001" not in resumed_calls, "恢复必须跳过已完成批次"


def test_aggregate_anomalies_map_to_findings(env, settings, tmp_path):
    """聚合异常 → Finding：missing_step→MISSING_STEP；同批重复 key→
    DUPLICATE_CANDIDATE(INFO)；缺 key 草稿→BATCH_ANOMALY(BLOCKING)。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "anomaly")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id.endswith("0001"):
            return [
                _draft("f1", "流程（虚构）。", otype="process",
                       relations=[{"step_key": "ghost_step", "position": 1}],
                       source_keys=keys),
                _draft("dup", "重复键一（虚构）。", source_keys=keys),
                _draft("dup", "重复键二（虚构）。", source_keys=keys),
                _draft(None, "缺键草稿（虚构）。", with_key=False,
                       source_keys=keys)]
        return [_draft("s_ok", "（虚构）正常草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    findings = store.findings_for_task(task_id)
    kinds = {(f.kind.value, f.severity.value) for f in findings}
    assert ("missing_step", "blocking") in kinds, f"实际：{kinds}"
    assert ("duplicate_candidate", "info") in kinds
    assert ("batch_anomaly", "blocking") in kinds, "缺键草稿必须映射 BATCH_ANOMALY"


def test_p1_path_preserved_when_threshold_not_exceeded(env, settings, tmp_path):
    """P1 兼容：默认阈值（100000）+ 无 batch_draft_objects 适配器 → 走原单文档
    路径，无批次检查点键；draft_objects 正常消费。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "p1keep")

    class PlainText:
        name = "simulated-text"
        version = "test"
        simulated = True

        def draft_objects(self, parsed, understandings):
            return [{"key": "k1", "otype": "section", "title": "（虚构）标题",
                     "body": "（虚构）正文。", "image_refs": [],
                     "applicability": {}, "relations": [],
                     "source": {"section_id": None}}]

    bob = load_identities(_IDENTITIES).actor("bob")
    task = run_task(store, engine, task_id, bob, adapters={"text": PlainText()})
    assert task.status == TaskStatus.PENDING_REVIEW
    results = store.get_task(task_id).stage_results
    assert f"text:{doc_id}:batches" not in results, "不得产生批次清单键"
    assert f"text:{doc_id}:batch:aggregate" not in results
    entries = results["text:drafts"]["drafts"]
    assert all(e.get("batch_id", "") == "" for e in entries), \
        "P1 草稿条目 batch_id 必须为空串（三元组退化兼容）"


def test_old_p1_done_marker_reused_over_batch_path(env, settings, tmp_path):
    """OBS-M-009：旧 P1 文档级完成标记优先于批次路径判定。部分完成多文档任务
    恢复时，已完成文档零模型调用、结果原样保留；未完成文档正常走批次路径。"""
    store, engine, _registry = env
    settings.data_root.mkdir(parents=True, exist_ok=True)
    doc_ids = []
    for name in ("m009a", "m009b"):
        path = tmp_path / name / f"{name}.docx"
        build_delivery_a_manual(path)
        doc_ids.append(register_document(store, settings, path, fictional=True))
    doc1, doc2 = doc_ids
    task_id = "task_runner_m009"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=doc_ids))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    class PlainTextThenFail:
        """P1 适配器：第一份文档成功，第二份崩溃（构造部分完成状态）。"""

        name, version, simulated = "simulated-text", "test", True

        def __init__(self):
            self.calls = 0

        def draft_objects(self, parsed, understandings):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("（虚构）第二份文档整理失败")
            return [{"key": "k1", "otype": "section", "title": "（虚构）标题",
                     "body": "（虚构）正文。", "image_refs": [],
                     "access_labels": ["general"], "applicability": {},
                     "relations": [], "source": {"section_id": None}}]

    bob = load_identities(_IDENTITIES).actor("bob")
    # P1 路径的整理异常由 timed 原样重抛（批次路径才包装 StateTransitionError）；
    # run_task 据此把任务转 failed 后 re-raise。
    with pytest.raises(RuntimeError, match="第二份文档整理失败"):
        run_task(store, engine, task_id, bob, adapters={"text": PlainTextThenFail()})
    assert store.get_task(task_id).status == TaskStatus.FAILED
    mid = store.get_task(task_id).stage_results
    assert mid[f"text:{doc1}"]["drafts"], "文档1旧 P1 完成标记必须已持久化"

    fake = FakeBatchText(lambda bid, content: [
        _draft(f"s_{bid[-4:]}", "（虚构）恢复批草稿。", source_keys=_own_keys(content))])
    task = run_task(store, engine, task_id, bob, adapters={"text": fake})
    assert task.status == TaskStatus.PENDING_REVIEW

    results = store.get_task(task_id).stage_results
    assert f"text:{doc1}:batches" not in results, "已完成文档不得重新批次化"
    assert f"text:{doc1}:batch:aggregate" not in results
    d2_ids = {b["batch_id"] for b in results[f"text:{doc2}:batches"]["batches"]}
    assert set(fake.calls) <= d2_ids, "批次模型调用必须全部属于未完成的文档2"

    entries = results["text:drafts"]["drafts"]
    d1_entries = [e for e in entries if e["doc_id"] == doc1]
    assert d1_entries and all(e["batch_id"] == "" for e in d1_entries), \
        "复用的旧 P1 结果必须原样保留（batch_id 为空串）"
    d2_entries = [e for e in entries if e["doc_id"] == doc2]
    assert d2_entries and all(e["batch_id"] for e in d2_entries)


def test_truncated_split_binds_calls_to_current_manifest(env, settings, tmp_path):
    """OBS-M-008：截断子批重切后，截断父批（中间态）与全部子批的调用记录都
    必须绑定**当前持久化清单**条目的输入指纹，不允许空指纹记账。"""
    from brflow.adapters.qwen import QwenOutputTruncatedError

    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "trunc")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        if batch_id == "batch_0001":
            raise QwenOutputTruncatedError("（虚构）输出截断，触发子批重切")
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。",
                       source_keys=_own_keys(content))]

    bob = load_identities(_IDENTITIES).actor("bob")
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    manifest = store.get_task(task_id).stage_results[f"text:{doc_id}:batches"]
    entries = {b["batch_id"]: b for b in manifest["batches"]}
    children = [bid for bid in entries
                if bid.startswith("batch_0001") and bid != "batch_0001"]
    assert children, "夹具前提：batch_0001 必须被截断重切出子批"
    assert all(entries[bid]["parent_batch_id"] == "batch_0001" for bid in children)

    calls = [c for c in store.list_adapter_calls(task_id)
             if c.stage == "text" and c.adapter == "fake-batch-text"]
    truncated = next((c for c in calls
                      if c.checkpoint_item_key == f"text:{doc_id}:batch:batch_0001"), None)
    assert truncated is not None and truncated.status == "truncated", \
        "截断父批的调用必须如实入账（含 usage）"
    child_calls = [c for c in calls
                   if c.checkpoint_item_key.rsplit(":", 1)[-1] in children]
    assert child_calls and all(c.status == "done" for c in child_calls)
    for c in calls:
        bid = c.checkpoint_item_key.rsplit(":", 1)[-1]
        assert bid in entries, f"调用绑定到清单外的批次：{bid}"
        assert c.input_fingerprint == entries[bid]["input_sha256"], \
            f"批次 {bid} 的调用指纹必须等于当前清单条目 input_sha256"
        assert c.model_identifier == "fake-batch-model"
        assert c.prompt_version == "p2-prompt-v1"


def test_resume_adopts_done_children_without_recall(env, settings, tmp_path):
    """OBS-M-008：子批恢复——截断子批完成后任务失败于后续批，恢复时子批与
    截断父批全部跳过（零重复调用），指纹逐条绑定当前清单条目。"""
    from brflow.adapters.qwen import QwenOutputTruncatedError

    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "adopt")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def crash_script(batch_id, content):
        if batch_id == "batch_0001":
            raise QwenOutputTruncatedError("（虚构）输出截断")
        if batch_id == "batch_0002":
            raise RuntimeError("（虚构）批次模型调用失败")
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）草稿。",
                       source_keys=_own_keys(content))]

    bob = load_identities(_IDENTITIES).actor("bob")
    with pytest.raises(StateTransitionError, match="批次整理失败"):
        run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(crash_script)})

    resumed: list[str] = []

    def resume_script(batch_id, content):
        resumed.append(batch_id)
        assert not batch_id.startswith("batch_0001"), \
            "截断父批与已完成子批不得重复调用模型"
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）恢复草稿。",
                       source_keys=_own_keys(content))]

    task = run_task(store, engine, task_id, bob,
                    adapters={"text": FakeBatchText(resume_script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    manifest = store.get_task(task_id).stage_results[f"text:{doc_id}:batches"]
    entries = {b["batch_id"]: b for b in manifest["batches"]}
    children = {bid for bid in entries
                if bid.startswith("batch_0001") and bid != "batch_0001"}
    assert children and not (set(resumed) & children), \
        "恢复必须跳过已完成子批"
    for c in [c for c in store.list_adapter_calls(task_id)
              if c.adapter == "fake-batch-text"]:
        bid = c.checkpoint_item_key.rsplit(":", 1)[-1]
        assert bid in entries
        assert c.input_fingerprint == entries[bid]["input_sha256"], \
            f"恢复调用 {bid} 指纹必须绑定当前清单条目"


def test_version_change_rebuilds_manifest_and_binds_fingerprints(env, settings,
                                                                 tmp_path):
    """OBS-M-008：提示词版本变化 → 清单检查点不符 → plan_fresh 重建（r1 代次），
    全部批次重跑，每次调用绑定重建后清单条目（不沿用初始清单缓存）。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "rebuild")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def crash_script(batch_id, content):
        if batch_id == "batch_0002":
            raise RuntimeError("（虚构）批次模型调用失败")
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）草稿。",
                       source_keys=_own_keys(content))]

    bob = load_identities(_IDENTITIES).actor("bob")
    with pytest.raises(StateTransitionError, match="批次整理失败"):
        run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(crash_script)})

    rebuilt: list[str] = []

    class RebuiltFake(FakeBatchText):
        batch_prompt_version = "p2-prompt-v2"  # 触发清单版本检查点不符 → 重建

    def rebuilt_script(batch_id, content):
        rebuilt.append(batch_id)
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）重建批草稿。",
                       source_keys=_own_keys(content))]

    task = run_task(store, engine, task_id, bob,
                    adapters={"text": RebuiltFake(rebuilt_script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    manifest = store.get_task(task_id).stage_results[f"text:{doc_id}:batches"]
    assert manifest["generation"] == 1, "版本不符必须整单重建（代次 +1）"
    assert manifest["prompt_version"] == "p2-prompt-v2"
    entries = {b["batch_id"]: b for b in manifest["batches"]}
    assert rebuilt and all(bid.endswith("r1") for bid in rebuilt), \
        f"重建后批次 ID 必须带 r1 代次：{sorted(rebuilt)}"
    assert {bid[:-2] for bid in rebuilt} == {bid[:-2] for bid in entries}, \
        "重建后必须整单重跑（不沿用旧批次结果）"
    calls = [c for c in store.list_adapter_calls(task_id)
             if c.adapter == "fake-batch-text"
             and c.checkpoint_item_key.rsplit(":", 1)[-1].endswith("r1")]
    assert len(calls) == len(rebuilt)
    for c in calls:
        bid = c.checkpoint_item_key.rsplit(":", 1)[-1]
        assert bid in entries and c.prompt_version == "p2-prompt-v2"
        assert c.input_fingerprint == entries[bid]["input_sha256"], \
            f"重建调用 {bid} 指纹必须绑定重建后清单条目"


def test_batch_anomaly_findings_resolvable_and_gate_approval(env, settings,
                                                             tmp_path):
    """OBS-M-006：聚合异常 Finding 主体可解析——合法操作者可见、可消解；
    无匹配标签操作者默认拒绝；阻断项消解前任务不得批准，消解后可批准。"""
    store, engine, task_id, doc_id = _register_task(env, settings, tmp_path, "resolve")
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id.endswith("0001"):
            return [
                _draft("f1", "流程（虚构）。", otype="process",
                       relations=[{"step_key": "ghost_step", "position": 1}],
                       source_keys=keys),
                _draft("dup", "重复键一（虚构）。", source_keys=keys),
                _draft("dup", "重复键二（虚构）。", source_keys=keys),
                _draft(None, "缺键草稿（虚构）。", with_key=False, source_keys=keys)]
        return [_draft("s_ok", "（虚构）正常草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    restricted = ActorContext(user_id="restricted", roles=[Role.REVIEWER],
                              allowed_labels=["blinded_sim"])  # 无 general 标签
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    findings = store.findings_for_task(task_id)
    batch_findings = [f for f in findings
                      if f.evidence.get("rule") == "长文批次聚合结构异常，转人工核对"]
    assert batch_findings, "聚合异常必须落库为 Finding"
    for f in batch_findings:
        labels = participant_labels(store, f)
        assert labels is not None, \
            f"主体必须可解析：{f.kind.value}/{f.subject_type}:{f.subject_id}"
        ensure_participants_visible(store, bob, f)  # 不抛 = 合法操作者可见
        with pytest.raises(PermissionDeniedError):
            ensure_participants_visible(store, restricted, f), \
                "无匹配标签的操作者必须默认拒绝"

    # 主体形状：flow_key 唯一命中 → 绑流程对象；key 级异常（含重复 key——参与
    # 来源含被丢弃草稿）→ 绑来源层；无对象（缺键草稿）→ 绑来源层
    missing = next(f for f in batch_findings if f.kind == FindingKind.MISSING_STEP)
    assert missing.subject_type == "object" and missing.subject_version == 1
    assert store.get_object(missing.subject_id, 1) is not None
    dup = next(f for f in batch_findings if f.kind == FindingKind.DUPLICATE_CANDIDATE)
    assert dup.subject_type == "source" and dup.subject_id == doc_id, \
        "同批重复 key 的参与来源含被丢弃草稿，必须绑来源层逐项校验（不得绑保留对象替代）"
    assert dup.subject_labels and all(item == ["general"]
                                      for item in dup.subject_labels)
    nokey = next(f for f in batch_findings if f.kind == FindingKind.BATCH_ANOMALY)
    assert nokey.subject_type == "source" and nokey.subject_id == doc_id
    assert nokey.subject_labels and all(item == ["general"]
                                        for item in nokey.subject_labels), \
        "来源层标签必须按来源块逐项保存（非整文档并集单项）"

    # 批准闸门：阻断项未消解 → 不自动批准
    scope = store.get_task(task_id).scope["object_versions"]
    first_oid = sorted(scope)[0]
    approve_object(store, engine, bob, first_oid, scope[first_oid])
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW, \
        "存在未消解阻断项时任务不得自动批准"

    blockers = [f for f in store.findings_for_task(task_id)
                if f.severity == FindingSeverity.BLOCKING
                and f.resolution == FindingResolution.OPEN]
    assert blockers, "前提：存在阻断项"
    for f in blockers:
        resolve_finding(store, engine, bob, f.finding_id,
                        FindingResolution.KEEP_BOTH, note="（虚构）人工核对通过")
    for oid, ver in scope.items():
        approve_object(store, engine, bob, oid, ver)
    assert store.get_task(task_id).status == TaskStatus.APPROVED, \
        "阻断项消解后任务应可正常批准（异常处置闭环）"


_MIXED_BODY = "（虚构演示）混合权限批次来源正文。" * 16  # ~256 字符，单行单块


def _mixed_payload() -> dict:
    """混合权限虚构载荷：16 个来源对象 g/b 交替（约 6.5k 字符估算输入 →
    批次路径），每批装箱多个来源块且交替标签保证混合权限批；标签逐块独立。"""
    objects = []
    for i in range(1, 17):
        objects.append({
            "otype": "step", "key": f"k{i}", "title": f"（虚构）步骤{i}",
            "body": _MIXED_BODY,
            "access_labels": ["general"] if i % 2 else ["blinded_sim"],
            "applicability": {}, "source": {"section_id": None}})
    return {"simulated": True,
            "document": {"filename": "mixed-fiction.json", "format": "json"},
            "sections": [], "images": [], "proposed_objects": objects}


def test_mixed_label_sources_itemwise_visibility(env, settings, tmp_path):
    """OBS-M-006 复审回归：来源标签按来源块逐项保存并逐项校验——

    - 仅持部分权限（general）者：看不到受限证据（展示占位）、不能消解（零写入）；
    - 持全部相关权限者：可见、可正常消解；
    - 缺失/畸形/无法确定的来源映射：默认拒绝（None），不用并集替代。
    """
    store, engine, _registry = env
    payload_path = tmp_path / "mixed-fiction.json"
    payload_path.write_text(json.dumps(_mixed_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m006_mixed"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        drafts = [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]
        if batch_id == "batch_0001":  # 注入无对象可绑的批次级异常（来源层绑定）
            drafts.append(_draft(None, "缺键草稿（虚构）。", with_key=False,
                                 source_keys=keys))
        return drafts

    bob = load_identities(_IDENTITIES).actor("bob")  # general + blinded_sim
    general_only = ActorContext(user_id="general_only", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    src_findings = [f for f in store.findings_for_task(task_id)
                    if f.subject_type == "source"]
    assert len(src_findings) == 1, "缺键草稿异常必须绑来源层"
    f0 = src_findings[0]
    items = f0.subject_labels or []
    assert len(items) >= 2, "混合权限批必须逐项保存多个来源块"
    assert {tuple(item) for item in items} == {("general",), ("blinded_sim",)}, \
        f"逐项标签必须保留各来源块独立集合：{items}"
    assert ["general", "blinded_sim"] not in items, \
        "不得出现整批并集单项（任一匹配即放行会扩大权限）"

    labels = participant_labels(store, f0)
    assert labels == items, "解析结果必须逐项透传（消费端逐项校验）"
    # 展示口径（export.report 同规则）：部分权限者任一项不可见 → 占位
    assert not all(can_see(general_only, list(ls)) for ls in labels), \
        "仅 general 权限者不得视为全部来源可见（受限证据必须过滤）"
    assert all(can_see(bob, list(ls)) for ls in labels)
    # 消解闸门：部分权限 → 拒绝且零写入；全部相关权限 → 可消解
    with pytest.raises(PermissionDeniedError):
        resolve_finding(store, engine, general_only, f0.finding_id,
                        FindingResolution.KEEP_BOTH)
    assert store.get_finding(f0.finding_id).resolution == FindingResolution.OPEN, \
        "权限不足不得产生任何写入"
    resolve_finding(store, engine, bob, f0.finding_id, FindingResolution.KEEP_BOTH,
                    note="（虚构）混合权限来源人工核对通过")
    assert store.get_finding(f0.finding_id).resolution == FindingResolution.KEEP_BOTH

    # ACL 负例：缺失/畸形来源映射一律不可解析（默认拒绝），不猜测
    def _src(labels):
        return Finding(finding_id="fnd_src_negative", task_id=task_id,
                       kind=FindingKind.BATCH_ANOMALY,
                       severity=FindingSeverity.BLOCKING,
                       subject_type="source", subject_id=doc_id,
                       subject_labels=labels)
    for bad in (None, [], ["general"], [["general"], []],
                [["general"], "blinded_sim"], [["general", ""]]):
        assert participant_labels(store, _src(bad)) is None, f"畸形映射必须拒绝：{bad!r}"


def test_cross_batch_same_key_rejected_draft_binds_source_labels(env, settings,
                                                                 tmp_path):
    """OBS-M-006 复审二回归：跨批同名 key + 不同权限 + 其中一份被拒收。

    批1 接受 general 的 s1；批2 的 blinded_sim 同名 s1 因缺 source_keys 被聚合
    拒收（draft_missing_source）。该阻断 Finding 必须绑批2 来源块逐项标签，
    不得绑定批1 的同名对象（绕过逐来源权限）：普通权限者不可见、不可消解且
    零写入；全部相关权限者可正常处置。"""
    store, engine, _registry = env
    payload_path = tmp_path / "mixed-fiction-cross.json"
    payload_path.write_text(json.dumps(_mixed_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m006_cross"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [_draft("s1", "（虚构）公开同名步骤（批1，已接受）。",
                           labels=("general",), source_keys=keys)]
        if batch_id == "batch_0002":
            # 受限同名草稿：缺 source_keys → 聚合拒收 + draft_missing_source
            return [_draft("s1", "（虚构）受限同名步骤（批2，被拒收）。",
                           labels=("blinded_sim",), source_keys=[])]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    general_only = ActorContext(user_id="general_only_cross", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    # 前提：批1 的 general 同名对象已接受且唯一
    scope_objects = [store.get_object(oid, ver) for oid, ver in
                     store.get_task(task_id).scope["object_versions"].items()]
    s1_objs = [o for o in scope_objects if o.title == "（虚构）s1"]
    assert len(s1_objs) == 1 and s1_objs[0].access_labels == ["general"], \
        "夹具前提：批1 general 同名对象已接受"

    rejected = next(f for f in store.findings_for_task(task_id)
                    if f.evidence.get("code") == "draft_missing_source")
    assert rejected.kind == FindingKind.BATCH_ANOMALY
    assert rejected.evidence.get("key") == "s1", "夹具前提：被拒收草稿与批1 同名"
    assert rejected.subject_type == "source", \
        "key 级异常不得绑定其他批次的同名对象（绕过逐来源权限）"
    assert rejected.subject_id == doc_id
    items = rejected.subject_labels or []
    assert {tuple(x) for x in items} == {("general",), ("blinded_sim",)}, \
        f"必须绑其所在批次（批2）来源块逐项标签：{items}"
    assert items != s1_objs[0].access_labels, "不得以批1 对象的单项标签替代参与来源"

    # 普通权限者：不可见、不可消解、零写入
    labels = participant_labels(store, rejected)
    assert labels == items
    assert not all(can_see(general_only, list(ls)) for ls in labels), \
        "仅 general 权限者不得视为批2 受限来源可见"
    with pytest.raises(PermissionDeniedError):
        resolve_finding(store, engine, general_only, rejected.finding_id,
                        FindingResolution.KEEP_BOTH)
    assert store.get_finding(rejected.finding_id).resolution == FindingResolution.OPEN, \
        "权限不足不得产生任何写入"
    # 全部相关权限者可正常处置
    resolve_finding(store, engine, bob, rejected.finding_id,
                    FindingResolution.KEEP_BOTH,
                    note="（虚构）受限拒收草稿人工核对通过")
    assert store.get_finding(rejected.finding_id).resolution == FindingResolution.KEEP_BOTH


def _assert_itemwise_disposition_gate(store, engine, finding, bob, partial):
    """逐项权限处置闸门通用断言（OBS-M-006）：部分权限者不可见、不可消解且
    零写入；全部相关权限者可正常处置（展示过滤与消解同口径）。"""
    labels = participant_labels(store, finding)
    assert labels is not None and labels == finding.subject_labels
    assert not all(can_see(partial, list(ls)) for ls in labels), \
        "部分权限者不得视为全部参与来源可见（受限证据必须过滤）"
    with pytest.raises(PermissionDeniedError):
        resolve_finding(store, engine, partial, finding.finding_id,
                        FindingResolution.KEEP_BOTH)
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.OPEN, \
        "权限不足不得产生任何写入"
    resolve_finding(store, engine, bob, finding.finding_id, FindingResolution.KEEP_BOTH,
                    note="（虚构）人工核对通过")
    assert store.get_finding(finding.finding_id).resolution == FindingResolution.KEEP_BOTH


def test_flow_key_span_batches_bind_participating_batch_labels(env, settings,
                                                               tmp_path):
    """OBS-M-006 复审三回归：flow_key_span_batches（携带 batch_ids）——
    跨批同名流程的阻断 Finding 必须绑定各参与批次来源块逐项标签：
    部分权限者不可见、不可消解且零写入；全部相关权限者可处置。"""
    store, engine, _registry = env
    payload_path = tmp_path / "mixed-fiction-span.json"
    payload_path.write_text(json.dumps(_mixed_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m006_span"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [
                _draft("f1", "（虚构）流程甲（批1）。", otype="process",
                       relations=[{"step_key": "s_a", "position": 1,
                                   "conditions": {"note": "（虚构）条件甲"}}],
                       source_keys=keys),
                _draft("s_a", "（虚构）步骤甲（批1）。", source_keys=keys)]
        if batch_id == "batch_0002":
            return [
                _draft("f1", "（虚构）流程甲同名（批2）。", otype="process",
                       relations=[{"step_key": "s_b", "position": 1,
                                   "conditions": {"note": "（虚构）条件乙"}}],
                       source_keys=keys),
                _draft("s_b", "（虚构）步骤乙（批2）。", source_keys=keys)]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    general_only = ActorContext(user_id="general_only_span", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    span = next(f for f in store.findings_for_task(task_id)
                if f.evidence.get("code") == "flow_key_span_batches")
    assert span.subject_type == "source" and span.subject_id == doc_id, \
        "跨批同名流程命中多个对象，必须回退来源层并携带参与批次标签"
    # 绑定基准 = 持久化来源索引中两个参与批次的来源块逐项拼接
    idx = (store.get_task(task_id).stage_results
           [f"text:{doc_id}:batch:aggregate"]["source_label_indexes"]["batches"])
    expected = idx["batch_0001"] + idx["batch_0002"]
    assert span.evidence.get("batch_ids") == ["batch_0001", "batch_0002"]
    assert len(expected) >= 4, "夹具前提：参与批次各含多个来源块"
    assert {tuple(x) for x in expected} == {("general",), ("blinded_sim",)}, \
        "夹具前提：两个参与批次均为混合权限"
    assert span.subject_labels == expected, \
        f"必须按 batch_ids 顺序逐项绑定各参与批次来源块：{span.subject_labels}"
    _assert_itemwise_disposition_gate(store, engine, span, bob, general_only)


def test_shared_step_condition_diff_binds_document_source_superset(env, settings,
                                                                   tmp_path):
    """OBS-M-006 复审四回归：跨流程 shared_step_condition_diff（仅 step_key）——
    条件证据 variants 来自**引用**该步骤的各流程关系（可跨批），绑定必须是
    文档全部来源块的逐项保守超集，不得只绑步骤定义批次。
    部分权限者不可见、不可消解且零写入；全部相关权限者可处置。"""
    store, engine, _registry = env
    payload_path = tmp_path / "mixed-fiction-diff.json"
    payload_path.write_text(json.dumps(_mixed_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m006_diff"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [
                _draft("f1", "（虚构）流程一（批1）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）共享条件甲"}}],
                       source_keys=keys),
                _draft("sh", "（虚构）共享步骤（批1）。", source_keys=keys)]
        if batch_id == "batch_0002":
            return [
                _draft("f2", "（虚构）流程二（批2）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）共享条件乙"}}],
                       source_keys=keys),
                _draft("sh", "（虚构）共享步骤（批2）。", source_keys=keys)]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    general_only = ActorContext(user_id="general_only_diff", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    diff = next(f for f in store.findings_for_task(task_id)
                if f.evidence.get("code") == "shared_step_condition_diff")
    assert "flow_key" not in diff.evidence, "夹具前提：跨流程差异分支仅携带 step_key"
    assert diff.subject_type == "source" and diff.subject_id == doc_id
    # 绑定基准 = 文档全部来源块逐项（复审四：证据来自引用方流程关系，步骤
    # 定义批次只是参与来源子集，必须以保守超集覆盖，且严格大于旧绑定）
    agg_idx = (store.get_task(task_id).stage_results
               [f"text:{doc_id}:batch:aggregate"]["source_label_indexes"])
    blocks = agg_idx["blocks"]
    expected = [blocks[k] for k in sorted(blocks)]
    old_binding = agg_idx["batches"]["batch_0001"] + agg_idx["batches"]["batch_0002"]
    assert len(expected) > len(old_binding), \
        "夹具前提：文档来源块多于两个参与批次（超集必须严格更大）"
    assert {tuple(x) for x in expected} == {("general",), ("blinded_sim",)}, \
        "夹具前提：文档为混合权限"
    assert diff.subject_labels == expected, \
        f"必须绑定文档全部来源块逐项保守超集：{diff.subject_labels}"
    _assert_itemwise_disposition_gate(store, engine, diff, bob, general_only)


_CROSSREF_BODY = "（虚构演示）跨批引用条件差异来源正文。" * 62  # ~1178 字符，单行单块


def _crossref_payload() -> dict:
    """揭露型载荷：c1 公开、其余受限（每块 ~1.4k 字符估算 >1250 → 确定性
    1 块/批，实测验证）。batch_0001 = c1（全公开，sh 定义批——旧绑定对
    general_only 放行的泄漏前提）；batch_0002 = c2（受限，f2 引用条件的
    来源批）。若装箱策略变化导致前提断言失败，按新装箱调整标签顺序。"""
    objects = []
    for i in range(1, 7):
        objects.append({
            "otype": "step", "key": f"c{i}", "title": f"（虚构）来源{i}",
            "body": _CROSSREF_BODY,
            "access_labels": ["general"] if i == 1 else ["blinded_sim"],
            "applicability": {}, "source": {"section_id": None}})
    return {"simulated": True,
            "document": {"filename": "crossref-fiction.json", "format": "json"},
            "sections": [], "images": [], "proposed_objects": objects}


def test_shared_step_diff_public_defines_restricted_references(env, settings,
                                                               tmp_path):
    """OBS-M-006 复审四关闭条件回归：公开批定义一次共享步骤、受限批仅引用
    并提供不同条件——条件差异 Finding 的参与来源必须覆盖引用方（受限批）：
    部分权限者证据被过滤、消解拒绝且零写入；全权限者可正常处置。"""
    store, engine, _registry = env
    payload_path = tmp_path / "crossref-fiction.json"
    payload_path.write_text(json.dumps(_crossref_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m006_xref"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [
                _draft("f1", "（虚构）公开流程（批1，定义共享步骤）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）公开条件甲"}}],
                       source_keys=keys),
                _draft("sh", "（虚构）共享步骤（批1，全公开）。", source_keys=keys)]
        if batch_id == "batch_0002":
            # 受限流程：仅跨批引用批1 的 sh 并给出不同条件，不定义第二个 sh
            return [
                _draft("f2", "（虚构）受限流程（批2，仅引用共享步骤）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）受限条件乙"}}],
                       source_keys=keys)]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    general_only = ActorContext(user_id="general_only_xref", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    # 夹具前提：sh 仅批1 定义一次且全公开；批1 来源块全 general；批2 含受限块
    scope_objects = [store.get_object(oid, ver) for oid, ver in
                     store.get_task(task_id).scope["object_versions"].items()]
    sh_objs = [o for o in scope_objects if o.title == "（虚构）sh"]
    assert len(sh_objs) == 1 and sh_objs[0].access_labels == ["general"], \
        "夹具前提：共享步骤仅批1 定义一次且全公开"
    agg_idx = (store.get_task(task_id).stage_results
               [f"text:{doc_id}:batch:aggregate"]["source_label_indexes"])
    assert all(item == ["general"] for item in agg_idx["batches"]["batch_0001"]), \
        "夹具前提：批1 全公开（旧绑定会对 general_only 放行，揭露漏绑）"
    assert any(item == ["blinded_sim"]
               for item in agg_idx["batches"]["batch_0002"]), \
        "夹具前提：批2 含受限来源块（引用方受限条件所在批）"

    diff = next(f for f in store.findings_for_task(task_id)
                if f.evidence.get("code") == "shared_step_condition_diff")
    assert diff.evidence.get("step_key") == "sh"
    assert diff.subject_type == "source" and diff.subject_id == doc_id
    blocks = agg_idx["blocks"]
    expected = [blocks[k] for k in sorted(blocks)]
    assert any(item == ["blinded_sim"] for item in expected), \
        "保守超集必须包含受限引用批来源块"
    assert diff.subject_labels == expected, \
        f"必须绑定文档全部来源块逐项保守超集（覆盖引用方受限来源）：{diff.subject_labels}"

    # 部分权限者：证据被过滤、消解拒绝、零写入
    labels = participant_labels(store, diff)
    assert labels == diff.subject_labels
    assert not all(can_see(general_only, list(ls)) for ls in labels), \
        "仅 general 权限者不得视为含受限引用条件的参与来源全部可见"
    with pytest.raises(PermissionDeniedError):
        resolve_finding(store, engine, general_only, diff.finding_id,
                        FindingResolution.KEEP_BOTH)
    assert store.get_finding(diff.finding_id).resolution == FindingResolution.OPEN, \
        "权限不足不得产生任何写入"
    # 全部相关权限者可正常处置
    resolve_finding(store, engine, bob, diff.finding_id, FindingResolution.KEEP_BOTH,
                    note="（虚构）跨批引用条件人工核对通过")
    assert store.get_finding(diff.finding_id).resolution == FindingResolution.KEEP_BOTH


def test_image_ref_anomalies_bind_images_scope_and_default_deny(env, settings,
                                                                tmp_path):
    """OBS-M-010 配套行为兜底：图片类异常的参与来源策略——

    - missing_image_ref（doc_images，端到端）→ 绑文档图片逐项标签：部分权限者
      不可见、不可消解且零写入；全部相关权限者可处置；
    - unknown_image_ref（unresolvable，纯函数级）→ 参与来源不可确定 →
      subject_labels 为 None，任何操作者默认拒绝。端到端该异常不可达：checks
      阶段前置完整性校验（任一未注册资产引用在任何写入前整体拒绝）先于
      Finding 落库触发，属纵深防御冗余（M.md §13.2.4 复审五记录）。"""
    store, engine, _registry = env
    payload = _crossref_payload()
    payload["images"] = [{"asset_ref": "img_doc.png", "section_id": None,
                          "anchor_block_id": None, "caption": "（虚构）孤儿图",
                          "access_labels": ["blinded_sim"],
                          "source_locator": {}}]
    payload_path = tmp_path / "fiction-images.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
    (tmp_path / "img_doc.png").write_bytes(b"\x89PNG\r\n\x1a\nfictional")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_runner_m010_images"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    bob = load_identities(_IDENTITIES).actor("bob")
    general_only = ActorContext(user_id="general_only_imgs", roles=[Role.REVIEWER],
                                allowed_labels=["general"])
    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    missing = next(f for f in store.findings_for_task(task_id)
                   if f.evidence.get("code") == "missing_image_ref")
    assert missing.subject_type == "source" and missing.subject_id == doc_id
    assert missing.subject_labels == [["blinded_sim"]], \
        f"missing_image_ref 必须绑文档图片逐项标签：{missing.subject_labels}"
    labels = participant_labels(store, missing)
    assert not all(can_see(general_only, list(ls)) for ls in labels), \
        "仅 general 权限者不得视为受限图片来源可见"
    with pytest.raises(PermissionDeniedError):
        resolve_finding(store, engine, general_only, missing.finding_id,
                        FindingResolution.KEEP_BOTH)
    assert store.get_finding(missing.finding_id).resolution == FindingResolution.OPEN
    resolve_finding(store, engine, bob, missing.finding_id, FindingResolution.KEEP_BOTH,
                    note="（虚构）缺图人工核对通过")
    assert store.get_finding(missing.finding_id).resolution == FindingResolution.KEEP_BOTH

    # unknown_image_ref：纯函数级绑定行为（端到端被 checks 前置校验拦截，见上）
    from brflow.pipeline.runner import _batch_anomaly_findings
    unknown_findings = _batch_anomaly_findings(
        task_id, doc_id, [{"code": "unknown_image_ref", "detail": "（虚构）未知图"}],
        key_to_obj={}, source_label_indexes={"batches": {}, "blocks": {},
                                             "images": {"img_doc.png": ["blinded_sim"]}})
    assert len(unknown_findings) == 1
    unknown = unknown_findings[0]
    assert unknown.subject_type == "source" and unknown.subject_labels is None, \
        "unknown_image_ref 参与来源不可确定 → 默认拒绝（None）"
    assert unknown.kind == FindingKind.BATCH_ANOMALY \
        and unknown.severity == FindingSeverity.BLOCKING, "未登记特例码缺省映射"


def test_all_aggregate_anomaly_codes_have_subject_binding():
    """OBS-M-006 复审三 / OBS-M-010 收口：聚合器全部异常码 ↔ runner 实际策略
    表全量双向核对（护栏读取 _ANOMALY_POLICIES，不再维护重复清单）。

    - 新增聚合异常码未登记 → 失败（阻断 Finding 不得静默落入"主体不可解析"）；
    - 策略表残留聚合器已不存在的码 → 失败（防僵尸登记）；
    - 策略表词汇越界（未知 scope/subject）→ 失败（防拼写漂移静默走缺省分支）。"""
    import re
    from pathlib import Path
    from brflow.pipeline.runner import (_ANOMALY_POLICIES,
                                        _SUBJECT_POLICIES,
                                        _SUBJECT_SOURCE_SCOPES)
    src = (Path(__file__).resolve().parents[2] / "src" / "brflow" / "pipeline"
           / "longtext" / "aggregate.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'"code":\s*"([a-z_]+)"', src))
    table = set(_ANOMALY_POLICIES)
    assert codes == table, (
        f"聚合器异常码与策略表不一致："
        f"未登记 {sorted(codes - table)} / 已失效 {sorted(table - codes)}")
    for code, policy in _ANOMALY_POLICIES.items():
        assert policy.get("scope") in _SUBJECT_SOURCE_SCOPES, \
            f"{code}: 未知来源策略 {policy.get('scope')!r}"
        assert policy.get("subject", "source") in _SUBJECT_POLICIES, \
            f"{code}: 未知主体策略 {policy.get('subject')!r}"
    # 策略表词汇必须全部被使用（防分支死代码：某 scope 无人认领 = 行为无从
    # 覆盖；每个 scope 的行为由既有揭露型回归分别兜底）
    used_scopes = {p.get("scope") for p in _ANOMALY_POLICIES.values()}
    assert used_scopes == {"batch", "span_batches", "doc_images", "doc_superset",
                           "unresolvable"}, \
        f"策略表未覆盖全部来源策略分支：{sorted(used_scopes)}"
