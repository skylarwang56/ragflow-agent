import socket
import pytest


def test_socket_blocked_in_process():
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 1), timeout=0.1)
