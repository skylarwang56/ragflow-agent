"""CLI 正常链路端到端（计划 Task 17）：init→import-docs→task create→run→review→
export report/package→task list；publish 预留；draft edit / flow revise 修订链。

全部子命令真实执行（子进程经 tests/child_guard.py 离线守卫），不 mock 业务层。
与计划测试的差异（落地代码为准）：
- 计划注释建议从 `query flow --format json` 取待审对象——查询只返回 approved 对象，
  取不到 pending_review 清单；改用 `review list --task T --format json`（本任务新增输出）。
- 计划测试含 `migrate-db --check`（属 Task 18 的 migrate_check 模块，本任务不实现）。
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests" / "child_guard.py"
SEED = ROOT / "config" / "identities.example.json"
DEMO = ROOT / "examples" / "demo" / "parse_result_manual.json"


def run_cli(args: list[str], cwd, env_extra: dict | None = None):
    import os

    env = dict(os.environ)
    env["BRFLOW_DATA_ROOT"] = str(cwd / "data")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(GUARD), *args], cwd=cwd, env=env,
                          capture_output=True, encoding="utf-8", timeout=180)


def _field(stdout: str, key: str) -> str:
    """从 CLI 输出取 `key=value` 的 value（取行内首个空白前词）。"""
    return stdout.split(f"{key}=")[1].split()[0].strip()


def _init(tmp_path) -> None:
    r = run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr


def _import_demo(tmp_path) -> str:
    r = run_cli(["import-docs", str(DEMO), "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    return _field(r.stdout, "doc_id")


def _create_and_run(tmp_path, doc_id: str) -> str:
    r = run_cli(["task", "create", "--document", doc_id, "--as-user", "alice"], cwd=tmp_path)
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
    return [o["object_id"] for o in data["objects"] if o.get("review_state") == "pending_review"]


def _objects_by_title(tmp_path, task_id: str) -> dict[str, str]:
    data = _review_list(tmp_path, task_id)
    return {o["title"]: o["object_id"] for o in data["objects"] if o.get("object_id")}


def _build_approved(tmp_path) -> tuple[str, dict[str, str]]:
    """init→导入→任务→run→逐对象批准，返回 (task_id, 标题→object_id 映射)。"""
    _init(tmp_path)
    doc_id = _import_demo(tmp_path)
    task_id = _create_and_run(tmp_path, doc_id)
    assert _pending_object_ids(tmp_path, task_id), "demo 任务应有待审对象"
    for oid in _pending_object_ids(tmp_path, task_id):
        r = run_cli(["review", "approve", oid, "--version", "1", "--as-user", "bob"], cwd=tmp_path)
        assert r.returncode == 0, r.stderr
    r = run_cli(["task", "show", task_id, "--as-user", "alice"], cwd=tmp_path)
    assert "approved" in r.stdout
    return task_id, _objects_by_title(tmp_path, task_id)


# ---- 计划用例：全链 happy path ----

def test_full_chain_happy_path(tmp_path):
    task_id, _ = _build_approved(tmp_path)
    r = run_cli(["export", "report", task_id, "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "report.html" in r.stdout
    r = run_cli(["export", "package", task_id, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "snap_" in r.stdout
    # 发布边界：export package 输出展示目标 dataset（P0 为 SIMULATED 声明）与对象版本清单
    assert "SIMULATED" in r.stdout and "目标" in r.stdout
    assert " v1 " in r.stdout or " v1\n" in r.stdout or "版本清单" in r.stdout
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0 and "exported" in r.stdout


# ---- 计划用例：publish 为 P2+ 预留 ----

def test_publish_thin_entry_rejects_unknown_task_without_network(tmp_path):
    """publish 已接通薄入口（M 接线项）：无库/未知任务均在受控路径失败（exit 1），
    不发生任何网络写入。占位行为（returncode 2, "P2+"）自 2026-10-30 起废止。"""
    r = run_cli(["publish", "plan", "--task", "task_missing_e2e", "--as-user", "bob",
                 "--base-url", "https://ragflow.example.invalid",
                 "--dataset", "demo-dataset-0000"], cwd=tmp_path)
    assert r.returncode == 1
    combined = r.stdout + r.stderr
    # 空数据根 → open_store 预检拦截；有库但任务不存在 → 组装层拦截。均为零网络。
    assert ("任务不存在" in combined) or ("数据库不存在" in combined)


# ---- 计划用例：draft edit 生成 v2 + flow revise 生成流程 v2，任务回待审核 ----

def test_draft_edit_creates_v2_and_flow_revise(tmp_path):
    task_id, objs = _build_approved(tmp_path)
    s2 = objs["输入查询条件（虚构）"]
    p1 = objs["受试者数据查询流程（虚构）"]

    body = tmp_path / "new_body.txt"
    body.write_text("修订后的步骤正文（虚构演示）。", encoding="utf-8")
    r = run_cli(["draft", "edit", s2, "--base-version", "1", "--set-body-file", str(body),
                 "--as-user", "alice", "--reason", "修订演示（虚构）"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "version=2" in r.stdout
    # 修订使任务回待审核（批准后修订 → pending_review）
    r = run_cli(["task", "show", task_id, "--as-user", "alice"], cwd=tmp_path)
    assert "pending_review" in r.stdout
    # v2 待审核、不可检索；默认查询返回仍批准的 v1（历史批准保留但不授权新内容）
    r = run_cli(["query", "step", s2, "--version", "2", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and "未批准" in r.stderr
    r = run_cli(["query", "step", s2, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0 and " v1 " in r.stdout

    rels = [
        {"step_object_id": objs["登录系统（虚构）"], "step_version": 1, "position": 1, "conditions": {}},
        {"step_object_id": objs["查看结果列表（虚构）"], "step_version": 1, "position": 2, "conditions": {}},
    ]
    relf = tmp_path / "rels.json"
    relf.write_text(json.dumps(rels, ensure_ascii=False), encoding="utf-8")
    r = run_cli(["flow", "revise", p1, "--base-version", "1", "--relations-file", str(relf),
                 "--as-user", "alice", "--reason", "流程修订演示（虚构）"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "flow_version=2" in r.stdout
    # 查询仍返回已批准的流程 v1（恰一合格版本）；修订版 v2 待审核、不返回
    r = run_cli(["query", "flow", p1, "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert " v1 " in r.stdout


# ---- 审计链校验入口（T5 AuditVerifier 的 CLI 分发；T18 起 admin 门禁 + --as-user） ----

def test_audit_verify_on_fresh_chain(tmp_path):
    _build_approved(tmp_path)
    r = run_cli(["audit", "verify", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "完整" in r.stdout and "条事件" in r.stdout


# ---- 评审修复 1：输入强转/形状错误 → rc=1 中文、无裸 traceback ----

def test_relations_bad_type_fails_clean(tmp_path):
    _init(tmp_path)
    relf = tmp_path / "rels.json"
    relf.write_text(json.dumps([{"step_object_id": "obj_x", "step_version": "abc",
                                 "position": 1, "conditions": {}}], ensure_ascii=False),
                    encoding="utf-8")
    r = run_cli(["flow", "revise", "obj_nope", "--base-version", "1",
                 "--relations-file", str(relf), "--as-user", "alice",
                 "--reason", "坏输入演示（虚构）"], cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    assert "step_version" in r.stderr and "rels.json" in r.stderr
    assert "Traceback" not in r.stderr


def test_draft_edit_bad_input_files_fail_clean(tmp_path):
    _init(tmp_path)
    appl = tmp_path / "appl.json"
    appl.write_text("[1, 2]", encoding="utf-8")  # 非 JSON 对象
    r = run_cli(["draft", "edit", "obj_nope", "--base-version", "1",
                 "--set-applicability-file", str(appl), "--as-user", "alice",
                 "--reason", "坏输入演示（虚构）"], cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    assert "适用条件" in r.stderr and "Traceback" not in r.stderr

    src = tmp_path / "sources.json"
    src.write_text('[{"document_id": "doc_1"}]', encoding="utf-8")  # 缺 locator/excerpt_hash
    r = run_cli(["draft", "edit", "obj_nope", "--base-version", "1",
                 "--set-sources-file", str(src), "--as-user", "alice",
                 "--reason", "坏输入演示（虚构）"], cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    assert "locator" in r.stderr and "sources.json" in r.stderr
    assert "Traceback" not in r.stderr


# ---- 评审修复 2：导入/任务为 admin 门禁（spec §11.1），viewer 全链拒绝 ----

def test_viewer_cannot_import_or_run_tasks(tmp_path):
    _init(tmp_path)
    r = run_cli(["import-docs", str(DEMO), "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 1 and "角色不足" in r.stderr
    assert "Traceback" not in r.stderr
    r = run_cli(["task", "create", "--document", "doc_x", "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 1 and "角色不足" in r.stderr
    # 门禁先于任务存在性检查：viewer 不能借 run 探测任务
    r = run_cli(["task", "run", "task_nope", "--as-user", "carol"], cwd=tmp_path)
    assert r.returncode == 1 and "角色不足" in r.stderr
    # 全链无任何写入：admin 视角确认无任务产生
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 0 and "暂无任务" in r.stdout


# ---- T20 交付期回归：query --mode formal 文本渲染（未发布目标 → 空集+原因，无裸 traceback） ----
# 缺陷背景（P0）：_formal_result() 不含 mode 键，_render_query 短路分支取 result['mode'] 抛 KeyError；
# 修复：渲染分支固定输出"模式：formal"（src/brflow/cli.py，见交付说明）。P1 PR-4 起
# formal 为按对象过滤视图，空集/过滤/非空三形态各有渲染分支（tests/unit/test_cli_render.py）。

def test_query_formal_text_render_empty_with_reason(tmp_path):
    _init(tmp_path)
    doc_id = _import_demo(tmp_path)
    task_id = _create_and_run(tmp_path, doc_id)
    for oid in _pending_object_ids(tmp_path, task_id):
        run_cli(["review", "approve", oid, "--version", "1", "--as-user", "bob"], cwd=tmp_path)
    r = run_cli(["query", "flow", "obj_nope", "--mode", "formal",
                 "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "模式：formal" in r.stdout and "空集" in r.stdout and "原因" in r.stdout
    assert "Traceback" not in (r.stdout + r.stderr)
    r = run_cli(["query", "step", "obj_nope", "--mode", "formal",
                 "--as-user", "bob"], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "空集" in r.stdout and "Traceback" not in (r.stdout + r.stderr)
