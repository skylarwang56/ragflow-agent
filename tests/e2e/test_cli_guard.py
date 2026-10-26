"""CLI 守卫用例（计划 Task 17 / Review Focus #1/#3）：库不存在即失败、init 显式创建、
损坏库明确失败 + 显式隔离重建。

前序评审三条硬要求（T17 落实）：
1. 未迁移库（无 alembic_version 表）→ 提示"库未初始化，请先运行 brflow init"，不裸 traceback；
2. "库不存在即失败"覆盖"目录存在但文件缺失"子情形（sqlite 驱动会静默建空库文件，T2 教训）；
3. "unable to open database file" 翻译为初始化/路径提示。

全部子命令真实执行（子进程经 tests/child_guard.py 离线守卫），不 mock 业务层。
"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tests" / "child_guard.py"
SEED = ROOT / "config" / "identities.example.json"


def run_cli(args: list[str], cwd, env_extra: dict | None = None):
    import os

    env = dict(os.environ)
    env["BRFLOW_DATA_ROOT"] = str(cwd / "data")
    env["PYTHONIOENCODING"] = "utf-8"  # Windows 下子进程/父进程统一 UTF-8，断言中文不依赖控制台代码页
    env["PYTHONUTF8"] = "1"
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(GUARD), *args], cwd=cwd, env=env,
                          capture_output=True, encoding="utf-8", timeout=180)


def db_file(cwd) -> Path:
    return cwd / "data" / "brflow.sqlite3"


# ---- 计划用例：Review Focus #1 —— 未 init 环境任何业务命令明确失败，不静默建库 ----

def test_commands_fail_without_init(tmp_path):
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and "init" in r.stderr
    assert not db_file(tmp_path).exists()  # 未静默建库


def test_commands_fail_when_dir_exists_but_file_missing(tmp_path):
    """评审硬要求 2：目录存在、库文件缺失是同一失败路径（sqlite 会静默建空库）。"""
    (tmp_path / "data").mkdir()
    r = run_cli(["query", "flow", "obj_x", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and "init" in r.stderr
    assert not db_file(tmp_path).exists()  # 失败后仍未静默建库


# ---- 计划用例：init 显式创建后命令可用 ----

def test_init_then_commands_work(tmp_path):
    r = run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert db_file(tmp_path).exists()
    r2 = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r2.returncode == 0, r2.stderr


def test_init_is_idempotent_on_initialized_db(tmp_path):
    run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    r = run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "跳过" in r.stdout


# ---- 评审硬要求 1：库文件存在但从未迁移（无 alembic_version 表）→ 友好提示 init ----

def test_unmigrated_db_hints_init_not_traceback(tmp_path):
    run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    # 用外部工具替换为"有效但未迁移"的 sqlite 文件（T2 场景：空库文件无 alembic_version）
    db = db_file(tmp_path)
    db.unlink()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE foreign_tool (x INTEGER)")
    con.commit()
    con.close()
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1, r.stdout
    assert "未初始化" in r.stderr and "init" in r.stderr
    assert "Traceback" not in r.stderr


# ---- 评审硬要求 3：unable to open database file → 初始化/路径提示，不裸 traceback ----

def test_unopenable_db_file_translated(tmp_path):
    (tmp_path / "data").mkdir()
    db_file(tmp_path).mkdir()  # 路径被目录占用：sqlite 打开必报 unable to open database file
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1
    assert "无法打开" in r.stderr and ("init" in r.stderr or "路径" in r.stderr)
    assert "Traceback" not in r.stderr


# ---- 计划用例：Review Focus #3 —— 损坏库明确失败 + 显式隔离重建 ----

def test_corrupted_db_fails_explicitly(tmp_path):
    run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    db = db_file(tmp_path)
    raw = bytearray(db.read_bytes())
    raw[100:108] = b"DEADBEEF"  # 破坏页 1（sqlite_master b-tree 头，同 unit/test_db 实测位）
    db.write_bytes(bytes(raw))
    r = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r.returncode == 1 and ("完整性" in r.stderr or "损坏" in r.stderr or "isolate" in r.stderr)
    r2 = run_cli(["init", "--identities", str(SEED), "--isolate-corrupted"], cwd=tmp_path)
    assert r2.returncode == 0, r2.stderr
    assert list((tmp_path / "data").glob("brflow.corrupted-*"))  # 隔离文件保留
    r3 = run_cli(["task", "list", "--as-user", "alice"], cwd=tmp_path)
    assert r3.returncode == 0, r3.stderr  # 重建后可用


# ---- 身份守卫：未知身份 → 中文错误 + 非零退出，不裸 traceback ----

def test_unknown_identity_rejected(tmp_path):
    run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    r = run_cli(["task", "list", "--as-user", "mallory"], cwd=tmp_path)
    assert r.returncode == 1 and "未配置身份" in r.stderr
    assert "Traceback" not in r.stderr


# ---- 评审修复 4：db upgrade 拒绝外部库/未初始化库（与 init 隔离纪律对称） ----

def test_db_upgrade_rejects_uninitialized_db(tmp_path):
    run_cli(["init", "--identities", str(SEED)], cwd=tmp_path)
    r = run_cli(["db", "upgrade"], cwd=tmp_path)  # 已初始化：head 无待定迁移，成功
    assert r.returncode == 0, r.stderr
    # 换成"有效但未初始化"的外部库文件（T2 场景）
    db = db_file(tmp_path)
    db.unlink()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE foreign_tool (x INTEGER)")
    con.commit()
    con.close()
    r = run_cli(["db", "upgrade"], cwd=tmp_path)
    assert r.returncode == 1 and "未初始化" in r.stderr and "init" in r.stderr
    assert "Traceback" not in r.stderr
    # 外部库未被接管：仍无 brflow 表（brflow init 才会建）
    names = {row[0] for row in sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert names == {"foreign_tool"}
