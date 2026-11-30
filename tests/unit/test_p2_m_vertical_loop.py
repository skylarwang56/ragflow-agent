"""离线纵向闭环（M 阶段2；OBS-M-027/028 补齐后 v2，2026-11-05）。

- OBS-M-027：文本阶段走真实长文批次路径（A 的批次 Fake + 真实 executor/
  aggregate），断言模型批次数 ≥2、流程与步骤确实跨批（f1 产自批1、步骤 s2
  产自批2，关系重指向跨批对象），再继续检查/处置/批准/发布/MD 回读；
- OBS-M-028：处置经已挂载的 GET/POST 路由执行（与对照检查页同源 basis，
  含来源摘录/定位）；修订前读回 disposition.valid=true，修订后读回 false
  且给出原因，再继续发布与导出断言；
- 第二旅程（修订跨批）：保留单文档承载命名语义的诚实断言——内容一变即新
  文档；同版本重复发布零新增；旧版本文档仍在线（已知限制，登记不隐藏）。

全程离线：FakeBatchText/SimulatedText 视觉/FakeRagFlow/MockTransport，
虚构数据，无真实网络。发布闸门为真闸门 StorePublicationGate（含 OBS-M-024
补充的批准↔保存哈希绑定）。Python 闭环不执行 app.js——026 的运行时验证
仍归人工冒烟清单，本文件不冒充前端覆盖。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from brflow.auth.service import load_identities
from brflow.export.knowledge_markdown import markdown_export_payload
from brflow.integration import publish_entry as pe
from brflow.knowledge.contracts import (
    BatchAuthorization,
    ConsistencyStatus,
    compile_bundle,
)
from brflow.knowledge.p2_serialization import parse_markdown
from brflow.models.assets import VisionUnderstanding
from brflow.models.enums import FindingKind, FindingSeverity, TaskStatus
from brflow.models.review import Finding
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import document_asset_bindings, register_document
from brflow.pipeline.runner import run_task
from brflow.publish import FileBatchStore
from brflow.publish.single_doc import (
    SingleDocumentPublishService,
    single_document_name,
)
from brflow.review.consistency import JsonFileDispositionStore
from brflow.review.publish_gate import StorePublicationGate
from brflow.review.service import approve
from brflow.review.workbench import apply_object_edit
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from brflow.web.app import create_app
from tests.unit.delivery_samples import DEMO_TARGET
from tests.unit.fake_ragflow_c import FakeRagFlow
from tests.unit.test_delivery_a_parser import build_delivery_a_manual
from tests.unit.test_p2_m_runner_batch import FakeBatchText, _draft, _own_keys

_IDENTITIES = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"
_DISPOSITIONS_DIR = "check_dispositions"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'vertical_loop.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    return store, engine, load_identities(_IDENTITIES)


class _Creds:
    def auth_headers(self):
        return {"Authorization": "Bearer fictional"}


def _grant(plan) -> BatchAuthorization:
    return BatchAuthorization(
        batch_id=plan.batch_id,
        bundle_business_sha256=plan.bundle_business_sha256,
        target_fingerprint=plan.target.fingerprint,
        granted_by="bob", granted_at=datetime.now(timezone.utc).isoformat(),
        note="（虚构）纵向闭环批次授权")


def _make_stack(settings, tmp_path):
    """Fake 远端 + 同一批次存储上可重复构造的服务（重复发布语义验证用）。"""
    fake = FakeRagFlow()
    transport = httpx.MockTransport(fake.handler)
    batch_store = FileBatchStore(tmp_path / "b")

    def mk():
        return SingleDocumentPublishService(
            batch_store, http_timeout=5.0, transport=transport,
            poll_interval=0.01, max_poll_attempts=6,
            asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path)
            .read_bytes())

    return fake, mk


def _batched_task(store, engine, settings, tmp_path, task_id):
    """虚构手册（真实本地解析）→ 长文批次路径（模型分批 ≥2、流程跨批）→
    pending_review；注入冲突检查态（模拟 P1 检查器产物）。返回 (bob,
    asset_ids, doc_id)。"""
    settings.qwen_max_input_chars = 5000        # 硬上限 < 手册解析估算 → 批次路径
    settings.longtext_target_chars = 2500       # 批目标 < 硬上限：为装配开销留余量
    docx = build_delivery_a_manual(tmp_path / "manual" / "m.docx")
    doc_id = register_document(store, settings, docx, fictional=True)
    bindings = document_asset_bindings(store, store.get_document(doc_id))
    asset_ids = list(bindings.values())
    assert asset_ids, "手册必须携带配图（富媒体闭环前提）"
    ref0 = next(ref for ref, aid in bindings.items() if aid == asset_ids[0])
    bob = load_identities(_IDENTITIES).actor("bob")
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))

    def script(batch_id, content):
        if batch_id.endswith("0001"):
            return [
                _draft("f1", "流程总述（虚构）。", otype="process",
                       relations=[
                           {"step_key": "s1", "position": 1,
                            "conditions": {"note": "（虚构）演示条件"}},
                           {"step_key": "s2", "position": 2, "conditions": {}}],
                       source_keys=_own_keys(content)),
                _draft("s1", "步骤一（虚构，批1）。",
                       source_keys=_own_keys(content),
                       image_refs=[ref0])]
        if batch_id.endswith("0002"):
            return [_draft("s2", "步骤二（虚构，批2）。",
                           source_keys=_own_keys(content))]
        return []

    task = run_task(store, engine, task_id, bob, adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    # OBS-M-027：模型分批 ≥2，且流程步骤确实跨批（草稿→对象按 (doc, 批, key)
    # 三元组标识；f1 产自批1，其位置 2 的步骤 s2 产自批2，关系重指向跨批命中）
    results = store.get_task(task_id).stage_results
    manifest = results[f"text:{doc_id}:batches"]
    batch_ids = [b["batch_id"] for b in manifest["batches"]]
    assert len(batch_ids) >= 2, f"夹具前提：模型必须分出多批（实际 {batch_ids}）"
    assert all(results[f"text:{doc_id}:batch:{bid}"]["status"] == "done"
               for bid in batch_ids)
    agg = results[f"text:{doc_id}:batch:aggregate"]
    f1_entries = [e for e in agg["drafts"] if e["draft"].get("key") == "f1"]
    s2_entries = [e for e in agg["drafts"] if e["draft"].get("key") == "s2"]
    assert f1_entries and all(e["batch_id"].endswith("0001") for e in f1_entries)
    assert s2_entries and all(e["batch_id"].endswith("0002") for e in s2_entries)
    assert f1_entries[0]["batch_id"] != s2_entries[0]["batch_id"], \
        "流程（批1）与其位置 2 的步骤（批2）必须来自不同模型批次"
    f1_obj = next(store.get_object(oid, ver)
                  for oid, ver in store.get_task(task_id)
                  .scope["object_versions"].items()
                  if store.get_object(oid, ver).title == "（虚构）f1")
    rels = store.get_flow_relations(f1_obj.object_id, 1)
    assert len(rels) == 2 and sorted(r.position for r in rels) == [1, 2]
    step2 = store.get_object(
        next(r for r in rels if r.position == 2).step_object_id,
        next(r for r in rels if r.position == 2).step_version)
    assert step2.title == "（虚构）s2", "位置 2 的关系必须重指向批2 的 s2 对象"

    # 冲突检查态（模拟检查器产物，手法与 B 侧路由测试一致）
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_{task_id}_conflict", asset_id=asset_ids[0],
        task_id=task_id,
        source_locator={"document_id": doc_id, "section_id": "sec_any"},
        context_ref={"section_id": "sec_any", "uncertainties": []},
        description="（虚构）截图显示用户列表页面",
        ocr_text="用户列表（虚构演示）",
        conflict_detected=True, adapter="simulated", adapter_version="p1-sim-1"))
    store.insert_finding(Finding(
        finding_id=f"fnd_{task_id}_conflict", task_id=task_id,
        kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="asset", subject_id=asset_ids[0],
        evidence={"ocr_text": "用户列表（虚构演示）",
                  "vision_description": "（虚构）截图显示用户列表页面"}))
    return bob, asset_ids, doc_id


def _checks_view(client, task_id):
    resp = client.get(f"/api/tasks/{task_id}/checks")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _dispose_via_route(client, task_id, asset_id):
    """OBS-M-028：处置经已挂载 POST 路由执行（basis 与对照检查页同源）。"""
    resp = client.post(
        f"/api/tasks/{task_id}/checks/asset/{asset_id}/disposition",
        json={"action": "keep_with_note", "note": "（虚构）保留原文并加警示语"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _approve_all(store, engine, bob, task_id):
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        approve(store, engine, bob, oid, ver)


def test_loop_batched_docx_dispose_publish_unified_md(env, settings, tmp_path):
    """单趟闭环（OBS-M-027/028 补齐）：模型分批 ≥2、流程跨批 → 检查视图 →
    处置经路由（读回 valid=true）→ 批准 → 组装（真实一致性）→ 真闸门发布
    → 统一 MD（恰一个规范围栏 + 回读一致 + 处置注记入载荷）。"""
    store, engine, registry = env
    task_id = "task_loop_v1"
    bob, asset_ids, _doc_id = _batched_task(store, engine, settings, tmp_path,
                                            task_id)
    client = TestClient(create_app(store, registry, settings),
                        base_url="http://127.0.0.1:8765")

    # 检查视图（路由侧构建，与对照检查页同源）
    item = next(i for i in _checks_view(client, task_id)["items"]
                if i["asset_id"] == asset_ids[0])
    assert item["status"] == "source_conflict"
    assert item["disposition"] is None

    # 处置（POST 路由）+ 修订前读回（GET 视图判定有效，含来源摘录/定位 basis）
    posted = _dispose_via_route(client, task_id, asset_ids[0])
    assert posted["disposition"]["valid"] is True, posted["disposition"]
    disp = next(i for i in _checks_view(client, task_id)["items"]
                if i["asset_id"] == asset_ids[0])["disposition"]
    assert disp is not None and disp["valid"] is True, disp
    assert disp["invalid_reason"] is None

    # 批准 → 组装（一致性真实状态进入发布输入）
    _approve_all(store, engine, bob, task_id)
    inputs = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    assert inputs.asset_consistency.get(asset_ids[0]) is \
        ConsistencyStatus.SOURCE_CONFLICT
    bundle = compile_bundle(inputs)
    assert any(asset_ids[0] in w and "来源冲突" in w
               for u in bundle.units for w in u.warnings), \
        "冲突警示必须进入发布单元"

    # 发布：plan（single_document_v1）→ 批次授权 → apply（Fake 远端，真闸门）
    fake, mk = _make_stack(settings, tmp_path)
    svc = mk()
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    assert plan.actions and plan.layout == "single_document_v1"
    result = svc.apply(plan, _grant(plan), bundle, _Creds(),
                       StorePublicationGate(store, registry))
    assert result.finished and not result.errors, result.errors
    assert fake.request_log, "远端写入必须发生（Fake 记录）"

    # 统一 MD（§3.4）：恰一个规范围栏；回读快照一致；处置注记入规范载荷
    disp_store = JsonFileDispositionStore(Path(settings.data_root)
                                          / _DISPOSITIONS_DIR)
    md_bytes, manifest_md = markdown_export_payload(
        bundle, dispositions=disp_store.list(task_id))
    text = md_bytes.decode("utf-8")
    assert text.count("```json brflow-knowledge") == 1, \
        "每任务主 MD 恰一个 brflow-knowledge 围栏块"
    payload = parse_markdown(text)
    payload_text = json.dumps(payload, ensure_ascii=False)
    assert asset_ids[0] in payload_text and "keep_with_note" in payload_text, \
        "一致性状态与处置注记必须进入规范载荷"
    assert manifest_md["unit_count"] == len(bundle.units)
    assert manifest_md["task_id"] == task_id


def test_loop_second_batch_after_revision_invalidates_disposition(
        env, settings, tmp_path):
    """跨批修订：v1 发布 → 受控修订 → v2 发布（第二发布批次）——处置经路由
    建立（修订前读回 valid=true），修订后读回 valid=false 且给出原因（读取侧
    basis 比对）；单文档承载内容一变即新文档（冻结命名语义），同版本重复
    发布零新增；旧版本文档仍在线如实断言（已知限制，登记不隐藏）。"""
    store, engine, registry = env
    task_id = "task_loop_v2"
    bob, asset_ids, _doc_id = _batched_task(store, engine, settings, tmp_path,
                                            task_id)
    client = TestClient(create_app(store, registry, settings),
                        base_url="http://127.0.0.1:8765")

    # 处置（路由）+ 修订前读回：有效
    _dispose_via_route(client, task_id, asset_ids[0])
    item = next(i for i in _checks_view(client, task_id)["items"]
                if i["asset_id"] == asset_ids[0])
    assert item["disposition"]["valid"] is True

    _approve_all(store, engine, bob, task_id)
    inputs1 = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    bundle1 = compile_bundle(inputs1)
    fake, mk = _make_stack(settings, tmp_path)
    svc = mk()
    plan1 = svc.plan(bundle1, DEMO_TARGET, "bob")
    gate = StorePublicationGate(store, registry)
    result1 = svc.apply(plan1, _grant(plan1), bundle1, _Creds(), gate)
    assert result1.finished and not result1.errors
    v1_name = single_document_name(bundle1)
    v1_doc_id = next(did for did, d in fake.documents.items()
                     if d["name"] == v1_name)

    # 修订处置依据所绑定的对象（视图 object_refs 之一，与页面同源）→ v2
    target_oid = item["object_refs"][0]["object_id"]
    target_ver = item["object_refs"][0]["version"]
    old_body = store.get_object(target_oid, target_ver).body
    revised = apply_object_edit(store, engine, bob, task_id, target_oid,
                                target_ver,
                                body="（虚构）闭环第二批次修订后的步骤正文。",
                                reason="（虚构）纵向闭环修订")
    # 步骤修订联动推进父流程关系版本（scope 出现 v2 待审对象，workbench
    # 语义）；对全 scope 重新批准——未变对象走幂等批准回放（R7 路径）
    _approve_all(store, engine, bob, task_id)
    assert store.get_object(revised.object_id, revised.version).review_state \
        .value == "approved"

    # 修订后读回（OBS-M-028）：处置失效且给出原因（有效处置→失效过程完整）
    disp = next(i for i in _checks_view(client, task_id)["items"]
                if i["asset_id"] == asset_ids[0])["disposition"]
    assert disp is not None and disp["valid"] is False, disp
    assert disp["invalid_reason"], "失效必须携带原因"

    # v2 组装：一致性状态仍如实携带（失效不隐藏现状）
    inputs2 = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    assert inputs2.asset_consistency.get(asset_ids[0]) is \
        ConsistencyStatus.SOURCE_CONFLICT

    # v2 发布（第二发布批次）：内容一变即新承载文档（single_doc 命名语义）
    bundle2 = compile_bundle(inputs2)
    plan2 = svc.plan(bundle2, DEMO_TARGET, "bob")
    grant2 = _grant(plan2)
    result2 = svc.apply(plan2, grant2, bundle2, _Creds(), gate)
    assert result2.finished and not result2.errors
    v2_name = single_document_name(bundle2)
    v2_doc_id = next(did for did, d in fake.documents.items()
                     if d["name"] == v2_name)
    assert v2_doc_id != v1_doc_id, "修订后业务哈希变化 → 新承载文档"

    # 同版本重复发布（§6）：按名称+内容哈希对账采用，不增有效内容
    docs_before_repeat = len(fake.documents)
    result3 = mk().apply(plan2, grant2, bundle2, _Creds(),
                         StorePublicationGate(store, registry))
    assert result3.finished and not result3.errors
    assert len(fake.documents) == docs_before_repeat, \
        "同版本重复发布不得新增承载文档"

    # v2 修订正文可检索；v2 承载文档内无 v1 旧正文；导出回读（处置注记入载荷）
    chunks = fake.retrievable_chunks([v2_doc_id])
    chunk_text = json.dumps(chunks, ensure_ascii=False)
    assert "（虚构）闭环第二批次修订后的步骤正文。" in chunk_text
    assert old_body not in chunk_text, "v2 承载文档内不得残留 v1 旧正文"
    assert v1_doc_id in fake.documents, \
        "已知限制（登记不隐藏）：旧版本文档按当前设计仍在线，替换策略待批"
    disp_store = JsonFileDispositionStore(Path(settings.data_root)
                                          / _DISPOSITIONS_DIR)
    md_bytes, _manifest = markdown_export_payload(
        bundle2, dispositions=disp_store.list(task_id))
    payload = parse_markdown(md_bytes.decode("utf-8"))
    assert "keep_with_note" in json.dumps(payload, ensure_ascii=False)
