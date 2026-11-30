"""Exercise the exact module command used by the PowerShell launcher."""
import os
import subprocess
import sys


def test_python_module_init_and_repeat_are_safe(settings):
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["BRFLOW_DATA_ROOT"] = str(settings.data_root)
    command = [sys.executable, "-m", "brflow", "init"]
    first = subprocess.run(command, capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=30)
    assert first.returncode == 0, first.stdout + first.stderr
    database = settings.data_root / "brflow.sqlite3"
    assert database.is_file()
    before = database.read_bytes()
    repeated = subprocess.run(command, capture_output=True, text=True,
                              encoding="utf-8", env=env, timeout=30)
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert database.read_bytes() == before
