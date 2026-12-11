"""流式 [DONE] 终止校验与第 1 层单次调用重试测试（M3b-3）。"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from margin import semaphore as semaphore_mod
from margin.compose import compose
from margin.llm import (
    LLMIncompleteStream,
    LLMTimeout,
    OpenAICompatibleClient,
    is_retryable_for_attempt,
)
from margin.semaphore import GovernedChatModel, SlotWaitTimeout

TOOLS = [{"type": "function", "function": {"name": "search_docs", "parameters": {}}}]
MESSAGES = [{"role": "user", "content": "宁德时代2025年营业收入？"}]


class MemorySemaphore:
    """内存版信号量：在单元测试里精确观察退避睡眠期间名额是不是已经放回去了。"""

    def __init__(self, limit: int = 1) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self.held: set[str] = set()
        self._seq = 0

    def try_acquire(self, model: str) -> str | None:
        with self._lock:
            if len(self.held) >= self.limit:
                return None
            self._seq += 1
            tok = f"tok_{self._seq}"
            self.held.add(tok)
            return tok

    def release(self, model: str, token: str) -> bool:
        with self._lock:
            self.held.discard(token)
        return True


def make_governed(handler, sem: MemorySemaphore | None = None) -> GovernedChatModel:
    raw = OpenAICompatibleClient("http://gateway/v1", "DeepSeek", "test-key")
    raw.http = httpx.Client(base_url="http://gateway/v1", transport=httpx.MockTransport(handler))
    return GovernedChatModel(raw, "DeepSeek", sem or MemorySemaphore())  # type: ignore[arg-type]


def sse_chunk(delta_fields: dict) -> bytes:
    payload = {"choices": [{"index": 0, "delta": delta_fields, "finish_reason": None}]}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def test_stream_without_done_raises_incomplete_stream_and_is_not_retried(monkeypatch):
    """流式输出没见到 data: [DONE] 就断开（例如网关半路断流）：必须抛 LLMIncompleteStream，
    绝不能把半截思考或半截工具参数当成功返回，也不能原地重试。"""
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        half = sse_chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                          "function": {"name": "search_docs",
                                                       "arguments": '{"query":'}}]})
        return httpx.Response(200, content=half, headers={"content-type": "text/event-stream"})

    llm = make_governed(handler)
    with pytest.raises(LLMIncompleteStream):
        llm.chat(MESSAGES, TOOLS, 512, "auto", on_delta=lambda *_: None)
    assert calls == 1


def test_stream_error_before_done_falls_back_to_short_answer_without_retry():
    """网关先吐半截正文，再发错误和 [DONE]，撰写回答应回退到短答案。"""
    calls = 0
    sem = MemorySemaphore()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse_chunk({"content": "营业收入为"})
            + b'data: {"error":{"message":"Internal server error","code":500}}\n\n'
            + b"data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    llm = make_governed(handler, sem=sem)
    forwarded: list[str] = []
    result = compose(
        llm, "营业收入是多少？", {"name": "finalize", "submitted": ["120.50"]}, [],
        on_text=forwarded.append,
    )
    assert forwarded == ["营业收入为"]
    assert result == {"error": "LLMIncompleteStream"}
    assert calls == 1
    assert not sem.held


def test_pre_output_transient_errors_retry_and_release_slot_while_sleeping(monkeypatch):
    """还没吐出任何内容前遇到 429 / 502 / ConnectError：最多重试 3 次恢复成功；
    且退避睡眠期间本次名额已经归还，另一个并发请求能立刻借走该名额。"""
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)
    sem = MemorySemaphore(limit=1)
    calls = 0
    sleeping_in_backoff = threading.Event()
    borrowed_during_sleep = False

    orig_retry_delay = semaphore_mod._retry_delay

    def observe_slot_during_backoff(exc: Exception, retry_no: int) -> float | None:
        nonlocal borrowed_during_sleep
        # _retry_delay 被调用时，_call_once 的 finally 必须已经把名额退回去了
        tok = sem.try_acquire("DeepSeek")
        if tok is not None:
            borrowed_during_sleep = True
            sem.release("DeepSeek", tok)
        sleeping_in_backoff.set()
        return orig_retry_delay(exc, retry_no)

    monkeypatch.setattr(semaphore_mod, "_retry_delay", observe_slot_during_backoff)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.02"})
        if calls == 2:
            return httpx.Response(502)
        if calls == 3:
            raise httpx.ConnectError("connection refused", request=request)
        body = sse_chunk({"reasoning": "重试成功"}) + b"data: [DONE]\n\n"
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    llm = make_governed(handler, sem=sem)
    deltas = []
    resp = llm.chat(MESSAGES, TOOLS, 512, "auto", on_delta=lambda *d: deltas.append(d))

    assert calls == 4
    assert sleeping_in_backoff.is_set() and borrowed_during_sleep is True
    assert resp.reasoning == "重试成功"
    assert deltas == [("reasoning", "重试成功")]
    assert sem.held == set()


class MidStreamDrop(httpx.SyncByteStream):
    """先吐出一块分片，再模拟网络中断抛 ReadError。"""

    def __init__(self, first_chunk: bytes, request: httpx.Request) -> None:
        self.first_chunk = first_chunk
        self.request = request

    def __iter__(self):
        yield self.first_chunk
        raise httpx.ReadError("connection reset mid-stream", request=self.request)


def test_error_after_streaming_starts_is_never_retried(monkeypatch):
    """一旦已经开始读 200 流式正文（哪怕只发了不触发 on_delta 的 tool_calls 分片），
    中途断线也绝不重试，避免前端收到重复文字或状态错乱。"""
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)

    for first in (
        sse_chunk({"reasoning": "半截思考"}),
        sse_chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                   "function": {"name": "search_docs", "arguments": ""}}]}),
    ):
        calls = 0

        def handler(request: httpx.Request, chunk: bytes = first) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                stream=MidStreamDrop(chunk, request),
                headers={"content-type": "text/event-stream"},
            )

        llm = make_governed(handler)
        with pytest.raises(httpx.ReadError):
            llm.chat(MESSAGES, TOOLS, 512, "auto", on_delta=lambda *_: None)
        assert calls == 1


def test_retry_stops_at_three_retries_and_fails_fast_on_long_retry_after(monkeypatch):
    """持续 503 最多试 1 + 3 = 4 次；若 Retry-After 超过 60 秒（含日期格式），快速失败不死等。"""
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)
    calls = 0

    def always_503(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    llm = make_governed(always_503)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        llm.complete(MESSAGES, 128)
    assert exc_info.value.response.status_code == 503
    assert calls == 4

    long_calls = 0
    far_future = format_datetime(datetime.now(UTC) + timedelta(seconds=180), usegmt=True)

    def long_429(request: httpx.Request) -> httpx.Response:
        nonlocal long_calls
        long_calls += 1
        return httpx.Response(429, headers={"Retry-After": far_future})

    llm_long = make_governed(long_429)
    with pytest.raises(httpx.HTTPStatusError):
        llm_long.complete(MESSAGES, 128)
    assert long_calls == 1


def test_is_retryable_for_attempt_accepts_only_transient_upstream_failures():
    """M4-4 整题自动重试判定：只放行上游模型临时故障，拦住鉴权/配置错、等牌超时与未确认退牌异常。"""
    req = httpx.Request("POST", "http://gateway/v1/chat/completions")

    def http_err(code: int) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            str(code), request=req, response=httpx.Response(code, request=req)
        )

    for transient in (
        LLMTimeout("180s cap"),
        LLMIncompleteStream("missing [DONE]"),
        httpx.ReadTimeout("60s silent", request=req),
        httpx.ConnectError("refused", request=req),
        httpx.RemoteProtocolError("eof", request=req),
        http_err(408),
        http_err(429),
        http_err(500),
        http_err(502),
        http_err(503),
        http_err(504),
    ):
        assert is_retryable_for_attempt(transient) is True

    unreleased = LLMTimeout("redis down while releasing")
    unreleased._slot_not_released = True  # type: ignore[attr-defined]
    for permanent in (
        SlotWaitTimeout("queued 600s"),
        unreleased,
        http_err(400),
        http_err(401),
        http_err(403),
        http_err(404),
        http_err(422),
        FileNotFoundError("/data/blocks.jsonl"),
        ValueError("bad config"),
    ):
        assert is_retryable_for_attempt(permanent) is False
