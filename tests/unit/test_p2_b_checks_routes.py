"""P2 会话 B：对照检查路由测试（唯一写入者：B）。

覆盖（验收清单 §2）：Q01 冲突可见可定位、Q02 一致不冒充人工、Q03 不确定、
Q04 检查失败不绿、Q05 保留警示处置、Q06 修订使处置失效、Q08 检查保存不偷偷
批准、Q09 无批量清零入口；可选 review 默认关、失败≠通过、版本绑定失效。
路由以测试内 include_router 组合（等价 M 接线方式），不修改 M 的 app.py。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.knowledge.contracts import ConsistencyStatus  # noqa: E402
from brflow.models.assets import VisionUnderstanding  # noqa: E402
from brflow.models.enums import FindingKind, FindingSeverity  # noqa: E402
from brflow.models.review import Finding  # noqa: E402
from brflow.web.app import create_app  # noqa: E402
from brflow.web.p2_checks_routes import router as p2_checks_router  # noqa: E402
from tests.unit.test_p2_b_model_review import (  # noqa: E402
    FakeReviewClient, FailingReviewClient)

ROOT = Path(__file__).resolve().parents[2]
_BASE = "http://127.0.0.1:8765"


@pytest.fixture()
def p2web(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    app = create_app(store, registry, settings)
    app.include_router(p2_checks_router)  # M 接线时的同一组合方式
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=_BASE) as client:
        yield client, store, settings, registry, app


def _build_manual_to_bytes() -> bytes:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "虚构手册.docx"
        docxkit.build_manual(p)
        return p.read_bytes()


def _pending_task(client, store):
    """上传虚构手册并跑到 pending_review（离线规则/模拟链路）。"""
    data = _build_manual_to_bytes()
    resp = client.post("/api/uploads", files={"file": (name_default(), data,
                                                       "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                       data={"fictional": "true"})
    assert resp.status_code == 200, resp.text
    doc_id = resp.json()["doc_id"]
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    deadline = time.time() + 60
    while time.time() < deadline:
        info = client.get(f"/api/tasks/{task_id}").json()
        if info["status"] in ("pending_review", "failed"):
            assert info["status"] == "pending_review", info
            return task_id, doc_id
        time.sleep(0.1)
    raise AssertionError("任务未在 60s 内完成")


def name_default():
    return "虚构手册.docx"


def _inject_conflict(store, task_id: str, asset_id: str, ocr="用户列表（虚构演示）"):
    """注入可见冲突（理解 + finding），模拟 P1 检查器产物。"""
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_bconflict_{asset_id}", asset_id=asset_id, task_id=task_id,
        source_locator={"document_id": "doc_any", "section_id": "sec_any"},
        context_ref={"section_id": "sec_any", "uncertainties": []},
        description="（虚构）截图显示用户列表页面", ocr_text=ocr,
        conflict_detected=True, adapter="simulated", adapter_version="p1-sim-1"))
    store.insert_finding(Finding(
        finding_id=f"fnd_bconflict_{asset_id}", task_id=task_id,
        kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="asset", subject_id=asset_id,
        evidence={"ocr_text": ocr, "vision_description": "（虚构）截图显示用户列表页面"}))


def _items(resp_json):
    return {i["asset_id"]: i for i in resp_json["items"]}


# ---- 检查视图 --------------------------------------------------------------


def test_checks_view_shows_cn_status_and_locatable_evidence(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    resp = client.get(f"/api/tasks/{task_id}/checks")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["task_id"] == task_id
    assert set(data["summary"]) >= {"unchecked", "pending_confirm",
                                    "source_conflict", "confirmed_consistent",
                                    "check_failed"}
    items = _items(data)
    assert len(items) >= 2  # 手册含两张配图
    for it in items.values():
        assert it["image_url"].startswith("/api/assets/")
        assert it["status_cn"] and it["status_cn"] != it["status"]  # 提供中文名
        # 来源对照摘录必在（可定位）；视觉/OCR 按解析器设计如实留空（docx_parser
        # "不编造图片理解"），注入冲突后由 OCR 侧证据呈现（见下方断言）
        assert it["caption_or_body_excerpt"]
        assert it["source"]["document_id"] and it["source"]["section_id"]
    # 默认无冲突 → 机器提示一致（中文明确标注待人工确认）
    # OBS-B-004：DOCX 模拟链不产生视觉/OCR 观察 → 全部为不确定（待人工确认）；
    # 机器不得在空观察上下"一致"结论（有观察证据的一致样例在单元层覆盖）
    assert items and all(i["status"] == "pending_confirm" for i in items.values())

    # 注入冲突（Q01）→ 冲突项可见、可定位、差异含两侧文字
    target = next(iter(items))
    _inject_conflict(store, task_id, target)
    data2 = client.get(f"/api/tasks/{task_id}/checks").json()
    it2 = _items(data2)[target]
    assert it2["status"] == "source_conflict"
    assert it2["status_cn"] == "来源冲突"
    assert "用户列表" in it2["difference_summary"]
    assert it2["finding_ids"]
    assert data2["summary"]["source_conflict"] >= 1


def test_pending_confirm_item_not_green(p2web):
    """Q03/Q04 路由级：不确定项如实呈现"待人工确认"，不冒充一致/通过。

    注 1：OBS-B-004 后 DOCX 模拟链（空观察）默认即不确定，此项断言其不被
    显示为机器一致/通过，且"看不清"理解注入后原因可见。
    注 2：检查失败（CHECK_FAILED）在当前模拟链路由层不可达——库 FK 保证理解
    记录必有资产行，finding 类型又全部映射为冲突/待确认；其渲染与处置拒绝
    路径由服务级永久测试覆盖（test_p2_b_consistency.py 缺资产→检查失败、
    CHECK_FAILED 禁 keep_with_note），真实模型检查接入后经 check_errors 激活。
    """
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    items = _items(client.get(f"/api/tasks/{task_id}/checks").json())
    target = next(iter(items))
    # 注入"看不清"理解（last-wins 覆盖同一资产）→ 仍不确定且原因可见
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_blurry_{target}", asset_id=target, task_id=task_id,
        context_ref={"section_id": None,
                     "uncertainties": ["（虚构）图片模糊，无法判读截图内容"]},
        description="", adapter="simulated", adapter_version="p1-sim-1"))
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    it = _items(data)[target]
    assert it["status"] == "pending_confirm"
    assert "待人工确认" in it["status_cn"]
    assert it["status"] != "confirmed_consistent"  # 不确定≠机器一致≠通过
    assert it["uncertainties"]  # 不确定原因可见
    assert data["summary"]["pending_confirm"] >= 1


def test_invisible_asset_content_not_leaked(p2web):
    """默认拒绝：无权限标签的资产不出现在检查项里（仅计数）。"""
    from brflow.models.assets import Asset
    from brflow.models.enums import AssetOrigin

    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    store.insert_asset(Asset(asset_id="ast_blinded_b", kind="image",
                             rel_path="x.png", sha256="c" * 64, byte_size=8,
                             origin=AssetOrigin.SIMULATED,
                             access_labels=["board_only_x"]))
    store.insert_understanding(VisionUnderstanding(
        und_id="und_blinded_b", asset_id="ast_blinded_b", task_id=task_id,
        context_ref={"section_id": "s"}, description="（机密截图描述）",
        adapter="simulated", adapter_version="p1-sim-1"))
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    assert "ast_blinded_b" not in _items(data)
    assert data["hidden_assets"] >= 1
    assert "机密截图描述" not in json.dumps(data, ensure_ascii=False)


def test_logic_findings_report_dangling_order_condition(p2web):
    """Q07：程序疑点（悬空/顺序/条件差异）明确报告，不靠模型补写。

    库约束下的诚实种子：悬空 = 库内存在但不在本任务 scope 的对象引用
    （FK 禁止引用不存在的对象）；顺序 = 位置空洞 [1,3]（UNIQUE 禁止重复位
    置）；条件差异 = 两个流程引用同一步骤且携带不同条件。
    """
    from brflow.models.enums import ObjectType
    from brflow.models.objects import ObjectVersion
    from brflow.models.relations import FlowStepRef

    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    task = store.get_task(task_id)
    versions = task.scope["object_versions"]
    flows = sorted((task.scope or {}).get("relations") or {})  # 必须替换 scope 内流程
    flow_a, flow_b = flows[0], flows[1]
    common = sorted(versions)[2]
    store.insert_object(ObjectVersion(
        object_id="obj_offscope_b", version=1, otype=ObjectType.STEP,
        title="（虚构）scope 外步骤", body="", image_refs=[],
        source_refs=[], access_labels=["general"]), content_hash="0" * 64)
    store.replace_flow_relations(flow_a, versions[flow_a], [
        FlowStepRef(flow_object_id=flow_a, flow_version=versions[flow_a],
                    step_object_id=common, step_version=versions[common],
                    position=1, conditions={"env": "demo-a"}),
        FlowStepRef(flow_object_id=flow_a, flow_version=versions[flow_a],
                    step_object_id="obj_offscope_b", step_version=1,
                    position=3, conditions={}),
    ])
    store.replace_flow_relations(flow_b, versions[flow_b], [
        FlowStepRef(flow_object_id=flow_b, flow_version=versions[flow_b],
                    step_object_id=common, step_version=versions[common],
                    position=1, conditions={"env": "demo-b"}),
    ])
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    kinds = [f["kind"] for f in data["logic_findings"]]
    assert "dangling_step_ref" in kinds
    assert "order_suspicion" in kinds
    assert "condition_divergence" in kinds
    for f in data["logic_findings"]:
        assert f["kind_cn"] and f["detail"]  # 中文说明，不只有内部 kind


def test_logic_findings_hidden_when_subjects_not_visible(p2web):
    """OBS-B-005：疑点主体不可解析或不可见 → 默认拒绝呈现内容，仅计数。

    关闭条件：不可见流程/步骤与不可解析 finding 的标识与证据内容均不出现
    在响应中；可见疑点保持正常。
    """
    from brflow.models.enums import ObjectType
    from brflow.models.objects import ObjectVersion
    from brflow.models.relations import FlowStepRef

    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    task = store.get_task(task_id)
    flows = sorted((task.scope or {}).get("relations") or {})
    flow_a, flow_b = flows[0], flows[1]
    # ① MISSING_STEP 指向库中不存在的流程 → 主体不可解析 → 默认拒绝（含证据）
    store.insert_finding(Finding(
        finding_id="fnd_ghost_flow_b", task_id=task_id,
        kind=FindingKind.MISSING_STEP, severity=FindingSeverity.BLOCKING,
        subject_type="flow", subject_id="obj_ghost_flow_b",
        evidence={"missing_steps": ["（虚构）机密流程缺失步骤说明"]}))
    # ② 悬空引用但步骤对象无权限标签 → 悬空疑点隐藏（步骤标识不出）
    store.insert_object(ObjectVersion(
        object_id="obj_secret_step_b", version=1, otype=ObjectType.STEP,
        title="（虚构）受限步骤", body="", image_refs=[], source_refs=[],
        access_labels=["board_only_x"]), content_hash="0" * 64)
    versions = task.scope["object_versions"]
    store.replace_flow_relations(flow_a, versions[flow_a], [
        FlowStepRef(flow_object_id=flow_a, flow_version=versions[flow_a],
                    step_object_id="obj_secret_step_b", step_version=1,
                    position=1, conditions={})])
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    raw = json.dumps(data, ensure_ascii=False)
    kinds = [f["kind"] for f in data["logic_findings"]]
    assert "missing_step" not in kinds
    assert "dangling_step_ref" not in kinds
    assert "obj_ghost_flow_b" not in raw
    assert "obj_secret_step_b" not in raw
    assert "机密流程缺失步骤说明" not in raw
    assert data["hidden_logic_findings"] >= 2
    # 可见疑点保持正常：缺步骤 finding 指向可见流程 → 显示
    store.insert_finding(Finding(
        finding_id="fnd_visible_missing_b", task_id=task_id,
        kind=FindingKind.MISSING_STEP, severity=FindingSeverity.BLOCKING,
        subject_type="flow", subject_id=flow_b,
        evidence={"missing_steps": ["（虚构）可见流程缺失步骤提示"]}))
    data2 = client.get(f"/api/tasks/{task_id}/checks").json()
    visible = [f for f in data2["logic_findings"] if f["kind"] == "missing_step"]
    assert visible and flow_b in json.dumps(data2, ensure_ascii=False)
    assert data2["hidden_logic_findings"] >= 2  # 原隐藏项计数保持


def test_review_refuses_local_only_and_legacy_materials(p2web, monkeypatch):
    """OBS-B-003：复核外发资料边界——仅本机真实资料与未标明虚构性的旧资料
    在调用复核客户端**之前**拒绝（外发调用次数为零）；虚构资料可正常调用
    （对照见 test_review_run_with_fake_client_and_invalidation）。

    判定与 publish_gate 同源并按 AGENTS §13 收紧：authorized_real_local 拒绝
    （仅本机测试）；legacy/无 provenance（未标明虚构性）拒绝；仅 data_mode=
    fictional 放行。演示载荷不带 provenance → 拒绝，符合"内置演示不调用模型"。
    """
    client, store, settings, registry, app = p2web
    # ① 已授权本机真实资料 → 403，客户端零调用
    monkeypatch.setattr(settings, "allow_real_local_test", True)
    data = _build_manual_to_bytes()
    resp = client.post(
        "/api/uploads",
        files={"file": (name_default(), data,
                        "application/vnd.openxmlformats-officedocument."
                        "wordprocessingml.document")},
        data={"fictional": "false", "authorized_real": "true"})
    assert resp.status_code == 200, resp.text
    doc_id = resp.json()["doc_id"]
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    real_task = resp.json()["task_id"]
    client.post(f"/api/tasks/{real_task}/run")
    deadline = time.time() + 60
    while time.time() < deadline:
        info = client.get(f"/api/tasks/{real_task}").json()
        if info["status"] in ("pending_review", "failed"):
            assert info["status"] == "pending_review", info
            break
        time.sleep(0.1)
    else:
        raise AssertionError("真实资料任务未在 60s 内完成")
    fake = FakeReviewClient()
    app.state.p2_review_client = fake
    run = client.post(f"/api/tasks/{real_task}/review/run")
    assert run.status_code == 403, run.text
    assert fake.calls == 0  # 先于任何客户端调用拒绝——外发次数为零

    # ② 旧资料（payload 无 provenance，未标明虚构性）→ 403，零调用
    from brflow.models.documents import ImportedDocument

    store.insert_document(ImportedDocument(
        doc_id="doc_legacy_b", filename="旧资料（虚构演示）.json", format="json",
        parse_payload={"simulated": True, "sections": [], "images": []},
        payload_sha256="b" * 64, simulated=True, source_label="legacy-demo"))
    resp = client.post("/api/tasks", json={"doc_ids": ["doc_legacy_b"]})
    assert resp.status_code == 200, resp.text
    legacy_task = resp.json()["task_id"]
    run2 = client.post(f"/api/tasks/{legacy_task}/review/run")
    assert run2.status_code == 403, run2.text
    assert fake.calls == 0
    assert "虚构" in run2.json()["detail"]


# ---- 处置：记录、校验、修订失效 --------------------------------------------


def _disposition_url(task_id, asset_id):
    return f"/api/tasks/{task_id}/checks/asset/{asset_id}/disposition"


def test_disposition_records_binds_version_and_survives_reread(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    items = _items(client.get(f"/api/tasks/{task_id}/checks").json())
    target = next(iter(items))
    _inject_conflict(store, task_id, target)
    resp = client.post(_disposition_url(task_id, target),
                       json={"action": "keep_with_note",
                             "note": "（虚构演示）保留原文与图片并附警示"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["disposition"]["valid"] is True
    assert body["disposition"]["action"] == "keep_with_note"
    assert body["disposition"]["decided_by"] == settings.web_actor
    # 处置绑定具体对象版本
    assert body["disposition"]["basis_keys"]
    assert any(k.startswith("object:") for k in body["disposition"]["basis_keys"])
    # 重读仍在（持久化）
    it = _items(client.get(f"/api/tasks/{task_id}/checks").json())[target]
    assert it["disposition"] and it["disposition"]["valid"] is True
    assert it["disposition"]["note"] == "（虚构演示）保留原文与图片并附警示"


def test_disposition_invalid_after_object_edit(p2web):
    """Q06：编辑对象产生新版本 → 旧处置失效，状态不静默变绿。"""
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    result = client.get(f"/api/tasks/{task_id}/result").json()
    obj = next(o for o in result["objects"] if o["image_refs"])
    asset_id = obj["image_refs"][0]["asset_id"]
    _inject_conflict(store, task_id, asset_id)
    resp = client.post(_disposition_url(task_id, asset_id),
                       json={"action": "keep_with_note", "note": "（虚构）保留"})
    assert resp.status_code == 200, resp.text
    # 编辑该对象（现有整理 API，产生 v2）
    edit = client.patch(f"/api/tasks/{task_id}/objects/{obj['object_id']}",
                        json={"base_version": obj["version"],
                              "title": obj["title"],
                              "body": "（修订后正文）用户列表页操作说明（虚构）"})
    assert edit.status_code == 200, edit.text
    it = _items(client.get(f"/api/tasks/{task_id}/checks").json())[asset_id]
    assert it["status"] == "source_conflict"  # 状态不因处置/编辑洗白
    assert it["disposition"]["valid"] is False
    assert "失效" in it["disposition"]["invalid_reason"]


def test_disposition_rejects_disallowed_actions(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    items = _items(client.get(f"/api/tasks/{task_id}/checks").json())
    consistent = next(iter(items))
    # 注入带观察证据的理解（描述+OCR）→ 机器提示一致（仍无处置入口，
    # 人工确认走正式审核；OBS-B-004 后空观察不再产生机器一致项）
    store.insert_understanding(VisionUnderstanding(
        und_id="und_obs_b", asset_id=consistent, task_id=task_id,
        context_ref={"section_id": "sec_x", "uncertainties": []},
        description="（虚构）截图显示模板下载页", ocr_text="模板下载（虚构）",
        adapter="simulated", adapter_version="p1-sim-1"))
    resp = client.post(_disposition_url(task_id, consistent),
                       json={"action": "keep_with_note", "note": "x"})
    assert resp.status_code in (400, 409)
    assert "处置入口" in resp.json()["detail"]

    # 不确定项不得 recheck（该状态允许修订重检/留待人工/保留备注，不含裸重查）
    store.insert_understanding(VisionUnderstanding(
        und_id="und_blurry2", asset_id=consistent, task_id=task_id,
        context_ref={"section_id": None, "uncertainties": ["（虚构）模糊"]},
        description="", adapter="simulated", adapter_version="p1-sim-1"))
    resp2 = client.post(_disposition_url(task_id, consistent),
                        json={"action": "recheck", "note": "x"})
    assert resp2.status_code in (400, 409)
    assert "不允许" in resp2.json()["detail"]

    resp3 = client.post(_disposition_url(task_id, "ast_never_exists"),
                        json={"action": "pending_manual", "note": ""})
    assert resp3.status_code in (400, 404)
    assert "未找到" in resp3.json()["detail"]


def test_no_batch_clear_endpoint_exists(p2web):
    """Q09：不存在一键批量清零问题赶发布的入口。"""
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    assert client.post(f"/api/tasks/{task_id}/checks/dispositions/clear-all").status_code >= 400
    assert client.post(f"/api/tasks/{task_id}/checks/dispositions/batch-resolve",
                       json={"action": "keep_with_note"}).status_code >= 400


# ---- 可选轻量 review：默认关、失败≠通过、版本绑定 --------------------------


def test_review_disabled_by_default_no_calls(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    data = client.get(f"/api/tasks/{task_id}/review").json()
    assert data["enabled"] is False
    before = len(store.list_adapter_calls(task_id))  # 管线自身调用数（基线）
    run = client.post(f"/api/tasks/{task_id}/review/run")
    assert run.status_code == 200
    assert run.json()["enabled"] is False
    assert len(store.list_adapter_calls(task_id)) == before  # 无新增外部调用


def test_review_run_with_fake_client_and_invalidation(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    app.state.p2_review_client = FakeReviewClient()
    app.state.p2_review_model = "（测试）显式声明的复核模型"  # OBS-B-009：显式声明
    run = client.post(f"/api/tasks/{task_id}/review/run")
    assert run.status_code == 200, run.text
    report = run.json()
    assert report["enabled"] is True
    assert report["status"] == "completed"
    assert report["suggestions"]
    assert "未重新查看图片" in report["note"]
    assert report["binding"]  # 绑定对象版本+哈希
    assert all("version" in v and "content_sha256" in v
               for v in report["binding"].values())
    # 持久化重读
    again = client.get(f"/api/tasks/{task_id}/review").json()
    assert again["report"]["status"] == "completed"
    assert again["stale"] is False
    # 编辑对象 → 报告按版本绑定失效
    result = client.get(f"/api/tasks/{task_id}/result").json()
    obj = result["objects"][0]
    edit = client.patch(f"/api/tasks/{task_id}/objects/{obj['object_id']}",
                        json={"base_version": obj["version"],
                              "title": obj["title"], "body": "（修订后）正文（虚构）"})
    assert edit.status_code == 200, edit.text
    stale = client.get(f"/api/tasks/{task_id}/review").json()
    assert stale["stale"] is True
    assert stale["stale_reason"]


def test_review_run_requires_explicit_model_identifier(p2web):
    """OBS-B-009：注入客户端但服务端与客户端均未声明模型 → 拒绝且调用为零。"""
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    fake = FakeReviewClient()  # 未声明 model_identifier
    app.state.p2_review_client = fake
    if hasattr(app.state, "p2_review_model"):
        del app.state.p2_review_model
    run = client.post(f"/api/tasks/{task_id}/review/run")
    assert run.status_code in (400, 409), run.text
    assert "模型标识" in run.json()["detail"]
    assert fake.calls == 0  # 拒绝发生在任何客户端调用之前（外发次数为零）


def test_review_run_uses_declared_model_identifier(p2web):
    """显式声明生效：服务端声明优先，客户端声明兜底；声明后正常执行。"""
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    fake = FakeReviewClient(model_identifier="declared-model-b")
    app.state.p2_review_client = fake
    app.state.p2_review_model = "explicit-model-b"
    report = client.post(f"/api/tasks/{task_id}/review/run").json()
    assert report["status"] == "completed"
    assert report["model_identifier"] == "explicit-model-b"  # 服务端显式优先
    del app.state.p2_review_model
    report2 = client.post(f"/api/tasks/{task_id}/review/run").json()
    assert report2["model_identifier"] == "declared-model-b"  # 客户端声明兜底


def test_review_client_failure_is_failed_not_pass(p2web):
    client, store, settings, registry, app = p2web
    task_id, _ = _pending_task(client, store)
    app.state.p2_review_client = FailingReviewClient("review 模型 404")
    app.state.p2_review_model = "（测试）显式声明的复核模型"  # OBS-B-009：先过模型声明关
    run = client.post(f"/api/tasks/{task_id}/review/run")
    assert run.status_code == 200
    report = run.json()
    assert report["status"] == "failed"
    assert "404" in report["error"]
    assert report["suggestions"] == []
    again = client.get(f"/api/tasks/{task_id}/review").json()
    assert again["report"]["status"] == "failed"
    assert again["report"].get("passed") is not True


# ---- OBS-M-022 定向复核：来源章节摘录可见性 + MISSING_STEP 逐参与资源 -------
# 测试三级标注（诚实证据链，不混称）：
# - 【纯函数】无管线/无 HTTP，直接验证路由模块的章节可见性纯函数；
# - 【人工种子】按 participant_labels 契约允许的行形态（source 主体多项参与
#   标签）直接落库 Finding 行，验证消费端语义——该形态经真实管线核验（见
#   test_real_pipeline_missing_step_producer_shape_stays_denied）现行不产出，
#   属契约符合性/防御覆盖，不冒充端到端缺陷复现；
# - 【真实管线】虚构演示载荷（JSON 演示导入，simulated=true 门禁）经真实任务
#   执行链复现的行为，不含人工种子 finding。


def _restricted_section_bundle(tmp_path: Path) -> Path:
    """【真实管线】夹具：公开资产（general）+ 含受限来源章节（仅被 board_only
    对象引用）的虚构演示载荷（JSON + assets/ 同目录打包）。经 register_document
    登记——与生产演示端点同一入口，simulated=true 门禁在载荷内。"""
    import shutil

    assets_dir = tmp_path / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    demo_assets = ROOT / "examples" / "demo" / "assets"
    # 两个资产内容必须不同：同字节资产登记会按内容哈希去重为同一 asset_id
    shutil.copyfile(demo_assets / "s1_login.svg", assets_dir / "img_pub.svg")
    shutil.copyfile(demo_assets / "s2_query.svg", assets_dir / "img_board.svg")
    payload = {
        "simulated": True,
        "document": {"filename": "虚构演示-受限章节.json", "format": "json"},
        "sections": [
            {"id": "sec_pub",
             "text": "（虚构）公开章节原文：登录系统操作说明。"},
            {"id": "sec_board",
             "text": "（虚构·受限）仅董事会可见的机密原文 BOARD-ONLY-SECRET。"},
        ],
        "images": [
            {"asset_ref": "img_pub.svg", "ocr_text": "登录系统",
             "section_id": "sec_pub",
             "vision_description": "公开页面截图（虚构演示）",
             "access_labels": ["general"],
             "source_locator": {"type": "demo_section",
                                "document_id": "doc_demo_pub",
                                "section_id": "sec_pub", "paragraph_index": 1}},
            {"asset_ref": "img_board.svg", "ocr_text": "（虚构）受限截图",
             "section_id": "sec_board",
             "vision_description": "受限章节页面截图（虚构演示）",
             "access_labels": ["general"],
             "source_locator": {"type": "demo_section",
                                "document_id": "doc_demo_board",
                                "section_id": "sec_board", "paragraph_index": 2}},
        ],
        "proposed_objects": [
            {"otype": "step", "key": "S1", "title": "公开步骤（虚构）",
             "body": "打开公开页面并登录（虚构演示步骤）。",
             "image_refs": ["img_pub.svg"], "applicability": {},
             "access_labels": ["general"],
             "source": {"section_id": "sec_pub", "locator": {"section": "sec_pub"}}},
            {"otype": "step", "key": "S2", "title": "受限步骤（虚构）",
             "body": "（虚构·受限）机密操作说明 BOARD-ONLY-SECRET。",
             "image_refs": ["img_board.svg"], "applicability": {},
             "access_labels": ["board_only"],
             "source": {"section_id": "sec_board", "locator": {"section": "sec_board"}}},
        ],
    }
    p = tmp_path / "虚构演示-受限章节.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _run_task_to_pending(client, task_id: str) -> None:
    deadline = time.time() + 60
    while time.time() < deadline:
        info = client.get(f"/api/tasks/{task_id}").json()
        if info["status"] in ("pending_review", "failed"):
            assert info["status"] == "pending_review", info
            return
        time.sleep(0.1)
    raise AssertionError("任务未在 60s 内完成")


def test_section_refs_visibility_rule_pure_default_deny():
    """【纯函数】OBS-M-022：章节可见性规则与主 result（OBS-M-012）同口径——
    无引用对象、标签缺失/畸形、任一引用对象不可见 → 不可见（默认拒绝）。"""
    from brflow.models.actor import ActorContext
    from brflow.models.enums import Role
    from brflow.web.p2_checks_routes import _section_refs_visible

    alice = ActorContext(user_id="alice", roles=[Role.ADMIN],
                         allowed_labels=["general", "blinded_sim"])
    assert _section_refs_visible({}, "sec_x", alice) is False            # 无引用
    assert _section_refs_visible(
        {"sec_x": [["general"]]}, "sec_x", alice) is True
    assert _section_refs_visible(
        {"sec_x": [["general"], ["board_only"]]}, "sec_x", alice) is False
    assert _section_refs_visible(
        {"sec_x": [["board_only"], ["general"]]}, "sec_x", alice) is False
    assert _section_refs_visible({"sec_x": [None]}, "sec_x", alice) is False
    assert _section_refs_visible({"sec_x": [[]]}, "sec_x", alice) is False
    assert _section_refs_visible(
        {"sec_x": ["general"]}, "sec_x", alice) is False  # 畸形（项非列表）
    assert _section_refs_visible(
        {"sec_y": [["general"]]}, "sec_x", alice) is False  # 章节无引用


def _seed_missing_step(store, task_id: str, doc_id: str, labels, marker: str):
    store.insert_finding(Finding(
        finding_id=f"fnd_obsm022_{marker[:12]}", task_id=task_id,
        kind=FindingKind.MISSING_STEP, severity=FindingSeverity.BLOCKING,
        subject_type="source", subject_id=doc_id,
        evidence={"missing_steps": [f"（虚构）缺步骤提示 {marker}"]},
        subject_labels=labels))


def test_missing_step_any_invisible_participant_hidden(p2web):
    """【人工种子】OBS-M-022：MISSING_STEP 的 source 主体多项参与标签（契约
    允许形态）——任一参与资源不可见 → 整条默认拒绝（旧实现只查第一项会泄漏）。"""
    client, store, settings, registry, app = p2web
    task_id, doc_id = _pending_task(client, store)
    _seed_missing_step(store, task_id, doc_id,
                       labels=[["general"], ["board_only"]],
                       marker="BOARD-ONLY-SECRET-MARKER")
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    kinds = [f["kind"] for f in data["logic_findings"]]
    assert "missing_step" not in kinds, "任一参与资源不可见必须整条隐藏"
    assert data["hidden_logic_findings"] >= 1
    assert "BOARD-ONLY-SECRET-MARKER" not in json.dumps(data, ensure_ascii=False)


def test_missing_step_all_participants_visible_shown(p2web):
    """【人工种子】OBS-M-022：全部参与资源可见 → 照常呈现（防过度隐藏）。"""
    client, store, settings, registry, app = p2web
    task_id, doc_id = _pending_task(client, store)
    _seed_missing_step(store, task_id, doc_id,
                       labels=[["general"], ["blinded_sim"]],
                       marker="VISIBLE-MARKER-OK")
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    kinds = [f["kind"] for f in data["logic_findings"]]
    assert "missing_step" in kinds
    assert "VISIBLE-MARKER-OK" in json.dumps(data, ensure_ascii=False)
    assert data["hidden_logic_findings"] == 0


def test_missing_step_first_participant_invisible_still_hidden(p2web):
    """【人工种子】OBS-M-022：首项不可见（旧实现也会拒绝的方向，保留为守卫）。"""
    client, store, settings, registry, app = p2web
    task_id, doc_id = _pending_task(client, store)
    _seed_missing_step(store, task_id, doc_id,
                       labels=[["board_only"], ["general"]],
                       marker="FIRST-HIDDEN-MARKER")
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    assert "missing_step" not in [f["kind"] for f in data["logic_findings"]]
    assert data["hidden_logic_findings"] >= 1


def test_real_pipeline_restricted_section_excerpt_not_leaked(p2web, tmp_path):
    """【真实管线】OBS-M-022：公开资产所在章节含受限来源文本时，checks 摘录
    不得凭资产可见性旁路带出整节原文；与主 result（OBS-M-012）同口径，并如实
    标注摘录隐藏。生产者：虚构演示载荷经 register_document 登记（与生产演示
    端点 /api/demo/task 同一登记函数，simulated=true 门禁在载荷内；JSON 资产
    引用须与载荷同目录，故不经 /api/uploads 临时副本），任务创建与执行走 HTTP
    真实链路。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    payload_path = _restricted_section_bundle(tmp_path)
    doc_id = register_document(store, settings, payload_path)
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)

    bindings = store.get_document(doc_id).parse_payload["asset_bindings"]
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    items = _items(data)
    board = items[bindings["img_board.svg"]]
    assert board["caption_or_body_excerpt"] == "", "受限章节摘录不得出现在检查项"
    assert board.get("excerpt_hidden") is True, "摘录隐藏必须如实标注（不冒充文档无原文）"
    # OBS-M-022 补强：受限项不得回填任何来源定位（理解记录 locator 也不得出响应）
    assert board["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"受限项来源定位必须清空：{board['source']}"
    assert "BOARD-ONLY-SECRET" not in json.dumps(data, ensure_ascii=False)
    assert "sec_board" not in json.dumps(data, ensure_ascii=False), \
        "受限章节定位（含 section_id）不得出现在检查响应任何位置"
    pub = items[bindings["img_pub.svg"]]
    assert "（虚构）公开章节原文" in pub["caption_or_body_excerpt"], "公共章节摘录不受影响"
    assert not pub.get("excerpt_hidden")
    # 公开项定位保留（对照）：document/section/locator 均可定位
    assert pub["source"]["document_id"] == doc_id
    assert pub["source"]["section_id"] == "sec_pub"
    assert pub["source"]["locator"].get("section_id") == "sec_pub"
    # 同口径交叉验证：主 result 路由（OBS-M-012 已修）对该操作者同样隐藏受限章节
    result = client.get(f"/api/tasks/{task_id}/result").json()
    sec_texts = json.dumps(result["documents"][0]["sections"], ensure_ascii=False)
    assert "BOARD-ONLY-SECRET" not in sec_texts
    assert "（虚构）公开章节原文" in sec_texts


def test_real_pipeline_restricted_item_disposition_response_clears_locator(p2web, tmp_path):
    """【真实管线】OBS-M-022 补强（处置响应）：受限项处置响应同样清空来源定位，
    公开项处置响应保留定位（对照）。【人工种子】仅用于状态可达性——注入带
    不确定的理解使两项进入 pending_confirm（定位数据本身来自真实管线产物）。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    payload_path = _restricted_section_bundle(tmp_path)
    doc_id = register_document(store, settings, payload_path)
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)
    bindings = store.get_document(doc_id).parse_payload["asset_bindings"]
    board_aid, pub_aid = bindings["img_board.svg"], bindings["img_pub.svg"]
    # 注入带不确定的理解（last-wins 覆盖真实管线理解）→ 两项进入可处置状态；
    # locator 与真实管线产物同形（SimulatedVision 透传载荷图片 source_locator）。
    for aid, sec, desc in ((board_aid, "sec_board", "受限章节截图"),
                           (pub_aid, "sec_pub", "公开页面截图")):
        store.insert_understanding(VisionUnderstanding(
            und_id=f"und_obsm022_{aid[-8:]}", asset_id=aid, task_id=task_id,
            source_locator={"type": "demo_section",
                            "document_id": f"doc_demo_{'board' if sec == 'sec_board' else 'pub'}",
                            "section_id": sec, "paragraph_index": 2},
            context_ref={"section_id": sec, "uncertainties": ["（虚构）模糊"]},
            description=f"（虚构）{desc}", ocr_text="（虚构）截图",
            adapter="simulated", adapter_version="p1-sim-1"))
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    items = _items(data)
    assert items[board_aid]["status"] == "pending_confirm"
    assert items[pub_aid]["status"] == "pending_confirm"
    # 受限项处置响应：来源定位清空
    r1 = client.post(_disposition_url(task_id, board_aid),
                     json={"action": "keep_with_note", "note": "（虚构）保留备注"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"受限项处置响应定位必须清空：{r1.json()['source']}"
    # 公开项处置响应（对照）：定位保留可定位
    r2 = client.post(_disposition_url(task_id, pub_aid),
                     json={"action": "keep_with_note", "note": "（虚构）公开保留"})
    assert r2.status_code == 200, r2.text
    pub_json = r2.json()
    assert pub_json["source"]["section_id"] == "sec_pub"
    assert pub_json["source"]["locator"].get("section_id") == "sec_pub"


def _same_bytes_reuse_bundle(tmp_path: Path, first_board: bool, second_board: bool) -> Path:
    """【真实管线】夹具（OBS-M-022 补充回归）：两个图片引用指向**完全相同字节**
    （登记按内容哈希去重为同一 asset_id），分属两个章节；章节可各自为公开或
    受限（受限章节仅被 board_only 对象引用），载荷图片顺序固定 [r1, r2]，
    先后受限由参数控制。经 register_document 登记——与生产演示端点同一入口，
    simulated=true 门禁在载荷内。"""
    import shutil

    assets_dir = tmp_path / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    demo_assets = ROOT / "examples" / "demo" / "assets"
    for ref in ("img_r1.svg", "img_r2.svg"):
        shutil.copyfile(demo_assets / "s1_login.svg", assets_dir / ref)  # 同字节
    sections, images, objects = [], [], []
    for i, board in ((1, first_board), (2, second_board)):
        sec_id = f"sec_r{i}"
        text = (f"（虚构·受限）跨章节复用受限原文{i} BOARD-REUSE-SECRET。"
                if board else f"（虚构）公开复用章节原文{i}：登录系统操作说明。")
        ref = f"img_r{i}.svg"
        sections.append({"id": sec_id, "text": text})
        images.append({"asset_ref": ref, "ocr_text": f"（虚构）截图{i}",
                       "section_id": sec_id,
                       "vision_description": f"章节{i}页面截图（虚构演示）",
                       "access_labels": ["general"],
                       "source_locator": {"type": "demo_section",
                                          "document_id": f"doc_demo_r{i}",
                                          "section_id": sec_id, "paragraph_index": i}})
        objects.append({"otype": "step", "key": f"S{i}", "title": f"复用步骤{i}（虚构）",
                        "body": text, "image_refs": [ref], "applicability": {},
                        "access_labels": ["board_only"] if board else ["general"],
                        "source": {"section_id": sec_id,
                                   "locator": {"section": sec_id}}})
    payload = {"simulated": True,
               "document": {"filename": "虚构演示-同字节复用.json", "format": "json"},
               "sections": sections, "images": images, "proposed_objects": objects}
    p = tmp_path / "虚构演示-同字节复用.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.mark.parametrize("first_board,second_board", [(False, True), (True, False)],
                         ids=["pub_first", "board_first"])
def test_real_pipeline_same_bytes_cross_section_reuse_hidden(
        p2web, tmp_path, first_board, second_board):
    """【真实管线】OBS-M-022 补充回归（同字节图片跨章节复用，沿用原编号）：
    两个引用同字节 → 经实际登记入口归并为同一 asset_id（先断言，防夹具退化
    为两图）；一个引用在公开章节、一个在受限章节。逐引用判定章节权限后再按
    asset 归并——任一来源引用受限或无法判定 → 整项来源保守隐藏（摘录与
    source 块清空、excerpt_hidden=true），无 first/last-wins 顺序绕过；
    两种顺序均覆盖 GET checks 与处置响应。【人工种子】仅注入带不确定的理解
    以推进到可处置状态（定位形态与真实产物同形；图片登记与管线走真实入口）。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    payload_path = _same_bytes_reuse_bundle(tmp_path, first_board, second_board)
    doc_id = register_document(store, settings, payload_path)
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)
    bindings = store.get_document(doc_id).parse_payload["asset_bindings"]
    # ① 夹具前提（真实登记入口）：同字节去重 → 两个引用同一 asset_id
    assert bindings["img_r1.svg"] == bindings["img_r2.svg"], \
        f"同字节引用必须归并为同一资产（防夹具退化为两图）：{bindings}"
    aid = bindings["img_r1.svg"]
    restricted_i = 1 if first_board else 2
    # --- ② GET checks：受限摘录与定位标记不出现在响应任何位置 ---
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    item = _items(data)[aid]
    assert item["caption_or_body_excerpt"] == "", \
        f"复用受限章节的资产摘录必须保守隐藏：{item['caption_or_body_excerpt']!r}"
    assert item.get("excerpt_hidden") is True
    assert item["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"任一来源引用受限 → 整项 source 清空（无顺序绕过）：{item['source']}"
    blob = json.dumps(data, ensure_ascii=False)
    assert "BOARD-REUSE-SECRET" not in blob
    assert f"sec_r{restricted_i}" not in blob and f"doc_demo_r{restricted_i}" not in blob, \
        "受限引用定位标记不得出现在响应任何位置"
    # --- ③ 处置响应（人工种子：注入带不确定的理解 → pending_confirm）---
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_reuse_{aid[-8:]}", asset_id=aid, task_id=task_id,
        source_locator={"type": "demo_section",
                        "document_id": f"doc_demo_r{restricted_i}",
                        "section_id": f"sec_r{restricted_i}",
                        "paragraph_index": restricted_i},
        context_ref={"section_id": f"sec_r{restricted_i}",
                     "uncertainties": ["（虚构）模糊"]},
        description="（虚构）复用截图", ocr_text="（虚构）截图",
        adapter="simulated", adapter_version="p1-sim-1"))
    data2 = client.get(f"/api/tasks/{task_id}/checks").json()
    assert _items(data2)[aid]["status"] == "pending_confirm"
    r = client.post(_disposition_url(task_id, aid),
                    json={"action": "keep_with_note", "note": "（虚构）保留备注"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["caption_or_body_excerpt"] == "", "处置响应同样不得携带受限摘录"
    assert j["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"处置响应 source 必须清空：{j['source']}"
    assert j.get("excerpt_hidden") is True
    assert "BOARD-REUSE-SECRET" not in r.text
    assert f"sec_r{restricted_i}" not in r.text
    # ④ 处置有效性与审核状态语义符合现有契约：处置绑定处置时的检查状态
    #    （pending_confirm，契约字段语义）、依据哈希落库可复核，复查（re-GET）
    #    有效性按当前证据重算一致，检查状态不因处置洗白
    assert j["disposition"]["status"] == "pending_confirm"
    assert j["disposition"]["valid"] is True
    assert j["disposition"]["basis_keys"], "处置必须绑定依据哈希"
    it = _items(client.get(f"/api/tasks/{task_id}/checks").json())[aid]
    assert it["status"] == "pending_confirm" and it["disposition"]["valid"] is True


def test_real_pipeline_public_reuse_keeps_excerpt_and_locator(p2web, tmp_path):
    """【真实管线】纯公开复用对照：两引用同字节、两章节均公开（general 对象
    引用）→ 去重归并同一资产后摘录与定位正常保留，处置响应同样保留。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    payload_path = _same_bytes_reuse_bundle(tmp_path, first_board=False, second_board=False)
    doc_id = register_document(store, settings, payload_path)
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)
    bindings = store.get_document(doc_id).parse_payload["asset_bindings"]
    assert bindings["img_r1.svg"] == bindings["img_r2.svg"], \
        f"对照夹具同样必须归并为同一资产：{bindings}"
    aid = bindings["img_r1.svg"]
    item = _items(client.get(f"/api/tasks/{task_id}/checks").json())[aid]
    assert "公开复用章节原文" in item["caption_or_body_excerpt"], "全部来源引用可见 → 摘录正常"
    assert not item.get("excerpt_hidden")
    assert item["source"]["document_id"] == doc_id
    assert item["source"]["section_id"] == "sec_r1", "首个可见引用作为对照来源"
    locator_sec = item["source"]["locator"].get("section_id")
    assert locator_sec in ("sec_r1", "sec_r2"), f"定位保留：{item['source']['locator']}"
    # 处置对照（人工种子用途同上）：摘录与定位在处置响应保留
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_reusepub_{aid[-8:]}", asset_id=aid, task_id=task_id,
        source_locator={"type": "demo_section", "document_id": "doc_demo_r2",
                        "section_id": "sec_r2", "paragraph_index": 2},
        context_ref={"section_id": "sec_r2", "uncertainties": ["（虚构）模糊"]},
        description="（虚构）公开复用截图", ocr_text="（虚构）截图",
        adapter="simulated", adapter_version="p1-sim-1"))
    r = client.post(_disposition_url(task_id, aid),
                    json={"action": "keep_with_note", "note": "（虚构）公开保留"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert "公开复用章节原文" in j["caption_or_body_excerpt"]
    assert not j.get("excerpt_hidden")
    assert j["source"]["document_id"] == doc_id
    assert j["source"]["locator"].get("section_id") in ("sec_r1", "sec_r2")
    assert j["disposition"]["valid"] is True


def _cross_doc_reuse_bundles(tmp_path: Path, doc1_board: bool,
                             doc2_board: bool) -> tuple[Path, Path]:
    """【真实管线】夹具（OBS-M-022 补充②）：两个**来源文档**共用完全相同字节
    的图片（登记按内容哈希全局去重为同一 asset_id）；各文档来源章节可独立为
    公开或受限（受限章节仅被 board_only 对象独占引用，文本含 BOARD-XDOC-SECRET）。
    返回 (文档1载荷, 文档2载荷)；任务内文档顺序固定 [文档1, 文档2]。"""
    import shutil

    demo_assets = ROOT / "examples" / "demo" / "assets"

    def _bundle(doc_key: str, board: bool) -> Path:
        text = (f"（虚构·受限）跨文档复用受限原文 BOARD-XDOC-SECRET。"
                if board else f"（虚构）公开文档章节原文：登录系统操作说明。")
        sec_id = f"sec_{doc_key}"
        # 两载荷同处 tmp_path，登记入口按 <JSON 同目录>/assets/<ref> 取件：
        # 共用同一 assets/img_x.svg（同字节 → 全局去重为同一 asset_id）
        (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(demo_assets / "s1_login.svg", tmp_path / "assets" / "img_x.svg")
        payload = {"simulated": True,
                   "document": {"filename": f"虚构演示-跨文档-{doc_key}.json",
                                "format": "json"},
                   "sections": [{"id": sec_id, "text": text}],
                   "images": [{"asset_ref": "img_x.svg",
                               "ocr_text": f"（虚构）截图{doc_key}",
                               "section_id": sec_id,
                               "vision_description": f"文档{doc_key}页面截图（虚构演示）",
                               "access_labels": ["general"],
                               "source_locator": {"type": "demo_section",
                                                  "document_id": f"doc_demo_{doc_key}",
                                                  "section_id": sec_id,
                                                  "paragraph_index": 1}}],
                   "proposed_objects": [
                       {"otype": "step", "key": f"S_{doc_key}",
                        "title": f"跨文档复用步骤{doc_key}（虚构）",
                        "body": text, "image_refs": ["img_x.svg"],
                        "applicability": {},
                        "access_labels": ["board_only"] if board else ["general"],
                        "source": {"section_id": sec_id,
                                   "locator": {"section": sec_id}}}]}
        p = tmp_path / f"虚构演示-跨文档-{doc_key}.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    return _bundle("d1", doc1_board), _bundle("d2", doc2_board)


@pytest.mark.parametrize("restricted_first", [False, True], ids=["pub_first", "board_first"])
def test_real_pipeline_cross_document_reuse_hidden(p2web, tmp_path, restricted_first):
    """【真实管线】OBS-M-022 补充②（跨文档归并缺口）：两个来源文档共用同一
    asset_id（全局内容去重），一个公开一个受限。"任一来源引用受限或无法判定
    → 整项保守隐藏"必须在**任务全部文档范围**成立——混合项 excerpt_hidden=true
    且无摘录、source 清空，受限摘录与定位标记不出，与任务内文档顺序无关；
    GET 与处置响应均覆盖。【人工种子】仅注入带不确定的理解以推进到可处置
    状态（定位形态与真实产物同形；图片登记与管线走真实入口）。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    d1_path, d2_path = _cross_doc_reuse_bundles(tmp_path,
                                                doc1_board=restricted_first,
                                                doc2_board=not restricted_first)
    d1_id = register_document(store, settings, d1_path)
    d2_id = register_document(store, settings, d2_path)
    # ① 夹具前提（真实登记入口，跨文档）：同字节全局去重 → 两文档同一 asset_id
    d1_aid = store.get_document(d1_id).parse_payload["asset_bindings"]["img_x.svg"]
    d2_aid = store.get_document(d2_id).parse_payload["asset_bindings"]["img_x.svg"]
    assert d1_aid == d2_aid, f"同字节必须跨文档归并为同一资产：{d1_aid} / {d2_aid}"
    aid = d1_aid
    restricted_key = "d1" if restricted_first else "d2"
    # 任务内文档顺序固定 [d1, d2]，受限角色互换覆盖两种顺序
    resp = client.post("/api/tasks", json={"doc_ids": [d1_id, d2_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)
    # --- ② GET checks：混合项整项隐藏，与文档顺序无关 ---
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    item = _items(data)[aid]
    assert item["caption_or_body_excerpt"] == "", \
        (f"任一文档来源受限 → 整项摘录隐藏（须跨文档成立，无公开引用"
         f"重新填入/残留缺口）：{item['caption_or_body_excerpt']!r}")
    assert item.get("excerpt_hidden") is True
    assert item["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"混合项 source 必须清空：{item['source']}"
    blob = json.dumps(data, ensure_ascii=False)
    assert "BOARD-XDOC-SECRET" not in blob
    assert f"sec_{restricted_key}" not in blob and f"doc_demo_{restricted_key}" not in blob, \
        "受限文档定位标记不得出现在响应任何位置"
    # --- ③ 处置响应（人工种子：注入带不确定的理解 → pending_confirm）---
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_xdoc_{aid[-8:]}", asset_id=aid, task_id=task_id,
        source_locator={"type": "demo_section",
                        "document_id": f"doc_demo_{restricted_key}",
                        "section_id": f"sec_{restricted_key}", "paragraph_index": 1},
        context_ref={"section_id": f"sec_{restricted_key}",
                     "uncertainties": ["（虚构）模糊"]},
        description="（虚构）跨文档复用截图", ocr_text="（虚构）截图",
        adapter="simulated", adapter_version="p1-sim-1"))
    data2 = client.get(f"/api/tasks/{task_id}/checks").json()
    assert _items(data2)[aid]["status"] == "pending_confirm"
    r = client.post(_disposition_url(task_id, aid),
                    json={"action": "keep_with_note", "note": "（虚构）保留备注"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["caption_or_body_excerpt"] == "", "处置响应同样不得携带受限文档摘录"
    assert j["source"] == {"document_id": "", "section_id": "", "locator": {}}, \
        f"处置响应 source 必须清空：{j['source']}"
    assert j.get("excerpt_hidden") is True
    assert "BOARD-XDOC-SECRET" not in r.text
    assert f"sec_{restricted_key}" not in r.text
    # ④ 处置契约：绑定处置时检查状态、依据哈希落库、re-GET 有效性重算一致
    assert j["disposition"]["status"] == "pending_confirm"
    assert j["disposition"]["valid"] is True
    assert j["disposition"]["basis_keys"]
    it = _items(client.get(f"/api/tasks/{task_id}/checks").json())[aid]
    assert it["status"] == "pending_confirm" and it["disposition"]["valid"] is True


def test_real_pipeline_cross_document_public_reuse_normal(p2web, tmp_path):
    """【真实管线】纯公开跨文档对照：两个公开文档共用同一 asset_id → 摘录与
    定位正常（对照取首个可见引用，任务文档顺序 d1 在前）；处置响应同样保留。"""
    from brflow.pipeline.ingest import register_document

    client, store, settings, registry, app = p2web
    d1_path, d2_path = _cross_doc_reuse_bundles(tmp_path, doc1_board=False, doc2_board=False)
    d1_id = register_document(store, settings, d1_path)
    d2_id = register_document(store, settings, d2_path)
    d1_aid = store.get_document(d1_id).parse_payload["asset_bindings"]["img_x.svg"]
    d2_aid = store.get_document(d2_id).parse_payload["asset_bindings"]["img_x.svg"]
    assert d1_aid == d2_aid, f"对照夹具同样必须跨文档归并为同一资产：{d1_aid} / {d2_aid}"
    aid = d1_aid
    resp = client.post("/api/tasks", json={"doc_ids": [d1_id, d2_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    client.post(f"/api/tasks/{task_id}/run")
    _run_task_to_pending(client, task_id)
    item = _items(client.get(f"/api/tasks/{task_id}/checks").json())[aid]
    assert "公开文档章节原文" in item["caption_or_body_excerpt"], "全部来源文档可见 → 摘录正常"
    assert not item.get("excerpt_hidden")
    assert item["source"]["document_id"] == d1_id, "对照来源取首个可见引用（d1）"
    assert item["source"]["locator"].get("section_id") in ("sec_d1", "sec_d2")
    # 处置对照（人工种子用途同上）：摘录与定位在处置响应保留
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_xdocpub_{aid[-8:]}", asset_id=aid, task_id=task_id,
        source_locator={"type": "demo_section", "document_id": "doc_demo_d2",
                        "section_id": "sec_d2", "paragraph_index": 1},
        context_ref={"section_id": "sec_d2", "uncertainties": ["（虚构）模糊"]},
        description="（虚构）跨文档公开截图", ocr_text="（虚构）截图",
        adapter="simulated", adapter_version="p1-sim-1"))
    r = client.post(_disposition_url(task_id, aid),
                    json={"action": "keep_with_note", "note": "（虚构）公开保留"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert "公开文档章节原文" in j["caption_or_body_excerpt"]
    assert not j.get("excerpt_hidden")
    assert j["source"]["document_id"] == d1_id
    assert j["source"]["locator"].get("section_id") in ("sec_d1", "sec_d2")
    assert j["disposition"]["valid"] is True


def test_real_pipeline_missing_step_producer_shape_stays_denied(p2web, tmp_path):
    """【真实管线】OBS-M-022 生产者形态核验：批次流程 key 跨批重名 →
    MISSING_STEP 回退 source 主体，且聚合 missing_step 异常不带 batch_id →
    参与来源不可解析（subject_labels=None）→ 消费端默认拒绝。钉住现行生产者
    形态：今日真实管线不可达"多项标签部分可见"的 missing_step 行（labels[0]
    缺口属契约符合性修复而非现行泄漏）；若未来生产者开始携带多项参与标签，
    种子测试保证消费端仍逐项判定。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task
    from brflow.storage import ids
    from tests.unit.test_p2_m_runner_batch import (  # M 的批次测试夹具（只读复用）
        FakeBatchText, _draft, _own_keys)

    client, store, settings, registry, app = p2web
    labels_plan = ["general", "board_only"] + ["general"] * 8
    objs = []
    for i, lab in enumerate(labels_plan, start=1):
        body = f"（虚构演示）章节{i}正文内容句。" * 46  # ~644 字符 → 单块（<1500）
        objs.append({
            "otype": "section", "key": f"C{i}", "title": f"（虚构）章节{i}",
            "body": body, "image_refs": [], "applicability": {},
            "access_labels": [lab],
            "source": {"section_id": f"sec_{i}",
                       "locator": {"paragraph_index": i}}})
    payload = {
        "simulated": True,
        "document": {"filename": "虚构演示-长文.json", "format": "json"},
        "sections": [{"id": f"sec_{i}", "text": f"（虚构演示）章节{i}。" * 46}
                     for i in range(1, 11)],
        "images": [], "proposed_objects": objs}
    p = tmp_path / "虚构演示-长文.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    doc_id = register_document(store, settings, p)
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000   # 估算 ~6.4k 超阈值 → 批次路径（余量与 M 夹具同级）
    settings.longtext_target_chars = 2500  # 约 644×3 ≤ 目标 → 多批

    def script(batch_id, content):
        keys = _own_keys(content)
        return [_draft("f1", "流程（虚构）。", otype="process",
                       relations=[{"step_key": "ghost_x", "position": 1}],
                       source_keys=keys)]

    task = run_task(store, store.engine, task_id, registry.actor("bob"),
                    adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW
    ms = [f for f in store.findings_for_task(task_id)
          if f.kind == FindingKind.MISSING_STEP]
    assert ms, "夹具前提：真实管线必须产出 MISSING_STEP（流程引用幽灵步骤）"
    assert all(f.subject_type == "source" for f in ms), "跨批重名流程 key 回退来源层"
    assert all(f.subject_labels is None for f in ms), \
        "现行生产者：聚合 missing_step 异常不带 batch_id → 参与来源不可解析"
    # 消费端（路由，web_actor=alice 视角）默认拒绝呈现
    data = client.get(f"/api/tasks/{task_id}/checks").json()
    assert "missing_step" not in [f["kind"] for f in data["logic_findings"]]
    assert data["hidden_logic_findings"] >= 1
