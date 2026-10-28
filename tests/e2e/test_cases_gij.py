"""验收案例 G/I/J 端到端（计划 Task 18）。

与计划的差异（以任务简报与落地代码为准，逐条注明）：
- G：demo_conflicts 原样例的受限步骤（blinded_sim）没有流程引用；经 flow revise
  将其挂入已批准流程 P1 v2 后查询，以真实资源级 ACL 判定（spec §14.1 设计），
  不做旁路模拟。
- I：任务简报重定义为"中断恢复"（原计划"缺资产导出报错"已在 T15 包导出测试
  覆盖）：FakeParser 注入中途失败 → 任务 failed + 检查点保留 → resume 只续剩余项
  成功。适配器注入无法走 CLI 子进程（CLI 组合根固定模拟适配器），故 I 为服务
  链路端到端（真实 Store/runner/状态机/事务，不 mock 业务层）。
- J：聚焦审计校验——audit verify 完整/篡改检出指名 seq、migrate-db --check、
  doctor 聚合；快照不可变部分已在 T15 快照测试覆盖，不在此重复。

全部 CLI 子命令真实执行（子进程经 tests/child_guard.py 离线守卫）。
"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests" / "child_guard.py"
SEED = ROOT / "config" / "identities.example.json"
DEMO = ROOT / "examples" / "demo" / "parse_result_manual.json"
DEMO_CONFLICTS = ROOT / "examples" / "demo_conflicts" / "parse_result_blinding.json"

BLINDED_TITLE = "执行揭盲操作（虚构）"


def run_cli(args: list[str], cwd, env_extra: dict | None = None):
    import os

    env = dict(os.environ)
    env["BRFLOW_DATA_ROOT"] = str(cwd / "data")
    env["PYTHONIOENCODING"] = "utf-8"  # 中文断言不依赖控制台代码页（同 test_cli_core）
    env["PYTHONUTF8"] = "1"
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(GUARD), *args], cwd=cwd, env=env,
                          capture_output=True, encoding="utf-8", timeout=180)


def _field(stdout: str, key: str) -> str:
    return stdout.split(f"{key}=")[1].split()[0].strip()


def _init(tmp_path) -> None:
    r = run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr


def _import(tmp_path, payload: Path) -> str:
    r = run_cli(["import-docs", str(payload), "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return _field(r.stdout, "doc_id")


def _create_and_run(tmp_path, doc_ids: list[str]) -> str:
    r = run_cli(["task", "create", "--document", *doc_ids, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    task_id = _field(r.stdout, "task_id")
    r = run_cli(["task", "run", task_id, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "pending_review" in r.stdout
    return task_id


def _review_list(tmp_path, task_id: str) -> dict:
    r = run_cli(["review", "list", "--task", task_id, "--format", "json",
                 "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _pending_object_ids(tmp_path, task_id: str) -> list[str]:
    data = _review_list(tmp_path, task_id)
    return [o["object_id"] for o in data["objects"]
            if o.get("review_state") == "pending_review"]


def _objects_by_title(tmp_path, task_id: str) -> dict[str, str]:
    data = _review_list(tmp_path, task_id)
    return {o["title"]: o["object_id"] for o in data["objects"] if o.get("object_id")}


def _build_approved_world(tmp_path, conflicts: bool = False) -> SimpleNamespace:
    """init→导入→任务→run→逐对象批准（demo 正常路径）；conflicts=True 时额外导入
    demo_conflicts（受限步骤 S5，blinded_sim）并经 flow revise 挂入 P1 v2 后批准。"""
    _init(tmp_path)
    doc = _import(tmp_path, DEMO)
    task_id = _create_and_run(tmp_path, [doc])
    for oid in _pending_object_ids(tmp_path, task_id):
        r = run_cli(["review", "approve", oid, "--version", "1", "--as-user", "bob"],
                    cwd=tmp_path)
        assert r.returncode == 0, r.stderr
    objs = _objects_by_title(tmp_path, task_id)
    w = SimpleNamespace(tmp=tmp_path, task_id=task_id, objs=objs,
                        blinded_step_id=None, flow_id=objs["受试者数据查询流程（虚构）"])
    if not conflicts:
        return w
    doc2 = _import(tmp_path, DEMO_CONFLICTS)
    w.task2_id = _create_and_run(tmp_path, [doc2])  # S5 待审 + 阻断 finding（不影响查询）
    data = _review_list(tmp_path, w.task2_id)
    w.blinded_step_id = next(o["object_id"] for o in data["objects"]
                             if o.get("title") == BLINDED_TITLE)
    rels = [
        {"step_object_id": objs["登录系统（虚构）"], "step_version": 1, "position": 1, "conditions": {}},
        {"step_object_id": objs["输入查询条件（虚构）"], "step_version": 1, "position": 2, "conditions": {}},
        {"step_object_id": objs["查看结果列表（虚构）"], "step_version": 1, "position": 3, "conditions": {}},
        {"step_object_id": w.blinded_step_id, "step_version": 1, "position": 4, "conditions": {}},
    ]
    relf = tmp_path / "rels_g.json"
    relf.write_text(json.dumps(rels, ensure_ascii=False), encoding="utf-8")
    r = run_cli(["flow", "revise", w.flow_id, "--base-version", "1",
                 "--relations-file", str(relf), "--as-user", "bob",
                 "--reason", "案例G：受限步骤入流程（虚构）"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    r = run_cli(["review", "approve", w.flow_id, "--version", "2", "--as-user", "bob"],
                cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return w


# ---- 案例 G：权限（受限流程展开占位不泄漏） ----

def test_case_g_permission_cli(tmp_path):
    w = _build_approved_world(tmp_path, conflicts=True)
    # 未配置身份直接查询 → 拒绝（默认拒绝）
    r = run_cli(["query", "step", w.objs["输入查询条件（虚构）"], "--as-user", "mallory"],
                cwd=tmp_path)
    assert r.returncode == 1 and "未配置身份" in r.stderr
    # 受限步骤直接查询 → 拒绝（不泄漏内容）
    r = run_cli(["query", "step", w.blinded_step_id, "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 1 and "无权限" in r.stderr
    # 展开中受限步骤 → 占位，不泄漏 ID/标题/来源/图片路径/标签
    r = run_cli(["query", "flow", w.flow_id, "--version", "2", "--as-user", "carol",
                 "--mode", "preview", "--format", "json"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "无权限" in out
    assert w.blinded_step_id not in out
    assert BLINDED_TITLE not in out
    assert "blinded_sim" not in out and "s5_unblind" not in out
    assert "sec_blinding" not in out  # 来源定位不泄漏
    payload = json.loads(out)
    placeholders = [e for e in payload["order"] if e.get("placeholder")]
    assert len(placeholders) == 1 and placeholders[0]["note"] == "无权限（已过滤）"
    assert payload["complete"] is False  # 命中部分步骤不代表流程完整
    assert any(m["reason"] == "no_permission" and m["step_object_id"] is None
               for m in payload["missing"])  # 缺项同样不泄漏对象 ID


# ---- 案例 I（按任务简报重定义）：中断恢复——注入失败 → resume 只续剩余项 ----

class CountingParser:
    """注入故障的计数 FakeParser：第 fail_on_call 次 parse 起抛错，记录调用序。"""
    name, version, simulated = "counting-parser", "0.1.0", True

    def __init__(self, fail_on_call: int | None = None):
        self.fail_on_call = fail_on_call
        self.calls: list[str] = []

    def parse(self, document) -> dict:
        self.calls.append(document.doc_id)
        if self.fail_on_call is not None and len(self.calls) >= self.fail_on_call:
            raise RuntimeError("注入故障：parse 中途失败")
        return dict(document.parse_payload)


def test_case_i_interrupted_run_resumes_from_checkpoint(settings):
    from brflow.auth.service import load_identities
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定
    engine = make_engine(f"sqlite:///{settings.data_root / 'case_i.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    doc_a = register_document(store, settings, DEMO)
    doc_b = register_document(store, settings, DEMO)
    alice = load_identities(SEED).actor("alice")
    store.create_task(BuildTask(task_id="task_i", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_a, doc_b]))

    first = CountingParser(fail_on_call=2)  # doc_a 成功、doc_b 中途失败
    with pytest.raises(RuntimeError, match="注入故障"):
        run_task(store, engine, "task_i", alice, adapters={"parse": first})
    failed = store.get_task("task_i")
    assert failed.status == TaskStatus.FAILED
    done = {i.key for i in failed.checkpoint.items if i.status == "done"}
    assert f"parse:{doc_a}" in done and f"parse:{doc_b}" not in done  # 检查点保留已完成项

    second = CountingParser()  # 故障解除后续跑
    task = run_task(store, engine, "task_i", alice, adapters={"parse": second})
    assert task.status == TaskStatus.PENDING_REVIEW
    assert first.calls == [doc_a, doc_b]
    assert second.calls == [doc_b]  # 只续剩余项：doc_a 经检查点跳过，未重复解析
    assert store.get_task("task_i").generation == 2  # failed 接管换发 token
    assert len(task.scope["object_versions"]) == 12  # 2 文档 × 6 草案对象，无重复产出


# ---- 案例 J：审计校验（篡改检出指名 seq + migrate-db --check + doctor 聚合） ----

def _db_file(cwd) -> Path:
    return cwd / "data" / "brflow.sqlite3"


def test_case_j_audit_tamper_detected_and_doctor(tmp_path):
    from brflow.hashing import canonical_hash

    _build_approved_world(tmp_path)
    r = run_cli(["audit", "verify", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "完整" in r.stdout and "条事件" in r.stdout
    # migrate-db --check：一致 + SQLite 自测声明（非"MySQL 已兼容"）
    r = run_cli(["migrate-db", "--check", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "一致" in r.stdout and "不代表 MySQL 兼容" in r.stdout
    # doctor 聚合：全项通过
    r = run_cli(["doctor"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "总体" in r.stdout
    # 手工插断链行：伪造 prev 指向从未存在假头的合法 INSERT（自身 hash 正确，更隐蔽；
    # R4 起 prev_hash 唯一约束已拦截"重复真实 prev"的伪造，用假头保持本用例检测语义）
    forged = {
        "event_id": "evt_forged_j", "ts": "2026-01-01T00:00:00Z", "actor": "mallory",
        "action": "forge", "entity_type": "task", "entity_id": "task_forge",
        "entity_version": None, "content_hash": None, "task_id": None,
        "details": "{}", "prev_hash": "FORGED_FAKE_HEAD",
    }
    payload = {**forged, "details": {}}  # 校验器经 JSON 类型把 '{}' 读回 {}，哈希须按此算
    con = sqlite3.connect(_db_file(tmp_path))
    con.execute(
        "INSERT INTO audit_events (event_id,ts,actor,action,entity_type,entity_id,"
        "entity_version,content_hash,task_id,details,prev_hash,hash) "
        "VALUES (:event_id,:ts,:actor,:action,:entity_type,:entity_id,:entity_version,"
        ":content_hash,:task_id,:details,:prev_hash,:hash)",
        {**forged, "hash": canonical_hash(payload)},
    )
    con.commit()
    con.close()
    r = run_cli(["audit", "verify", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1
    assert "seq=" in r.stderr  # 指名断链序号
    assert "Traceback" not in r.stderr
    # doctor 聚合同样检出：总体失败
    r = run_cli(["doctor"], cwd=tmp_path)
    assert r.returncode == 1
    assert "审计链" in r.stdout and "seq=" in r.stdout


# ---- T18 落地的角色对齐（T17 留的口子；方案从简：viewer 可读 / admin 可审） ----

def test_read_and_audit_role_alignment(tmp_path):
    _build_approved_world(tmp_path)
    r = run_cli(["task", "list", "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 0 and "task_" in r.stdout  # 只读：viewer 可读
    r = run_cli(["review", "list", "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    r = run_cli(["audit", "verify", "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 1 and "角色不足" in r.stderr  # 审计属 admin（spec §11.1）
    assert "Traceback" not in r.stderr
    r = run_cli(["audit", "verify", "--as-user", "mallory"], cwd=tmp_path)
    assert r.returncode == 1 and "未配置身份" in r.stderr
    r = run_cli(["migrate-db", "--check", "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 0 and "一致" in r.stdout  # 只读诊断：viewer 可读
    r = run_cli(["migrate-db", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 2 and "db upgrade" in r.stdout  # P0 仅提供 --check


# ---- PR-6：migrate-db --check --full 全量逻辑复核（交付说明 §1.1 收敛项） ----

def test_migrate_db_full_check_detects_body_tamper(tmp_path):
    w = _build_approved_world(tmp_path)
    # 默认 --check 保持快检形态（无全量复核行，既有契约不破坏）
    r = run_cli(["migrate-db", "--check", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "全量复核" not in r.stdout
    # --full：真实管线世界（含关系快照的流程 v2）复核一致
    r = run_cli(["migrate-db", "--check", "--full", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "全量复核：一致（" in r.stdout
    # 篡改一对象正文字节 → 指名对象版本、rc=1、无裸 traceback
    target = w.objs["登录系统（虚构）"]
    con = sqlite3.connect(_db_file(tmp_path))
    con.execute("UPDATE object_versions SET body=:b WHERE object_id=:o",
                {"b": "被篡改正文（full-check 演示）", "o": target})
    con.commit()
    con.close()
    r = run_cli(["migrate-db", "--check", "--full", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1
    assert target in r.stderr and "内容哈希不一致" in r.stderr
    assert "Traceback" not in r.stderr
    # --full 不与 --check 同用 → rc 2（用法提示）
    r = run_cli(["migrate-db", "--full", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 2 and "--check" in r.stdout
