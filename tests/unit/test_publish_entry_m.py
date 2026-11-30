"""M 接线层测试：gate 本机真实资料拒外发（零网络）、CLI 发布薄入口、
检查阶段 boundary_warnings 可见（A.md §6.1 接线项）。

全部虚构数据 + MockTransport，无真实网络。真实环境 run_probe 另按 C.md 由 M
持批准批次执行，不在本文件范围。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx
import pytest

from brflow.auth.service import load_identities
from brflow.errors import BrflowError, PermissionDeniedError
from brflow.integration import publish_entry as pe
from brflow.knowledge.contracts import (
    REMOTE_LAYOUT_LEGACY,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    compile_bundle,
)
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.publish import FileBatchStore, RagFlowPublishService
from brflow.review.publish_gate import StorePublicationGate
from brflow.review.service import approve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head
from tests.unit.fake_ragflow_c import FakeRagFlow
from tests.unit.test_delivery_a_parser import build_delivery_a_manual

_IDENTITIES = Path(__file__).resolve().parents[2] / "config" / "identities.example.json"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'm_entry.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    return store, engine, load_identities(_IDENTITIES)


def _prepare_task(store, engine, settings, tmp_path, *, authorized_real: bool) -> str:
    """建手册 → 注册（真实/虚构声明）→ 跑任务 → bob 批准全部 → 返回 task_id。"""
    docx = build_delivery_a_manual(tmp_path / f"manual_{int(authorized_real)}" / "m.docx")
    if authorized_real:
        settings.allow_real_local_test = True
        doc_id = register_document(store, settings, docx, authorized_real=True)
    else:
        doc_id = register_document(store, settings, docx, fictional=True)
    task_id = f"task_entry_{int(authorized_real)}"
    bob = load_identities(_IDENTITIES).actor("bob")
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    run_task(store, engine, task_id, bob)
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        approve(store, engine, bob, oid, ver)
    return task_id


def _fake_stack():
    fake = FakeRagFlow()
    transport = httpx.MockTransport(fake.handler)
    return fake, transport


# ---------------------------------------------------------------- gate 本机真实资料

def test_gate_rejects_authorized_real_local_with_zero_network(env, settings, tmp_path):
    """已授权本机真实资料：gate 拒绝外发，且拒绝发生在任何网络写入之前。"""
    store, engine, registry = env
    task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=True)
    bundle = compile_bundle(pe.assemble_compile_inputs(store, settings, task_id, actor="bob"))
    gate = StorePublicationGate(store, registry)
    with pytest.raises(PermissionDeniedError, match="authorized_real_local"):
        gate.verify_publishable(bundle, "bob")

    # 经服务 apply 同样拒绝，且零网络写入（gate 在客户端建立/请求之前）
    fake, transport = _fake_stack()
    from tests.unit.delivery_samples import DEMO_TARGET
    svc = RagFlowPublishService(FileBatchStore(tmp_path / "b"), transport=transport,
                                poll_interval=0.01, max_poll_attempts=2,
                                asset_resolver=lambda a: (Path(settings.assets_dir) / a.rel_path).read_bytes())
    plan = svc.plan(bundle, DEMO_TARGET, "bob")
    from datetime import datetime, timezone
    from brflow.knowledge.contracts import BatchAuthorization
    authz = BatchAuthorization(batch_id=plan.batch_id,
                               bundle_business_sha256=bundle.business_sha256,
                               target_fingerprint=DEMO_TARGET.fingerprint,
                               granted_by="alice", granted_at=datetime.now(timezone.utc).isoformat())
    with pytest.raises(PermissionDeniedError):
        svc.apply(plan, authz, bundle, _Creds(), gate)
    assert fake.request_log == [], "gate 拒绝必须零网络写入"


class _Creds:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer fictional"}


def test_gate_rejects_unresolvable_source(env, settings, tmp_path):
    """来源任务不可解析 → 默认拒绝（§11.1 不存在放行分支）。"""
    store, engine, registry = env
    task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=False)
    inputs = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    inputs = inputs.model_copy(update={"task_id": "task_missing_source"})
    bundle = compile_bundle(inputs)
    gate = StorePublicationGate(store, registry)
    with pytest.raises(PermissionDeniedError, match="默认拒绝"):
        gate.verify_publishable(bundle, "bob")


def test_assemble_rejects_scope_missing_object(env, settings, tmp_path, monkeypatch):
    """scope 缺失对象不得静默跳过：组装必须指名缺失并阻断（用户指令修复项）。"""
    store, engine, registry = env
    task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=False)
    first_oid = next(iter(store.get_task(task_id).scope["object_versions"]))

    class _StoreMissing:
        """包装：指定对象 get_object 返回 None，模拟 scope 记账与库不一致。"""

        def __init__(self, inner, missing_id):
            self._inner = inner
            self._missing = missing_id

        def get_object(self, oid, ver):
            if oid == self._missing:
                return None
            return self._inner.get_object(oid, ver)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with pytest.raises(Exception, match="obj_") as excinfo:
        pe.assemble_compile_inputs(
            _StoreMissing(store, first_oid), settings, task_id, actor="bob")
    assert first_oid in str(excinfo.value), "报错必须指名缺失对象"


# ---------------------------------------------------------------- CLI 薄入口

def _args(**kw) -> argparse.Namespace:
    base = dict(as_user="bob", batches_dir=None, key_file=None,
                grant=False, grant_note="", yes=True, base_url=None, dataset=None)
    base.update(kw)
    return argparse.Namespace(**base)


def test_publish_entry_plan_apply_resume_check_offline(env, settings, tmp_path, monkeypatch, capsys):
    store, engine, registry = env
    task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=False)
    fake, transport = _fake_stack()
    monkeypatch.setattr(pe, "transport_factory", lambda: transport)
    batches = tmp_path / "batches"
    key_file = tmp_path / "k.txt"
    key_file.write_text("fictional-key-123\n", encoding="utf-8")

    # plan：不写网络（此时 transport 即便真实也不会被触发）
    rc = pe.cmd_publish_plan(store, settings, registry, _args(
        task=task_id, base_url=fake.base, dataset=fake.dataset_id, batches_dir=batches))
    assert rc == 0
    plan_files = list(batches.glob("plan-*.json"))
    assert len(plan_files) == 1
    saved = json.loads(plan_files[0].read_text(encoding="utf-8"))
    batch_id = saved["plan"]["batch_id"]
    assert saved["units_view"] and saved["plan"]["actions"], "计划必须含动作供审查"
    assert "账号申请" in json.dumps(saved["units_view"], ensure_ascii=False)
    capsys.readouterr()  # 丢弃 plan 阶段输出，便于后续单独解析 apply JSON

    # apply：缺 --grant 直接拒绝
    with pytest.raises(Exception, match="--grant"):
        pe.cmd_publish_apply(store, settings, registry, _args(
            task=task_id, batch_id=batch_id, batches_dir=batches, key_file=key_file))

    # apply：显式批准（--grant + --yes）→ Mock 全链 finished
    rc = pe.cmd_publish_apply(store, settings, registry, _args(
        task=task_id, batch_id=batch_id, batches_dir=batches, key_file=key_file, grant=True))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["finished"] is True and out["errors"] == []
    assert all(u["status"] == "active" and u["readback_ok"] and u["retrievable"]
               for u in out["units"].values())
    writes_after_apply = len(fake.request_log)
    assert writes_after_apply > 0

    # resume：done 批次幂等，零新增网络
    rc = pe.cmd_publish_resume(store, settings, registry, _args(
        batch_id=batch_id, batches_dir=batches, key_file=key_file))
    assert rc == 0
    assert len(fake.request_log) == writes_after_apply
    capsys.readouterr()  # 丢弃 resume 输出

    # check：本地记账
    rc = pe.cmd_publish_check(store, settings, registry, _args(batch_id=batch_id,
                                                               batches_dir=batches))
    assert rc == 0
    check = json.loads(capsys.readouterr().out)
    assert check["batch_id"] == batch_id


# ---------------------------- CLI apply 统一经发布组合层（OBS-M-005 复审）

def test_publish_apply_routes_through_dispatch_dual_root_protection(
        env, settings, tmp_path, monkeypatch, capsys):
    """OBS-M-005 复审关闭条件：CLI plan/apply 统一经发布组合层（dispatch）
    装配与执行——两方向跨根同批次冲突均拒绝且零网络写入；默认计划仍选
    旧布局，正常旧布局发布保持通过。"""
    from tests.unit.delivery_samples import DEMO_TARGET
    store, engine, registry = env
    task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=False)
    bundle = compile_bundle(pe.assemble_compile_inputs(store, settings, task_id,
                                                       actor="bob"))
    fake, transport = _fake_stack()
    monkeypatch.setattr(pe, "transport_factory", lambda: transport)
    batches = tmp_path / "batches"
    key_file = tmp_path / "k.txt"
    key_file.write_text("fictional-key-123\n", encoding="utf-8")
    single_root = batches / pe.SINGLE_DOC_STORE_SUBDIR

    def _drop_record(root, batch_id):
        for p in Path(root).glob(f"*{batch_id}.json"):
            p.unlink()

    # 方向二准备：单文档布局计划（dispatch 离线生成）→ 落盘计划文件
    dispatch, _gate = pe.build_publish_dispatch(store, settings, registry,
                                                batches_dir=batches,
                                                transport=transport)
    single_plan = dispatch.plan(bundle, DEMO_TARGET, "bob",
                                layout=REMOTE_LAYOUT_SINGLE_DOCUMENT)
    (batches / f"plan-{single_plan.batch_id}.json").write_text(
        json.dumps({"plan": single_plan.model_dump(mode="json")},
                   ensure_ascii=False), encoding="utf-8")

    # 方向二：旧布局根已有同批次 → CLI apply（单文档布局计划）拒绝、零写入
    FileBatchStore(batches).save(_minimal_done_state(single_plan.batch_id), None)
    with pytest.raises(BrflowError, match="双根同批次"):
        pe.cmd_publish_apply(store, settings, registry, _args(
            task=task_id, batch_id=single_plan.batch_id, batches_dir=batches,
            key_file=key_file, grant=True))
    assert fake.request_log == [], "方向二冲突拒绝必须零网络写入"
    assert FileBatchStore(single_root).load(single_plan.batch_id) is None, \
        "拒绝不得创建单文档根记录"

    # CLI plan：经 dispatch 装配，默认计划仍为旧布局
    rc = pe.cmd_publish_plan(store, settings, registry, _args(
        task=task_id, base_url=fake.base, dataset=fake.dataset_id,
        batches_dir=batches))
    assert rc == 0
    legacy_plan = next(
        json.loads(p.read_text(encoding="utf-8"))["plan"]
        for p in batches.glob("plan-*.json")
        if json.loads(p.read_text(encoding="utf-8"))["plan"]["layout"]
        == REMOTE_LAYOUT_LEGACY)
    assert legacy_plan["batch_id"] != single_plan.batch_id

    # 方向一：单文档根已有同批次 → CLI apply（旧布局计划）拒绝、零写入
    FileBatchStore(single_root).save(_minimal_done_state(legacy_plan["batch_id"]), None)
    with pytest.raises(BrflowError, match="双根同批次"):
        pe.cmd_publish_apply(store, settings, registry, _args(
            task=task_id, batch_id=legacy_plan["batch_id"], batches_dir=batches,
            key_file=key_file, grant=True))
    assert fake.request_log == [], "方向一冲突拒绝必须零网络写入"
    assert FileBatchStore(batches).load(legacy_plan["batch_id"]) is None, \
        "拒绝不得创建旧布局根记录"

    # 清理方向一桩记录 → 正常旧布局发布保持通过（Mock 全链 finished）
    _drop_record(single_root, legacy_plan["batch_id"])
    capsys.readouterr()  # 丢弃 plan 阶段输出，便于解析 apply JSON
    rc = pe.cmd_publish_apply(store, settings, registry, _args(
        task=task_id, batch_id=legacy_plan["batch_id"], batches_dir=batches,
        key_file=key_file, grant=True))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["finished"] is True and out["errors"] == []
    assert len(fake.request_log) > 0, "正常旧布局发布保持通过（Mock 写入）"


# ------------------------------------------- CLI 真实 argparse 入口（OBS-M-004）

def _prepare_cli_env(settings) -> None:
    """真实 CLI 入口前置：默认路径库文件存在且迁移到 head + 种子身份落位。"""
    settings.data_root.mkdir(parents=True, exist_ok=True)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads(_IDENTITIES.read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False),
                                        encoding="utf-8")
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()


def _minimal_done_state(batch_id: str) -> "BatchState":
    from brflow.knowledge.contracts import (BatchState, UnitPublishStatus,
                                            UnitRemoteState)
    from tests.unit.delivery_samples import DEMO_TARGET
    return BatchState(
        batch_id=batch_id, bundle_business_sha256="0" * 64,
        target_fingerprint=DEMO_TARGET.fingerprint, operator="bob", status="done",
        units={"u_old": UnitRemoteState(
            unit_id="u_old", status=UnitPublishStatus.ACTIVE, chunk_id="chunk_x",
            payload_sha256="a" * 64, readback_sha256="a" * 64, retrievable=True,
            assets={})})


def test_cli_main_publish_check_real_argparse_no_key_file(env, settings, tmp_path, capsys):
    """OBS-M-004 回归：publish check 必须经真实 argparse/CLI 入口可用——

    解析器此前未定义 --key-file，而处理函数读取 args.key_file → 正常 CLI 触发
    AttributeError。修复后：无凭据本地检查可用（旧行为零变化）。
    """
    from brflow.cli import main as cli_main
    store, engine, registry = env
    _prepare_cli_env(settings)
    bdir = tmp_path / "batches"
    FileBatchStore(bdir).save(_minimal_done_state("pb_cli_001"), None)

    rc = cli_main(["publish", "check", "--batch-id", "pb_cli_001",
                   "--batches-dir", str(bdir)])
    assert rc == 0, "无凭据本地检查必须可用"
    out = json.loads(capsys.readouterr().out)
    assert out["exists"] is True and out["finished"] is True
    assert out["consistent"] is True


def test_cli_main_publish_check_accepts_optional_key_file(env, settings, tmp_path, capsys):
    """OBS-M-004：--key-file 为可选语义（启用单文档远端核对）；旧布局批次
    提供凭据无副作用；凭据文件缺失 → 干净中文报错（rc 1，非裸 traceback）。"""
    from brflow.cli import main as cli_main
    store, engine, registry = env
    _prepare_cli_env(settings)
    bdir = tmp_path / "batches"
    FileBatchStore(bdir).save(_minimal_done_state("pb_cli_002"), None)
    key_file = tmp_path / "k.txt"
    key_file.write_text("fictional-key-cli\n", encoding="utf-8")

    rc = cli_main(["publish", "check", "--batch-id", "pb_cli_002",
                   "--batches-dir", str(bdir), "--key-file", str(key_file)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["exists"] is True and out["consistent"] is True

    missing = tmp_path / "no_such_key.txt"
    rc = cli_main(["publish", "check", "--batch-id", "pb_cli_002",
                   "--batches-dir", str(bdir), "--key-file", str(missing)])
    assert rc == 1
    assert "密钥文件不存在" in capsys.readouterr().err


# ---------------------------------------------------------------- OBS-M-025 凭据健壮性

def test_key_file_credentials_empty_or_blank_file_falls_back(env, settings,
                                                             tmp_path,
                                                             monkeypatch):
    """OBS-M-025 关闭条件：凭据文件为空/仅空白 → 安全取得首行后走既有环境
    变量回退与缺凭据中文报错，不抛 IndexError 裸异常；非空文件首行优先于
    环境变量。凭据构造零网络（只读文件与环境）。"""
    empty = tmp_path / "empty_key.txt"
    empty.write_text("", encoding="utf-8")
    blank = tmp_path / "blank_key.txt"
    blank.write_text("\n   \n\t\n", encoding="utf-8")
    monkeypatch.delenv("BRFLOW_RAGFLOW_API_KEY", raising=False)
    for f in (empty, blank):
        with pytest.raises(BrflowError, match="未提供发布凭据"):
            pe.KeyFileCredentials(f)

    monkeypatch.setenv("BRFLOW_RAGFLOW_API_KEY", "fictional-env-key")
    creds = pe.KeyFileCredentials(empty)
    assert creds.auth_headers()["Authorization"] == "Bearer fictional-env-key"

    key_file = tmp_path / "k.txt"
    key_file.write_text("fictional-file-key\nsecond\n", encoding="utf-8")
    creds = pe.KeyFileCredentials(key_file)
    assert creds.auth_headers()["Authorization"] == "Bearer fictional-file-key"


def test_cli_publish_check_empty_key_file_clean_exit(env, settings, tmp_path,
                                                     capsys, monkeypatch):
    """OBS-M-025 CLI 入口：空凭据文件 → rc 1 + 中文报错（非裸 traceback）。
    cmd_publish_check 中凭据构造先于发布组合装配，拒绝路径零网络调用。"""
    from brflow.cli import main as cli_main
    store, engine, registry = env
    _prepare_cli_env(settings)
    bdir = tmp_path / "batches"
    FileBatchStore(bdir).save(_minimal_done_state("pb_cli_003"), None)
    empty = tmp_path / "empty_key.txt"
    empty.write_text("", encoding="utf-8")
    monkeypatch.delenv("BRFLOW_RAGFLOW_API_KEY", raising=False)

    rc = cli_main(["publish", "check", "--batch-id", "pb_cli_003",
                   "--batches-dir", str(bdir), "--key-file", str(empty)])
    assert rc == 1
    assert "未提供发布凭据" in capsys.readouterr().err


# ---------------------------------------------------------------- boundary_warnings 可见

def test_task_result_includes_boundary_warnings(env, settings, tmp_path):
    """A.md §6.1：解析载荷 boundary_warnings 在检查阶段 result API 直接可见。"""
    store, engine, registry = env
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads(_IDENTITIES.read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry2 = load_identities(settings.identities_file)
    from brflow.web.app import create_app
    from fastapi.testclient import TestClient
    app = create_app(store, registry2, settings)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        task_id = _prepare_task(store, engine, settings, tmp_path, authorized_real=False)
        resp = client.get(f"/api/tasks/{task_id}/result")
        assert resp.status_code == 200
        docs = resp.json()["documents"]
        warnings = [w for d in docs for w in d.get("boundary_warnings", [])]
        rules = {w.get("rule") for w in warnings}
        assert "possible_unstyled_theme" in rules, \
            "无样式主题边界警告必须出现在检查阶段 result 中"


# ------------------------------------------------- 阶段2接线：asset_consistency

def _task_with_check_phase(store, engine, settings, tmp_path, task_id):
    """虚构手册（真实本地解析、模拟链路）→ pending_review → 注入检查态
    （模拟 P1 检查器产物，手法与 B 侧路由测试一致）：
    asset[0] 冲突（finding）→ source_conflict；asset[1] 不确定理解 →
    pending_confirm。返回 asset_ids（手册绑定序）。"""
    from brflow.models.assets import VisionUnderstanding
    from brflow.models.enums import FindingKind, FindingSeverity
    from brflow.models.review import Finding
    from brflow.pipeline.ingest import document_asset_bindings

    docx = build_delivery_a_manual(tmp_path / "manual_check" / "m.docx")
    doc_id = register_document(store, settings, docx, fictional=True)
    bob = load_identities(_IDENTITIES).actor("bob")
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    run_task(store, engine, task_id, bob)
    doc = store.get_document(doc_id)
    asset_ids = list(document_asset_bindings(store, doc).values())
    assert len(asset_ids) >= 2, "手册至少两张配图才能覆盖两种检查状态"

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
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_{task_id}_uncertain", asset_id=asset_ids[1],
        task_id=task_id,
        source_locator={"document_id": doc_id, "section_id": None},
        context_ref={"section_id": None,
                     "uncertainties": ["（虚构）图文对应关系不确定"]},
        description="（虚构）截图可能为另一页面", ocr_text=None,
        conflict_detected=False, adapter="simulated", adapter_version="p1-sim-1"))
    return asset_ids


def test_assemble_wires_real_asset_consistency(env, settings, tmp_path):
    """阶段2接线关闭条件：assemble_compile_inputs 携带检查阶段真实状态——
    冲突资产 → source_conflict、不确定资产 → pending_confirm 如实进
    asset_consistency；干净资产不入键（缺省 unchecked 同义）；compile_bundle
    成功且冲突警示进入单元 warnings（渲染消费同批验证）。"""
    from brflow.knowledge.contracts import ConsistencyStatus

    store, engine, registry = env
    asset_ids = _task_with_check_phase(store, engine, settings, tmp_path,
                                       "task_entry_consistency")
    bob = load_identities(_IDENTITIES).actor("bob")
    scope = store.get_task("task_entry_consistency").scope["object_versions"]
    for oid, ver in scope.items():
        approve(store, engine, bob, oid, ver)

    inputs = pe.assemble_compile_inputs(store, settings,
                                        "task_entry_consistency", actor="bob")
    assert inputs.asset_consistency.get(asset_ids[0]) is \
        ConsistencyStatus.SOURCE_CONFLICT, "冲突状态必须如实进入发布输入"
    assert inputs.asset_consistency.get(asset_ids[1]) is \
        ConsistencyStatus.PENDING_CONFIRM, "待确认状态必须如实进入发布输入"
    clean = [aid for aid in asset_ids[2:]
             if inputs.asset_consistency.get(aid)
             is ConsistencyStatus.SOURCE_CONFLICT]
    assert not clean, "冲突状态只属于被注入冲突的资产（模拟链路其余状态如实携带）"

    bundle = compile_bundle(inputs)
    published = {a.asset_id: a for a in bundle.assets}
    assert published[asset_ids[0]].consistency is \
        ConsistencyStatus.SOURCE_CONFLICT
    assert published[asset_ids[1]].consistency is \
        ConsistencyStatus.PENDING_CONFIRM
    warned = [w for u in bundle.units for w in u.warnings]
    assert any("来源冲突" in w and asset_ids[0] in w for w in warned), \
        "冲突警示文本必须进入发布单元（渲染消费）"


def test_disposition_records_do_not_wash_consistency_status(env, settings,
                                                            tmp_path):
    """处置口径（OBS-M-023 订正项）在发布侧成立：处置绑定处置时点的检查
    状态与依据哈希，不改变状态值——keep_with_note 后重新组装仍为
    source_conflict（状态不洗白）；处置有效性由读取侧 basis 比对判定。"""
    from brflow.knowledge.contracts import ConsistencyStatus
    from brflow.review.consistency import (
        JsonFileDispositionStore,
        build_asset_check_evidence,
        build_basis_from_evidence,
        disposition_validity,
        record_check_disposition,
    )

    store, engine, registry = env
    task_id = "task_entry_consistency_disp"
    asset_ids = _task_with_check_phase(store, engine, settings, tmp_path,
                                       task_id)
    bob = load_identities(_IDENTITIES).actor("bob")
    scope = store.get_task(task_id).scope["object_versions"]
    for oid, ver in scope.items():
        approve(store, engine, bob, oid, ver)

    # 以与视图同式的证据构建取处置依据（发布侧组装同一 API）
    objects = [store.get_object(oid, ver) for oid, ver in scope.items()]
    assets = [store.get_asset(aid) for aid in asset_ids]
    records = build_asset_check_evidence(
        task_id, store.understandings_for_task(task_id),
        store.findings_for_task(task_id), [a for a in assets if a], objects)
    record = next(r for r in records if r.asset_id == asset_ids[0])
    assert record.status is ConsistencyStatus.SOURCE_CONFLICT

    disposition = record_check_disposition(
        subject_type="asset", subject_id=asset_ids[0], status=record.status,
        finding_ids=list(record.finding_ids), action="keep_with_note",
        note="（虚构）保留原文并加警示语", decided_by="bob",
        decided_at="2026-11-05T00:00:00+00:00",
        basis=build_basis_from_evidence(record))
    JsonFileDispositionStore(
        Path(settings.data_root) / "check_dispositions").save(task_id,
                                                              disposition)

    inputs = pe.assemble_compile_inputs(store, settings, task_id, actor="bob")
    assert inputs.asset_consistency.get(asset_ids[0]) is \
        ConsistencyStatus.SOURCE_CONFLICT, "处置不得洗白检查状态值"

    # 有效性读取侧判定（同一处置对同一记录 valid）
    valid, reason = disposition_validity(disposition,
                                         build_basis_from_evidence(record))
    assert valid and reason is None
