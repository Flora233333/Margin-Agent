"""模型客户端测试：用 httpx.MockTransport 和本地真 socket 模拟网关异常，不发外网请求。

流式样例照着模型网关（vLLM）的真实返回格式写：思考在 delta.reasoning，
工具参数分多块到达，最后一个 chunk 只带 usage。
"""

import json
import socket
import threading
import time

import httpx
import pytest

from margin import worker
from margin.assembly import build_llm
from margin.llm import (
    LLMCallAborted,
    LLMIncompleteStream,
    LLMTimeout,
    OpenAICompatibleClient,
    call_abort,
    observe_llm_call,
)
from margin.llm import client as llm_client
from margin.settings import Settings

TOOLS = [{"type": "function", "function": {"name": "search_docs", "parameters": {}}}]
MESSAGES = [{"role": "user", "content": "宁德时代2025年营业收入？"}]


def make_client(handler) -> OpenAICompatibleClient:
    client = OpenAICompatibleClient("http://gateway/v1", "DeepSeek", "test-key")
    client.http = httpx.Client(base_url="http://gateway/v1",
                               transport=httpx.MockTransport(handler))
    return client


def sse(*chunks: dict) -> bytes:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def delta(**fields) -> dict:
    return {"choices": [{"index": 0, "delta": fields, "finish_reason": None}]}


def test_non_stream_normalizes_reasoning_field():
    """新版 vLLM 把思考放在 reasoning 字段，统一成 LLMResponse.reasoning。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": None, "reasoning": "先查年报",
                                     "tool_calls": []}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3}})

    response = make_client(handler).chat(MESSAGES, TOOLS, 512, "auto")

    assert response.reasoning == "先查年报"
    assert response.usage["completion_tokens"] == 3


def test_stream_assembles_reasoning_and_tool_call():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(
            delta(role="assistant", content=""),
            delta(reasoning="先检索"),
            delta(reasoning="年报"),
            delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function",
                               "function": {"name": "search_docs"}}]),
            delta(tool_calls=[{"index": 0, "function": {"arguments": '{"query": "'}}]),
            delta(tool_calls=[{"index": 0, "function": {"arguments": '宁德时代"}'}}]),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 297, "completion_tokens": 66}},
        ), headers={"content-type": "text/event-stream"})

    deltas = []
    response = make_client(handler).chat(MESSAGES, TOOLS, 512, "auto",
                                         on_delta=lambda *d: deltas.append(d))

    assert requests[0]["stream"] is True
    assert requests[0]["stream_options"] == {"include_usage": True}
    assert deltas == [("reasoning", "先检索"), ("reasoning", "年报")]
    assert response.reasoning == "先检索年报"
    assert response.content is None
    assert response.tool_calls == [{"id": "call_1", "type": "function", "function": {
        "name": "search_docs", "arguments": '{"query": "宁德时代"}'}}]
    assert response.finish_reason == "tool_calls"
    assert response.usage == {"prompt_tokens": 297, "completion_tokens": 66}


def test_stream_that_runs_past_total_timeout_is_aborted():
    """网关一直在推数据、但总时长超了（例如模型反复输出停不下来）：放弃这次调用，而不是一直等。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse(delta(reasoning="想")),
                              headers={"content-type": "text/event-stream"})

    client = make_client(handler)
    client.total_timeout = -1  # 截止时间设在过去：开始前即超时

    with pytest.raises(LLMTimeout):
        client.chat(MESSAGES, TOOLS, 512, "auto", on_delta=lambda *d: None)


def two_replica_settings() -> Settings:
    return Settings(_env_file=None, llm_reasoning_effort="low", llm_base_url="http://gateway/v1",
                    alias_path="a", database_url="postgresql://x",
                    local_models={"C2": ["http://gpu0/v1", "http://gpu1/v1"]})


def test_self_trained_model_spreads_over_replicas_with_training_sampling():
    """自训模型：两个副本分到两张卡；请求按训练时的参数发（温度 0.6、开思考、单次 5000 token），
    不然测到的不是训练出来的行为。不在表里的模型照旧走网关，不带这些参数，只带设置里的思考强度。"""
    settings = two_replica_settings()
    sent = []

    def capture(client: OpenAICompatibleClient) -> OpenAICompatibleClient:
        client.http = httpx.Client(base_url=client.http.base_url, transport=httpx.MockTransport(
            lambda request: sent.append((str(request.url), json.loads(request.content)))
            or httpx.Response(200, json={"choices": [{"message": {}, "finish_reason": "stop"}]})))
        return client

    capture(build_llm(settings, "C2", replica=0)).chat(MESSAGES, TOOLS, 8192, "auto")
    capture(build_llm(settings, "C2", replica=3)).complete(MESSAGES, 2000)
    capture(build_llm(settings, "DeepSeek")).chat(MESSAGES, TOOLS, 8192, "auto")

    assert [url for url, _ in sent] == ["http://gpu0/v1/chat/completions",
                                        "http://gpu1/v1/chat/completions",
                                        "http://gateway/v1/chat/completions"]
    for _, body in sent[:2]:
        assert body["temperature"] == 0.6
        assert body["max_tokens"] == 5000
        assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert "temperature" not in sent[2][1] and sent[2][1]["max_tokens"] == 8192
    assert sent[2][1]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in sent[0][1]


def test_worker_keeps_one_client_per_replica(monkeypatch):
    """每道题的 attempt_id 都不同。直接拿它当缓存键，每道题都会新建一个客户端（连同连接池）
    且不释放；应该是网关模型全程一个客户端，自训模型每个副本一个，按序号轮流。"""
    monkeypatch.setattr(worker, "get_settings", two_replica_settings)
    worker._llm.cache_clear()
    try:
        assert worker._llm_for("DeepSeek", 11) is worker._llm_for("DeepSeek", 12)
        assert worker._llm_for("C2", 11) is worker._llm_for("C2", 13)
        assert worker._llm_for("C2", 11) is not worker._llm_for("C2", 12)
        assert worker._llm.cache_info().currsize == 3
    finally:
        worker._llm.cache_clear()


def _clear_proxies(monkeypatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def _drain_http_headers(conn: socket.socket) -> None:
    conn.settimeout(2.0)
    buf = b""
    while b"\r\n\r\n" not in buf:
        piece = conn.recv(4096)
        if not piece:
            break
        buf += piece


def test_slow_headers_abort_at_total_timeout(monkeypatch):
    """网关连上后迟迟不回响应头：到 total_timeout 准时抛 LLMTimeout，不会干等 60 秒单步读超时。"""
    _clear_proxies(monkeypatch)
    stop = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                _drain_http_headers(conn)
                stop.wait(1.0)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = OpenAICompatibleClient(f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=0.25)
    try:
        t0 = time.monotonic()
        with pytest.raises(LLMTimeout):
            client.complete(MESSAGES, 128)
        assert 0.2 <= time.monotonic() - t0 < 1.0
    finally:
        stop.set()
        client.close()
        thread.join(timeout=2.0)


def test_newline_free_body_trickle_aborts_at_deadline_and_pool_recovers(monkeypatch):
    """网关立刻回 200 头，随后每 50ms 吐几个字节但永不发换行符（旧 iter_lines 会一直攒着卡死）：
    确认客户端确实已进入响应体读取并收到多块滴水后在 total_timeout 准时掐断；
    且超时关闭半截连接后，同一个连接池的下一次正常请求（含跨包汉字与跨包 CRLF/裸 CR）照常成功。"""
    _clear_proxies(monkeypatch)
    stop = threading.Event()
    trickled = threading.Event()
    chunks_sent = 0
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]

    def serve() -> None:
        nonlocal chunks_sent
        try:
            conn1, _ = listener.accept()
            with conn1:
                conn1.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                _drain_http_headers(conn1)
                conn1.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                for _ in range(20):
                    try:
                        conn1.sendall(b"4\r\ndata\r\n")
                        chunks_sent += 1
                        if chunks_sent >= 3:
                            trickled.set()
                    except OSError:
                        break
                    if stop.wait(0.05):
                        break

            conn2, _ = listener.accept()
            with conn2:
                conn2.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                _drain_http_headers(conn2)
                c1 = json.dumps(delta(reasoning="宁德"), ensure_ascii=False).encode()
                c2 = json.dumps(delta(reasoning="时代"), ensure_ascii=False).encode()
                # 第一条用 CRLF（稍后按 2 字节拆包会把 \r 和 \n 拆进两包），第二条用裸 \r
                payload = b"data: " + c1 + b"\r\n\r\ndata: " + c2 + b"\rdata: [DONE]\r"
                head = (
                    f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    f"Content-Length: {len(payload)}\r\n\r\n"
                ).encode()
                conn2.sendall(head)
                for i in range(0, len(payload), 2):
                    conn2.sendall(payload[i : i + 2])
                    time.sleep(0.002)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = OpenAICompatibleClient(f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=0.35)
    try:
        t0 = time.monotonic()
        with pytest.raises(LLMTimeout):
            client.chat(MESSAGES, TOOLS, 128, "auto", on_delta=lambda *_: None)
        assert 0.3 <= time.monotonic() - t0 < 1.0
        assert trickled.is_set() and chunks_sent >= 3

        client.total_timeout = 3.0
        deltas = []
        resp = client.chat(MESSAGES, TOOLS, 128, "auto", on_delta=lambda *d: deltas.append(d))
        assert resp.reasoning == "宁德时代"
        assert deltas == [("reasoning", "宁德"), ("reasoning", "时代")]
    finally:
        stop.set()
        client.close()
        thread.join(timeout=2.0)


def test_slow_dns_and_multi_address_connect_share_total_deadline(monkeypatch):
    """域名解析卡住、或者一个域名解析出多个连不上的地址时，共享同一个 total_timeout，
    不会每个候选地址各等一遍超时，也不会在解析超时后继续发起连接。"""
    _clear_proxies(monkeypatch)
    connect_calls = 0

    def slow_getaddrinfo(host, port, family=0, type=0, *args):
        time.sleep(0.6)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    orig_socket = socket.socket

    class CountingSocket(orig_socket):
        def connect(self, address):
            nonlocal connect_calls
            connect_calls += 1
            return super().connect(address)

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(socket, "socket", CountingSocket)
    client = OpenAICompatibleClient("http://slow.invalid/v1", "DeepSeek", total_timeout=0.2)
    try:
        t0 = time.monotonic()
        with pytest.raises(LLMTimeout):
            client.complete(MESSAGES, 64)
        assert 0.18 <= time.monotonic() - t0 < 0.8
        assert connect_calls == 0
    finally:
        client.close()


def test_step_read_timeout_before_total_deadline_keeps_httpx_exception(monkeypatch):
    """单步读超时（早于总截止时间）仍保留 httpx.ReadTimeout，不被误判成总时长 LLMTimeout。"""
    _clear_proxies(monkeypatch)
    monkeypatch.setattr(llm_client, "READ_TIMEOUT", 0.15)
    stop = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                _drain_http_headers(conn)
                stop.wait(1.0)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = OpenAICompatibleClient(f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=3.0)
    try:
        with pytest.raises(httpx.ReadTimeout):
            client.chat(MESSAGES, TOOLS, 128, "auto", on_delta=lambda *_: None)
    finally:
        stop.set()
        client.close()
        thread.join(timeout=2.0)


def test_proxy_mounts_also_receive_deadline_backend(monkeypatch):
    """配置了 HTTP_PROXY / HTTPS_PROXY 时，代理连接池同样装上 _DeadlineBackend。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:17890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:17890")
    client = OpenAICompatibleClient("https://gateway.example/v1", "DeepSeek")
    try:
        transports = [
            t for t in [client.http._transport, *client.http._mounts.values()]
            if isinstance(t, httpx.HTTPTransport)
        ]
        assert len(transports) >= 3
        assert all(isinstance(t._pool._network_backend, llm_client._DeadlineBackend)
                   for t in transports)
    finally:
        client.close()


@pytest.mark.parametrize("send_headers", [False, True], ids=["静默等响应头", "200后静默等首字"])
def test_call_abort_interrupts_silent_gateway_within_half_second(monkeypatch, send_headers):
    """网关一字不吐（无论卡在等响应头还是 200 后静默深度思考）：
    外部中止标志置位后，_DeadlineStream 在 0.5 秒时间片内由本线程跳出并关连接，不等 60 秒读超时。"""
    _clear_proxies(monkeypatch)
    stop_server = threading.Event()
    abort_flag = threading.Event()
    entered = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                _drain_http_headers(conn)
                if send_headers:
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                    )
                entered.set()
                stop_server.wait(3.0)
        finally:
            listener.close()

    srv = threading.Thread(target=serve, daemon=True)
    srv.start()
    client = OpenAICompatibleClient(
        f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=30.0
    )

    def trigger_abort() -> None:
        assert entered.wait(2.0)
        time.sleep(0.08)
        abort_flag.set()

    aborter = threading.Thread(target=trigger_abort, daemon=True)
    aborter.start()
    t0 = time.monotonic()
    try:
        with call_abort(abort_flag.is_set), pytest.raises(LLMCallAborted):
            client.chat(MESSAGES, TOOLS, 128, "auto", on_delta=lambda *_: None)
        assert time.monotonic() - t0 < 1.2
    finally:
        stop_server.set()
        client.close()
        aborter.join(timeout=2.0)
        srv.join(timeout=2.0)


class _DelayedSSEStream(httpx.SyncByteStream):
    """按给定延迟依次吐出 SSE 帧，用于测试首字延迟（TTFT）和中途断流。"""

    def __init__(self, frames: list[tuple[float, bytes]]) -> None:
        self._frames = frames

    def __iter__(self):
        for delay, data in self._frames:
            if delay > 0:
                time.sleep(delay)
            yield data


def _sse_frame(obj: dict) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


def test_ttft_ignores_empty_role_frame_and_supports_tool_only_stream_and_non_stream():
    """流式 TTFT 从真正吐出首个思考/正文/工具块起算（忽略空 role 帧）；非流式 TTFT 为 None。"""
    tool_piece = {
        "index": 0,
        "id": "c1",
        "type": "function",
        "function": {"name": "search_docs", "arguments": "{}"},
    }

    def stream_handler(request: httpx.Request) -> httpx.Response:
        usage_chunk = {"choices": [], "usage": {"prompt_tokens": 88, "completion_tokens": 12}}
        tail_piece = {"index": 0, "function": {"arguments": ""}}
        frames = [
            (0.0, _sse_frame(delta(role="assistant", content=""))),
            (0.06, _sse_frame(delta(tool_calls=[tool_piece]))),
            # 后续块明显更晚到达：验证 TTFT 锁定在首块输出，不会被后续块覆盖成总耗时
            (0.15, _sse_frame(delta(tool_calls=[tail_piece]))),
            (0.0, _sse_frame(usage_chunk)),
            (0.0, b"data: [DONE]\n\n"),
        ]
        return httpx.Response(
            200,
            stream=_DelayedSSEStream(frames),
            headers={"content-type": "text/event-stream"},
        )

    with observe_llm_call() as obs:
        resp = make_client(stream_handler).chat(
            MESSAGES, TOOLS, 256, "auto", on_delta=lambda *_: None
        )
    assert resp.first_token_ms is not None and 45 <= resp.first_token_ms < 160
    assert obs.first_token_ms == resp.first_token_ms
    assert (obs.prompt_tokens, obs.completion_tokens) == (88, 12)

    def once_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "标题"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 5},
        })

    with observe_llm_call() as once_obs:
        once_resp = make_client(once_handler).complete(MESSAGES, 128)
    assert once_resp.first_token_ms is None
    assert once_obs.first_token_ms is None
    assert (once_obs.prompt_tokens, once_obs.completion_tokens) == (30, 5)


def test_observe_llm_call_preserves_ttft_and_usage_on_midstream_drop_and_none_before_output():
    """首字前报错时 TTFT 与 Token 保持 None；已出首字（甚至收到 usage）后缺 [DONE] 断流时，
    虽抛 LLMIncompleteStream，但观测容器仍完整保留已测得的 TTFT 和 Token。"""
    def pre_token_drop(request: httpx.Request) -> httpx.Response:
        frames = [(0.0, _sse_frame(delta(role="assistant", content="")))]
        return httpx.Response(
            200,
            stream=_DelayedSSEStream(frames),
            headers={"content-type": "text/event-stream"},
        )

    with observe_llm_call() as empty_obs, pytest.raises(LLMIncompleteStream):
        make_client(pre_token_drop).chat(MESSAGES, TOOLS, 256, "auto", on_delta=lambda *_: None)
    assert empty_obs.first_token_ms is None
    assert empty_obs.prompt_tokens is None
    assert empty_obs.completion_tokens is None

    def midstream_drop(request: httpx.Request) -> httpx.Response:
        usage_chunk = {"choices": [], "usage": {"prompt_tokens": 150, "completion_tokens": 19}}
        frames = [
            (0.05, _sse_frame(delta(reasoning="先查年报"))),
            (0.0, _sse_frame(usage_chunk)),
        ]
        return httpx.Response(
            200,
            stream=_DelayedSSEStream(frames),
            headers={"content-type": "text/event-stream"},
        )

    with observe_llm_call() as partial_obs, pytest.raises(LLMIncompleteStream):
        make_client(midstream_drop).chat(MESSAGES, TOOLS, 256, "auto", on_delta=lambda *_: None)
    assert partial_obs.first_token_ms is not None and partial_obs.first_token_ms >= 35
    assert (partial_obs.prompt_tokens, partial_obs.completion_tokens) == (150, 19)
