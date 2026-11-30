import socket
import sys

import pytest

# 捕获原始 socket 类与 socketpair 实现（守卫生效前）。
# 依据（W4 实测）：fastapi TestClient 的 anyio portal 线程驱动 asyncio 事件循环，
# Windows 上无论 Proactor 还是 Selector 循环都需要 socketpair 自管道（绑定
# 127.0.0.1 的进程内 IPC）。这是测试进程内部基础设施，不构成对外网络访问——
# 故放行 socketpair（纯本机回环对），其余 socket 创建与 create_connection 一律
# 拒绝，离线保证不变（对外连接仍必然失败）。
_OrigSocket = socket.socket
_OrigPair = getattr(socket, "socketpair", None)


def _local_socketpair(family=None, type_=None, proto=None):
    """本机回环 socket 对：仅用于 asyncio 自管道等进程内 IPC（离线守卫豁免项）。"""
    import socket as m

    family = m.AF_INET if family is None else family
    type_ = m.SOCK_STREAM if type_ is None else type_
    proto = 0 if proto is None else proto
    if sys.platform != "win32" and _OrigPair is not None:
        return _OrigPair(family, type_, proto)  # C 实现，不引用被替换的 socket 类
    # Windows：socket.socketpair 是 Python 回退实现，内部按名引用 socket.socket
    # 全局（已被守卫替换）——用原始 socket 类 + _accept(fd) 等价实现本机回环对，
    # 全程不经过被替换的类名。
    lsock = _OrigSocket(family, type_, proto)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    addr = lsock.getsockname()
    csock = _OrigSocket(family, type_, proto)
    csock.connect(addr)
    fd, _ = lsock._accept()
    ssock = _OrigSocket(family, type_, proto, fileno=fd)
    lsock.close()
    return csock, ssock


@pytest.fixture(autouse=True)
def _block_socket(monkeypatch):
    class Blocked(_OrigSocket):
        def __init__(self, *a, **kw):
            raise OSError("网络访问已被测试守卫禁用（离线保证）")

    def blocked_create(*a, **kw):
        raise OSError("网络访问已被测试守卫禁用（离线保证）")

    monkeypatch.setattr(socket, "socket", Blocked)
    monkeypatch.setattr(socket, "create_connection", blocked_create)
    monkeypatch.setattr(socket, "socketpair", _local_socketpair)


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("BRFLOW_DATA_ROOT", str(root))
    for var in ("BRFLOW_DB_URL", "BRFLOW_ASSETS_DIR", "BRFLOW_EXPORTS_DIR", "BRFLOW_LOG_DIR", "BRFLOW_IDENTITIES_FILE", "BRFLOW_ALLOW_REAL_LOCAL_TEST", "BRFLOW_MODEL_MODE", "BRFLOW_QWEN_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    from brflow.config import load_settings

    return load_settings()
