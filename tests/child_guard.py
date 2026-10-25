"""子进程离线守卫：先装 socket 屏蔽再调 brflow.cli.main。
用法：python tests/child_guard.py <args...>；退出码即 CLI 退出码。"""
import sys
from pathlib import Path


def _block_socket() -> None:
    import socket

    class BlockedSocket(socket.socket):
        def __init__(self, *a, **kw):
            raise OSError("网络访问已被测试守卫禁用（离线保证）")

    socket.socket = BlockedSocket
    socket.create_connection = _blocked_create


def _blocked_create(*a, **kw):
    raise OSError("网络访问已被测试守卫禁用（离线保证）")


if __name__ == "__main__":
    _block_socket()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from brflow.cli import main

    sys.exit(main(sys.argv[1:]))
