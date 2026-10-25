import socket

import pytest


@pytest.fixture(autouse=True)
def _block_socket(monkeypatch):
    class Blocked(socket.socket):
        def __init__(self, *a, **kw):
            raise OSError("网络访问已被测试守卫禁用（离线保证）")

    def blocked_create(*a, **kw):
        raise OSError("网络访问已被测试守卫禁用（离线保证）")

    monkeypatch.setattr(socket, "socket", Blocked)
    monkeypatch.setattr(socket, "create_connection", blocked_create)


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(root))
    for var in ("BRFLOW_DB_URL", "BRFLOW_ASSETS_DIR", "BRFLOW_EXPORTS_DIR", "BRFLOW_LOG_DIR", "BRFLOW_IDENTITIES_FILE"):
        monkeypatch.delenv(var, raising=False)
    from brflow.config import load_settings

    return load_settings()
