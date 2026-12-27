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
    LLMCallRecord,
    LLMIncompleteStream,
    LLMTimeout,
    OpenAICompatibleClient,
    is_retryable_for_attempt,
    llm_call_scope,
)
from margin.semaphore import GovernedChatModel, SlotWaitCancelled, SlotWaitTimeout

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
        llm, "营业收入是多少？", {"name": "finalize", "submitted": ["120.50"]}, [], None,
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


def test_governed_model_releases_slot_before_on_call_and_skips_pre_http_aborts(monkeypatch):
    """M5-2 记账顺序与重试序号：
    1. on_call 执行时并发名额必须已经归还（PG 写库绝不拖长名额占用）；
    2. 429 重试与流式半截断流各自生成独立账单（保留 wait_ms、重试序号与断流前 TTFT）；
    3. 排队期取消或借牌后租约已失权时未真正发起 HTTP 请求，不记假调用。"""
    import time

    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)

    class DelayedFreeSemaphore(MemorySemaphore):
        """在调用方第一次抢牌撞满时才启动 50ms 归还计时，避免客户端初始化耗时影响 wait_ms 断言。"""

        def __init__(self) -> None:
            super().__init__(limit=1)
            self._scheduled = False

        def try_acquire(self, model: str) -> str | None:
            tok = super().try_acquire(model)
            if tok is None and not self._scheduled and self.held:
                self._scheduled = True
                held = next(iter(self.held))
                threading.Timer(0.05, lambda: self.release(model, held)).start()
            return tok

    sem = DelayedFreeSemaphore()
    assert sem.try_acquire("DeepSeek") is not None

    records: list[LLMCallRecord] = []
    held_snapshots: list[int] = []
    calls = 0

    def record_cb(rec: LLMCallRecord) -> None:
        held_snapshots.append(len(sem.held))
        records.append(rec)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        usage = b'data: {"choices":[],"usage":{"prompt_tokens":120,"completion_tokens":16}}\n\n'
        body = sse_chunk({"reasoning": "半截思考"}) + usage  # 故意缺 [DONE]
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    raw = OpenAICompatibleClient("http://gateway/v1", "DeepSeek", "test-key")
    raw.http = httpx.Client(base_url="http://gateway/v1", transport=httpx.MockTransport(handler))
    llm = GovernedChatModel(raw, "DeepSeek", sem, on_call=record_cb)  # type: ignore[arg-type]

    with llm_call_scope("harness", step_no=2, turn_retry=1), pytest.raises(LLMIncompleteStream):
        llm.chat(MESSAGES, TOOLS, 256, "auto", on_delta=lambda *_: None)

    assert held_snapshots == [0, 0]  # 两次记账回调触发时，名额均已先行归还
    assert len(records) == 2
    first, second = records
    assert (first.purpose, first.step_no, first.turn_retry, first.http_retry, first.status) == (
        "harness", 2, 1, 0, "llm_http_429",
    )
    assert first.wait_ms >= 30
    assert (first.first_token_ms, first.prompt_tokens, first.completion_tokens) == (
        None, None, None,
    )
    second_key = (
        second.purpose, second.step_no, second.turn_retry, second.http_retry, second.status
    )
    assert second_key == ("harness", 2, 1, 1, "LLMIncompleteStream")
    assert second.first_token_ms is not None
    assert (second.prompt_tokens, second.completion_tokens) == (120, 16)

    # 借到名额后复核租约失败、或排队期即取消：未发 HTTP 请求，不写假账单
    records.clear()
    calls_before = calls
    lost_llm = GovernedChatModel(
        raw, "DeepSeek", sem, verify_lease=lambda: False, on_call=record_cb  # type: ignore[arg-type]
    )
    with pytest.raises(semaphore_mod.LeaseLost):
        lost_llm.complete(MESSAGES, 64)

    stop = threading.Event()
    stop.set()
    stopped_llm = GovernedChatModel(
        raw, "DeepSeek", sem, stop_event=stop, on_call=record_cb  # type: ignore[arg-type]
    )
    with pytest.raises(SlotWaitCancelled):
        stopped_llm.complete(MESSAGES, 64)

    # 已进入 fn() 但在真正发起 HTTP 前被截止时间/取消拦下（如 total_timeout <= 0）：也不记假账单
    pre_send_raw = OpenAICompatibleClient("http://gateway/v1", "DeepSeek", total_timeout=-1)
    pre_send_llm = GovernedChatModel(
        pre_send_raw, "DeepSeek", sem, on_call=record_cb  # type: ignore[arg-type]
    )
    with pytest.raises(LLMTimeout):
        pre_send_llm.complete(MESSAGES, 64)
    time.sleep(0.01)
    assert calls == calls_before
    assert records == []


def test_ledger_callback_error_never_masks_response_or_original_error_or_unreleased_flag(
    monkeypatch,
):
    """M5-2 容错边界：写账本抛异常时，既不能弄丢已成功的模型回复，也不能覆盖原始网关异常和
    `_slot_not_released` 未退牌标记（防止 Redis 退牌失败时误进入重试多占名额）。"""
    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)

    def broken_on_call(_rec: LLMCallRecord) -> None:
        raise RuntimeError("pg connection dropped")

    ok_body = {"choices": [{"message": {"content": "正常回复"}, "finish_reason": "stop"}]}
    raw_ok = OpenAICompatibleClient("http://gateway/v1", "DeepSeek")
    raw_ok.http = httpx.Client(
        base_url="http://gateway/v1",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=ok_body)),
    )
    sem_ok = MemorySemaphore(limit=1)
    llm_ok = GovernedChatModel(
        raw_ok, "DeepSeek", sem_ok, on_call=broken_on_call  # type: ignore[arg-type]
    )
    resp = llm_ok.complete(MESSAGES, 64)
    assert resp.content == "正常回复"
    assert sem_ok.held == set()

    class UnreleasingSemaphore(MemorySemaphore):
        def release(self, model: str, token: str) -> bool:
            return False

    calls_429 = 0

    def handler_429(_r: httpx.Request) -> httpx.Response:
        nonlocal calls_429
        calls_429 += 1
        return httpx.Response(429)

    raw_429 = OpenAICompatibleClient("http://gateway/v1", "DeepSeek")
    raw_429.http = httpx.Client(
        base_url="http://gateway/v1", transport=httpx.MockTransport(handler_429)
    )
    llm_429 = GovernedChatModel(
        raw_429, "DeepSeek", UnreleasingSemaphore(limit=2), on_call=broken_on_call  # type: ignore[arg-type]
    )
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        llm_429.complete(MESSAGES, 64)
    assert exc_info.value.response.status_code == 429
    assert getattr(exc_info.value, "_slot_not_released", False) is True
    assert calls_429 == 1
