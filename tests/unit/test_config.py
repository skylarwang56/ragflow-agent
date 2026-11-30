import os
from pathlib import Path

import pytest

from brflow.config import Settings


def test_defaults_relative_to_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(tmp_path / "data"))
    for var in ("BRFLOW_DB_URL", "BRFLOW_ASSETS_DIR", "BRFLOW_EXPORTS_DIR", "BRFLOW_LOG_DIR"):
        monkeypatch.delenv(var, raising=False)
    s = Settings()
    assert s.db_url == f"sqlite:///{(Path(os.environ['BRFLOW_DATA_ROOT']) / 'brflow.sqlite3').as_posix()}"
    assert s.assets_dir == Path(os.environ["BRFLOW_DATA_ROOT"]) / "assets"
    assert s.exports_dir.name == "exports"
    assert s.identities_file == Path(os.environ["BRFLOW_DATA_ROOT"]) / "config" / "identities.json"


def test_absolute_overrides_win(tmp_path, monkeypatch):
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(tmp_path / "d"))
    monkeypatch.setenv("BRFLOW_ASSETS_DIR", str(tmp_path / "custom_assets"))
    s = Settings()
    assert s.assets_dir == tmp_path / "custom_assets"


def test_real_local_test_defaults_closed_and_rejects_network_listener(monkeypatch):
    from brflow.errors import ConfigError

    monkeypatch.delenv("BRFLOW_ALLOW_REAL_LOCAL_TEST", raising=False)
    assert Settings().allow_real_local_test is False
    monkeypatch.setenv("BRFLOW_ALLOW_REAL_LOCAL_TEST", "true")
    assert Settings().allow_real_local_test is True
    with pytest.raises(ConfigError, match="127.0.0.1"):
        Settings(web_host="0.0.0.0")
