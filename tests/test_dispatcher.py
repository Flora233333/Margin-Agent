"""dispatcher 队列状态探测的超时保护单元测试（真本地 TCP socket，不依赖 RabbitMQ 容器）。"""

from __future__ import annotations

import socket
import threading
import time

from kombu import Connection

from margin.dispatcher import read_queue_state


def test_tcp_connected_but_silent_broker_times_out_and_closes_socket():
    """TCP 握手接通后对端一言不发（模拟 RabbitMQ 进程假死）：read_queue_state 按超时返回 None，
    并通过 collect() 主动关闭本地 socket，不会卡住整个调度循环或泄漏连接。"""
    accepted: list[socket.socket] = []
    ready = threading.Event()
    release = threading.Event()

    def silent_server(srv: socket.socket) -> None:
        ready.set()
        client, _ = srv.accept()
        accepted.append(client)
        release.wait(timeout=3)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        thread = threading.Thread(target=silent_server, args=(srv,), daemon=True)
        thread.start()
        ready.wait(timeout=1)

        start = time.monotonic()
        state = read_queue_state(f"amqp://guest:guest@127.0.0.1:{port}//", timeout=0.2)
        elapsed = time.monotonic() - start

        assert state is None
        assert elapsed < 1.5
        assert len(accepted) == 1
        accepted[0].settimeout(0.5)
        # 读完客户端已发出的 8 字节 AMQP 协议头后，紧接着就是 collect() 关连接带来的 EOF 或 RST
        try:
            header = accepted[0].recv(16)
            eof = accepted[0].recv(16) if header else b""
        except ConnectionResetError:
            eof = b""
        assert eof == b""
        accepted[0].close()
        release.set()
        thread.join(timeout=1)


def test_post_connect_queue_declare_hang_times_out_and_collects(monkeypatch):
    """建连成功后（py-amqp 已把 socket 设回无限阻塞）在 queue_declare 读半截帧体时假死：
    read_queue_state 重新给底层 socket 设上的超时必须生效、接住原生 TimeoutError 返回 None，
    并在收尾调用 collect() 关掉这条一次性连接。"""
    client_sock, server_sock = socket.socketpair()
    collected = []

    class FakeAmqpConn:
        connected = True
        sock = client_sock

    class FakeChannel:
        def queue_declare(self, queue: str, passive: bool = False):
            # 模拟对端只发了 3 字节半截帧头就死寂：读满 7 字节帧头的循环必须在第 2 次 recv 超时；
            # 超时抛出的是原生 TimeoutError（属于 OSError，不属于 kombu.OperationalError）
            server_sock.sendall(b"\x01\x00\x01")
            buf = b""
            while len(buf) < 7:
                chunk = client_sock.recv(7 - len(buf))
                if not chunk:
                    break
                buf += chunk
            raise AssertionError("应当在 recv 上触发 socket 超时")

    def fake_ensure(self, max_retries: int = 0):
        client_sock.settimeout(None)  # 复现 py-amqp _init_socket 清空 connect_timeout 的真实行为
        self._connection = FakeAmqpConn()
        return self

    def fake_collect(self):
        collected.append(True)
        client_sock.close()

    monkeypatch.setattr(Connection, "ensure_connection", fake_ensure)
    monkeypatch.setattr(Connection, "default_channel", property(lambda self: FakeChannel()))
    monkeypatch.setattr(Connection, "collect", fake_collect)

    try:
        start = time.monotonic()
        state = read_queue_state("amqp://guest:guest@127.0.0.1:5672//", timeout=0.2)
        elapsed = time.monotonic() - start

        assert state is None
        assert elapsed < 1.5
        assert collected == [True]
        server_sock.settimeout(0.5)
        try:
            eof = server_sock.recv(16)
        except ConnectionResetError:
            eof = b""
        assert eof == b""
    finally:
        client_sock.close()
        server_sock.close()
