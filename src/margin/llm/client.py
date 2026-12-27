"""OpenAI 兼容的聊天接口客户端。

DeepSeek 官方 API、vLLM 部署的自训模型、LM Studio 都实现了同一套 /v1/chat/completions 接口，
所以一个客户端就能接所有模型，只需换 base_url 和 model。

思考过程（CoT）的字段名各家不同：DeepSeek / 旧版 vLLM 用 reasoning_content，新版 vLLM 用 reasoning。
这里统一成 LLMResponse.reasoning，Harness 不需要关心是哪家模型。

两个入口：
    chat()      Harness 用，带十个工具的说明，模型每轮调用一个工具；
    complete()  不带工具，模型直接写文字：理解题目、撰写回答（M2.5，同一个模型、独立的提示词）。

两种调用方式，返回的 LLMResponse 完全一样：
    非流式：等模型全部生成完，一次拿到整条回复。
    流式（传 on_delta）：服务端用 SSE 一小块一小块地推，每来一块思考 / 正文就回调一次，
    前端因此能“逐字”显示思考过程；工具调用的参数也是分块来的，在这里拼完整再返回。

超时（D18、M3b-1）：模型网关偶尔会“挂住”不返回，或者慢吞吞滴水输出。
    连接     10 秒连不上就放弃
    单步读   流式时 60 秒收不到任何数据就放弃
    总时长   180 秒硬截止（实测单轮最长 120 秒，留了余量），且必须早于 Redis 并发名额的 210 秒寿命
    为什么不能只靠 httpx.Timeout + response.iter_lines()：
        1. httpcore 每次底层 recv / send 前都会把 socket 超时重设成固定的单步值（60 秒），
           只要对端每 50 秒收发 1 个字节，单次操作永远不超时；
        2. 域名解析和多地址依次试连默认不共享同一个倒计时；
        3. 如果吐出的字节里一直没有换行符，iter_lines() 会在内部一直攒着不往下交，
           外层 for 循环里的截止时间检查根本执行不到。
    所以这里给底层 httpcore 换上 _DeadlineBackend：域名解析、多地址建连、TLS 握手、每次 send / recv
    都按当前这次调用的剩余总时长实时裁剪超时，并改用 iter_bytes() 增量切行——
    不管卡在哪个阶段，到 180 秒准时掐断关闭连接。
"""

from __future__ import annotations

import json
import logging
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, TypeVar

import httpcore
import httpx
from httpcore._backends.sync import TLSinTLSStream
from httpcore._utils import is_socket_readable

log = logging.getLogger(__name__)

# 流式回调：on_delta(kind, text)，kind 是 "reasoning"（思考）或 "content"（正文）
OnDelta = Callable[[str, str], None]

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60
TOTAL_TIMEOUT = 180
ABORT_POLL_SECONDS = 0.5  # 挂载外部停止检查时，静默等待可读的分片轮询步长（本线程安全断流）

T = TypeVar("T")

# 当前线程这次模型调用的 (截止时刻 monotonic, 配置的总时长秒数)。
# 放在 ContextVar 而不是绑在连接上：keep-alive 连接会被不同线程、不同次调用复用
# （例如 worker 里主线程和理解题目的后台线程共用同一个 Client），每次调用只受自己那 180 秒约束。
_call_deadline: ContextVar[tuple[float, float] | None] = ContextVar("_call_deadline", default=None)
# 当前线程这次调用的中断检查回调（返回真值或直接抛 LeaseLost / AttemptDeadlineExceeded 即断开连接）
_call_abort: ContextVar[Callable[[], Any] | None] = ContextVar("_call_abort", default=None)
# 当前线程单次 HTTP 模型调用的观测容器（即使流在中途断流抛错，外层也能读到已测得的 TTFT 和 usage）
_call_observation: ContextVar[LLMCallObservation | None] = ContextVar(
    "_call_observation", default=None
)
# 当前线程发起模型调用时的业务阶段归属（understand / harness / compose + 轮次与单轮重做序号）
_call_scope: ContextVar[LLMCallScope | None] = ContextVar("_call_scope", default=None)


class LLMTimeout(Exception):
    """一次模型调用超过了总时长上限。"""


class LLMCallAborted(Exception):
    """模型调用收到外部中止信号（租约已被取代、整题超时或用户取消），在本线程主动断开连接。"""


class LLMIncompleteStream(Exception):
    """模型在流中报错，或流在 `data: [DONE]` 前断开（半截输出不能当成功返回）。"""


RETRYABLE_STATUS = {429, 502, 503}
ATTEMPT_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def is_retryable_for_attempt(exc: Exception) -> bool:
    """判断主循环最终抛出的异常是否属于“上游模型临时故障”，可触发第 2 层整次自动重试（M4-4）。

    只放行临时性的模型调用故障，绝不把 401/403/404 配置错误、600s 排队等牌超时（SlotWaitTimeout）、
    语料缺失或未确认归还并发名额（_slot_not_released）的异常拿去重跑。
    """
    if getattr(exc, "_slot_not_released", False):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in ATTEMPT_RETRYABLE_STATUS
    return isinstance(
        exc,
        (
            LLMTimeout,
            LLMIncompleteStream,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    )


def is_retryable_before_output(exc: Exception) -> bool:
    """判断这次调用报错能不能做第 1 层单次重试（PLAN §5.10 M3b-3）。

    只允许“网关还没开始生成正文”的临时错误：
        1. 网关明确返回忙或上游暂不可用：HTTP 429 / 502 / 503；
        2. 还没收到响应头就连接失败：ConnectError / ConnectTimeout / PoolTimeout，
           或复用连接在对端已关闭、尚未返回响应头（RemoteProtocolError）。
    一旦已经收到 200 响应头进入读取响应体阶段（_after_response_start=True），一律不重试。
    """
    if getattr(exc, "_after_response_start", False):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS
    return isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.RemoteProtocolError,
            httpx.ReadError,
        ),
    )


def not_billed(exc: Exception) -> bool:
    """接口还没开始处理就失败了（拒绝了请求，或者根本没连上），不收费。"""
    return isinstance(
        exc, (httpx.HTTPStatusError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


@contextmanager
def call_deadline(deadline: float, total_timeout: float) -> Iterator[None]:
    """由外层治理层（如信号量借牌时刻）先行锚定本次调用的最晚截止时间。"""
    token = _call_deadline.set((deadline, total_timeout))
    try:
        yield
    finally:
        _call_deadline.reset(token)


@contextmanager
def call_abort(check: Callable[[], Any]) -> Iterator[None]:
    """注册当前线程本次 HTTP 调用的中断检查函数：既在数据块检查，也在静默等待时每 0.5 秒检查。"""
    token = _call_abort.set(check)
    try:
        yield
    finally:
        _call_abort.reset(token)


@dataclass
class LLMCallObservation:
    """单次 HTTP 模型调用的实时观测数据（M5-1）。

    为什么不直接只靠 LLMResponse 返回：
        流式请求可能在吐出首字甚至收到 usage 块后、见到 `data: [DONE]` 前突然断流或被取消，
        此时客户端会抛异常而不返回 LLMResponse。把观测容器挂在本次调用的 ContextVar 上，
        外层记账器即使在异常分支里也能读到这次失败调用已经测得的首字延迟（TTFT）与 Token 数。
    """

    first_token_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # None = 非 HTTP 客户端假模型；False = 尚未进入实际发包阶段；True = 已开始发起请求
    dispatched: bool | None = None

    def record_usage(self, usage: dict[str, Any] | None) -> None:
        """从网关 usage 字段提取整数 Token 数；未返回或缺失的字段保持 None。"""
        if not isinstance(usage, dict):
            return
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if isinstance(prompt, int) and not isinstance(prompt, bool):
            self.prompt_tokens = prompt
        if isinstance(completion, int) and not isinstance(completion, bool):
            self.completion_tokens = completion


def current_llm_call_observation() -> LLMCallObservation | None:
    """获取当前线程正在执行的单次模型调用观测容器（未处于调用内时为 None）。"""
    return _call_observation.get()


@contextmanager
def observe_llm_call() -> Iterator[LLMCallObservation]:
    """为单次 HTTP 模型调用创建独立的线程内观测容器（每次重试都应新建一个，互不串写）。"""
    obs = LLMCallObservation()
    token = _call_observation.set(obs)
    try:
        yield obs
    finally:
        _call_observation.reset(token)


@dataclass(frozen=True)
class LLMCallScope:
    """当前线程发起模型调用时的业务归属（通过 ContextVar 透传，不改动 ChatModel 接口签名）。"""

    # understand / harness / compose / plan / evidence / draft / review（单测直接调用时默认 direct）
    purpose: str = "direct"
    item_no: int = 0  # 深度调研的第几项；0 = 主流程
    step_no: int | None = None
    turn_retry: int = 0


@dataclass(frozen=True)
class LLMCallRecord:
    """一次已真实发起的模型 HTTP 调用账单（M5-2 由治理层在归还并发名额后交给回调落库）。"""

    purpose: str
    step_no: int | None
    turn_retry: int
    http_retry: int
    model: str
    started_at: datetime
    wait_ms: int
    first_token_ms: int | None
    duration_ms: int
    prompt_tokens: int | None
    completion_tokens: int | None
    status: str


def current_llm_call_scope() -> LLMCallScope:
    """读取当前线程的模型调用阶段归属；未显式标记时返回默认 direct。"""
    return _call_scope.get() or LLMCallScope()


@contextmanager
def llm_call_scope(
    purpose: str, *, item_no: int | None = None, step_no: int | None = None, turn_retry: int = 0
) -> Iterator[None]:
    """在当前执行线程内标记接下来发起的模型调用归属（退出时自动恢复原值）。

    item_no 不传就沿用外层的：子 Agent 在外面标一次第几项，里面每一轮只管标自己是第几轮。
    """
    if item_no is None:
        item_no = current_llm_call_scope().item_no
    token = _call_scope.set(LLMCallScope(purpose, item_no, step_no, turn_retry))
    try:
        yield
    finally:
        _call_scope.reset(token)


def build_llm_call_record(
    *,
    model: str,
    started_at: datetime,
    wait_ms: int,
    duration_ms: int,
    obs: LLMCallObservation,
    http_retry: int = 0,
    response: LLMResponse | None = None,
    error: Exception | None = None,
) -> LLMCallRecord:
    """根据当前线程归属、单次 HTTP 观测容器与响应/异常组装一条不可变账单记录。"""
    scope = current_llm_call_scope()
    first_token_ms = obs.first_token_ms
    if response is not None:
        if response.first_token_ms is not None:
            first_token_ms = response.first_token_ms
        obs.record_usage(response.usage)
    status = "ok" if error is None else describe_error(error)
    return LLMCallRecord(
        purpose=scope.purpose,
        step_no=scope.step_no,
        turn_retry=scope.turn_retry,
        http_retry=http_retry,
        model=model,
        started_at=started_at,
        wait_ms=wait_ms,
        first_token_ms=first_token_ms,
        duration_ms=duration_ms,
        prompt_tokens=obs.prompt_tokens,
        completion_tokens=obs.completion_tokens,
        status=status,
    )


@dataclass
class LLMResponse:
    content: str | None  # 模型的可见回复（调用工具时通常为空）
    reasoning: str | None  # 思考过程，没有就是 None
    # [{"id", "type": "function", "function": {"name", "arguments"}}]
    tool_calls: list[dict[str, Any]]
    usage: dict[str, Any] = field(default_factory=dict)  # prompt_tokens / completion_tokens
    finish_reason: str | None = None
    first_token_ms: int | None = None  # 流式首字延迟（毫秒）；非流式调用为 None


class ChatModel(Protocol):
    """Harness 和 worker 只依赖这个接口。测试里用 FakeLLM 实现它，不需要真的调模型。"""

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
             max_tokens: int, tool_choice: str,
             on_delta: OnDelta | None = None) -> LLMResponse: ...

    def complete(self, messages: list[dict[str, Any]], max_tokens: int,
                 on_delta: OnDelta | None = None) -> LLMResponse: ...


def _check_abort() -> None:
    check = _call_abort.get()
    if check is not None and check():
        raise LLMCallAborted("模型调用已中止")


def _check_deadline(deadline: float, total_timeout: float) -> None:
    _check_abort()
    if time.monotonic() >= deadline:
        raise LLMTimeout(f"模型调用超过 {total_timeout} 秒")


def _recv_interruptible(
    sock: socket.socket,
    max_bytes: int,
    effective: float | None,
    timeout_cls: type[httpcore.TimeoutException],
) -> bytes:
    """支持 0.5 秒分片中止检查的本线程安全读取。

    为什么不从监督者后台线程直接调 sock.close()：
        在 Python / OpenSSL 里跨线程关闭正在 SSL_read 的 SSLSocket 存在崩溃与描述符复用风险。
        改为在读线程自己用 selector 按 0.5 秒时间片等可读性，网关静默时也能在 0.5 秒内由本线程跳出，
        沿着 with self.http.stream(...) 正常关闭连接并在 finally 归还 Redis 并发名额。
    """
    _check_abort()
    if _call_abort.get() is None:
        try:
            sock.settimeout(effective)
            return sock.recv(max_bytes)
        except TimeoutError as exc:
            raise timeout_cls from exc
        except OSError as exc:
            raise httpcore.ReadError from exc

    step_deadline = None if effective is None else time.monotonic() + effective
    while True:
        _check_abort()
        if step_deadline is None:
            slice_timeout = ABORT_POLL_SECONDS
        else:
            left = step_deadline - time.monotonic()
            if left <= 0:
                raise timeout_cls
            slice_timeout = min(ABORT_POLL_SECONDS, left)

        has_buffered_tls = isinstance(sock, ssl.SSLSocket) and sock.pending() > 0
        if not has_buffered_tls:
            with selectors.DefaultSelector() as selector:
                selector.register(sock, selectors.EVENT_READ)
                ready = selector.select(slice_timeout)
            if not ready:
                if step_deadline is not None and time.monotonic() >= step_deadline:
                    raise timeout_cls
                continue
            _check_abort()
            if step_deadline is not None:
                left = step_deadline - time.monotonic()
                if left <= 0:
                    raise timeout_cls
                slice_timeout = min(ABORT_POLL_SECONDS, left)

        try:
            sock.settimeout(slice_timeout)
            return sock.recv(max_bytes)
        except TimeoutError as exc:
            if step_deadline is not None and time.monotonic() >= step_deadline:
                raise timeout_cls from exc
            continue
        except OSError as exc:
            raise httpcore.ReadError from exc


def _run_with_deadline(timeout: float | None, fn: Callable[[float | None], T]) -> T:
    """在单次网络操作前把超时裁剪到“距离总截止时间的剩余秒数”。

    一旦这次操作因超时抛错：
        - 是被总截止压短导致超时的（clamped 或当前已过 deadline）-> 转成 LLMTimeout；
        - 离总截止还早（如总限 180 秒，建连满 10 秒超时）-> 原样保留 ConnectTimeout / ReadTimeout。
    """
    state = _call_deadline.get()
    if state is None:
        return fn(timeout)
    deadline, total_timeout = state
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LLMTimeout(f"模型调用超过 {total_timeout} 秒")
    clamped = timeout is None or remaining <= timeout
    effective = remaining if clamped else timeout
    try:
        return fn(effective)
    except httpcore.TimeoutException as exc:
        if clamped or time.monotonic() >= deadline:
            raise LLMTimeout(f"模型调用超过 {total_timeout} 秒") from exc
        raise


class _DeadlineTLSinTLSStream(TLSinTLSStream):
    """HTTPS 代理之上再走 HTTPS 时，内层每次握手和读写循环同样按总截止时间重算剩余秒数。"""

    def __init__(
        self,
        sock: socket.socket,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self._step_timeout = timeout
        self._timeout_cls: type[httpcore.TimeoutException] = httpcore.ConnectTimeout
        super().__init__(sock, ssl_context, server_hostname=server_hostname, timeout=timeout)

    def _perform_io(self, func: Callable[..., Any]) -> Any:
        while True:
            errno = None
            try:
                ret = func()
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError) as exc:
                errno = exc.errno
            out = self._outgoing.read()
            if out:
                view = memoryview(out)
                while view:
                    n = _run_with_deadline(
                        self._step_timeout, lambda t, data=view: self._send_once(data, t)
                    )
                    view = view[n:]
            if errno == ssl.SSL_ERROR_WANT_READ:
                buf = _run_with_deadline(self._step_timeout, self._recv_once)
                if buf:
                    self._incoming.write(buf)
                else:
                    self._incoming.write_eof()
            if errno is None:
                return ret

    def _send_once(self, data: memoryview, timeout: float | None) -> int:
        try:
            self._sock.settimeout(timeout)
            return self._sock.send(data)
        except TimeoutError as exc:
            raise self._timeout_cls from exc

    def _recv_once(self, timeout: float | None) -> bytes:
        return _recv_interruptible(self._sock, self.TLS_RECORD_SIZE, timeout, self._timeout_cls)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self._step_timeout = timeout
        self._timeout_cls = httpcore.ReadTimeout
        try:
            return super().read(max_bytes, timeout=timeout)
        except OSError as exc:
            raise httpcore.ReadError from exc

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._step_timeout = timeout
        self._timeout_cls = httpcore.WriteTimeout
        try:
            super().write(buffer, timeout=timeout)
        except OSError as exc:
            raise httpcore.WriteError from exc


class _DeadlineStream(httpcore.NetworkStream):
    """直接包住底层 socket：每次 recv、每次部分 send 和 TLS 握手前都重算总截止剩余时间。"""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return _run_with_deadline(
            timeout,
            lambda effective: _recv_interruptible(
                self._sock, max_bytes, effective, httpcore.ReadTimeout
            ),
        )

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        view = memoryview(buffer)
        while view:
            def send_once(effective: float | None, data: memoryview = view) -> int:
                try:
                    self._sock.settimeout(effective)
                    return self._sock.send(data)
                except TimeoutError as exc:
                    raise httpcore.WriteTimeout from exc
                except OSError as exc:
                    raise httpcore.WriteError from exc

            sent = _run_with_deadline(timeout, send_once)
            view = view[sent:]

    def close(self) -> None:
        self._sock.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        # 无论进入握手前已超时、还是握手途中失败，都要关掉底层 TCP 连接，防止泄漏文件描述符
        try:
            if isinstance(self._sock, ssl.SSLSocket):
                try:
                    return _DeadlineTLSinTLSStream(
                        self._sock, ssl_context, server_hostname=server_hostname, timeout=timeout
                    )
                except TimeoutError as exc:
                    raise httpcore.ConnectTimeout from exc
                except OSError as exc:
                    raise httpcore.ConnectError from exc

            def handshake(effective: float | None) -> ssl.SSLSocket:
                try:
                    self._sock.settimeout(effective)
                    return ssl_context.wrap_socket(self._sock, server_hostname=server_hostname)
                except TimeoutError as exc:
                    raise httpcore.ConnectTimeout from exc
                except OSError as exc:
                    raise httpcore.ConnectError from exc

            return _DeadlineStream(_run_with_deadline(timeout, handshake))
        except BaseException:
            self.close()
            raise

    def get_extra_info(self, info: str) -> Any:
        if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket):
            return self._sock._sslobj
        if info == "client_addr":
            return self._sock.getsockname()
        if info == "server_addr":
            return self._sock.getpeername()
        if info == "socket":
            return self._sock
        if info == "is_readable":
            return is_socket_readable(self._sock)
        return None


def _resolve_addrinfo(host: str, port: int, timeout: float | None) -> list[Any]:
    """带超时上限的域名解析：getaddrinfo 本身不支持 socket 超时，用守护线程限制等待时长。"""
    result: list[Any] = []
    error: list[BaseException] = []
    done = threading.Event()

    def lookup() -> None:
        try:
            result.extend(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except BaseException as exc:
            error.append(exc)
        finally:
            done.set()

    if timeout is None:
        lookup()
    else:
        threading.Thread(target=lookup, daemon=True).start()
        if not done.wait(timeout):
            raise httpcore.ConnectTimeout("DNS resolution timed out")
    if error:
        if isinstance(error[0], OSError):
            raise httpcore.ConnectError(str(error[0])) from error[0]
        raise error[0]
    if not result:
        raise httpcore.ConnectError("getaddrinfo returned an empty list")
    return result


class _DeadlineBackend(httpcore.SyncBackend):
    """域名解析和多个候选地址依次试连共享同一个总截止时间，建连后返回 _DeadlineStream。"""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        options = list(socket_options or [])
        infos = _run_with_deadline(timeout, lambda t: _resolve_addrinfo(host, port, t))
        last_exc: Exception | None = None
        for af, socktype, proto, _, sockaddr in infos:
            sock: socket.socket | None = None
            try:
                def connect_one(
                    effective: float | None,
                    family: Any = af,
                    stype: Any = socktype,
                    protocol: int = proto,
                    addr: Any = sockaddr,
                ) -> socket.socket:
                    s = socket.socket(family, stype, protocol)
                    try:
                        for opt in options:
                            s.setsockopt(*opt)
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        if local_address is not None:
                            s.bind((local_address, 0))
                        s.settimeout(effective)
                        s.connect(addr)
                        return s
                    except TimeoutError as exc:
                        s.close()
                        raise httpcore.ConnectTimeout from exc
                    except OSError as exc:
                        s.close()
                        raise httpcore.ConnectError from exc
                    except BaseException:
                        s.close()
                        raise

                sock = _run_with_deadline(timeout, connect_one)
                return _DeadlineStream(sock)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        options = list(socket_options or [])

        def connect_uds(effective: float | None) -> socket.socket:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
            try:
                for opt in options:
                    s.setsockopt(*opt)
                s.settimeout(effective)
                s.connect(path)
                return s
            except TimeoutError as exc:
                s.close()
                raise httpcore.ConnectTimeout from exc
            except OSError as exc:
                s.close()
                raise httpcore.ConnectError from exc
            except BaseException:
                s.close()
                raise

        return _DeadlineStream(_run_with_deadline(timeout, connect_uds))


def _install_deadline_backend(client: httpx.Client) -> None:
    """把 httpx 默认建好的连接池网络后端替换成 _DeadlineBackend。

    不直接给 httpx.Client 传 transport=...：httpx 在显式传入 transport 时会关闭环境变量代理
    （HTTP_PROXY / HTTPS_PROXY）；让它先按默认流程建好传输层和代理挂载，再换底层 backend，
    代理和证书配置都原样保留。
    """
    backend = _DeadlineBackend()
    for transport in [client._transport, *client._mounts.values()]:
        if isinstance(transport, httpx.HTTPTransport):
            transport._pool._network_backend = backend


def _iter_sse_lines(
    response: httpx.Response, deadline: float, total_timeout: float
) -> Iterator[str]:
    """用 iter_bytes 增量切行（支持 LF、CRLF 和裸 CR）：
    既防无换行慢速滴水卡住 iter_lines，又保证多字节 UTF-8 汉字和 CRLF 跨包时不会拆坏。"""
    buf = bytearray()
    pending_cr = False
    for chunk in response.iter_bytes():
        _check_deadline(deadline, total_timeout)
        if not chunk:
            continue
        if pending_cr:
            pending_cr = False
            if chunk.startswith(b"\n"):
                chunk = chunk[1:]
                if not chunk:
                    continue
        if chunk.endswith(b"\r"):
            pending_cr = True
            # 末尾的 \r 已经是一行的结束；若下一包紧跟 \n，会在上面吃掉，不会多出空行
            chunk = chunk[:-1] + b"\n"
        chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if b"\n" not in chunk:
            buf.extend(chunk)
            continue
        buf.extend(chunk)
        parts = buf.split(b"\n")
        buf = bytearray(parts.pop())  # 末尾还没遇到换行符的半行留到下一包继续拼
        for raw_line in parts:
            _check_deadline(deadline, total_timeout)
            yield raw_line.decode("utf-8")
    _check_deadline(deadline, total_timeout)
    if buf:
        yield bytes(buf).decode("utf-8")


def _delta_has_output(delta: dict[str, Any]) -> bool:
    """判断流式 delta 是否已经包含模型生成的首个有效片段（忽略开头的空 role 帧）。"""
    if delta.get("reasoning_content") or delta.get("reasoning") or delta.get("content"):
        return True
    for piece in delta.get("tool_calls") or []:
        fn = piece.get("function") or {}
        if piece.get("id") or fn.get("name") or fn.get("arguments"):
            return True
    return False


class OpenAICompatibleClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", *,
                 total_timeout: float = TOTAL_TIMEOUT,
                 extra_body: dict[str, Any] | None = None,
                 parallel_tools: bool = False) -> None:
        self.model = model
        self.parallel_tools = parallel_tools  # 允许一轮给出多个工具调用
        self.total_timeout = total_timeout
        # extra_body 用来传各家特有参数，例如 vLLM 的
        # {"chat_template_kwargs": {"enable_thinking": true}}
        self.extra_body = extra_body or {}
        self.http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=httpx.Timeout(total_timeout, connect=CONNECT_TIMEOUT),
        )
        _install_deadline_backend(self.http)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
             max_tokens: int, tool_choice: str,
             on_delta: OnDelta | None = None) -> LLMResponse:
        body = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "parallel_tool_calls": self.parallel_tools,
            "max_tokens": max_tokens,
            **self.extra_body,
        }
        return self._send(body, on_delta)

    def complete(self, messages: list[dict[str, Any]], max_tokens: int,
                 on_delta: OnDelta | None = None) -> LLMResponse:
        """不带工具的调用：请求里没有 tools，模型的回复就是 content 里的文字。"""
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                **self.extra_body}
        return self._send(body, on_delta)

    def _send(self, body: dict[str, Any], on_delta: OnDelta | None) -> LLMResponse:
        obs = _call_observation.get()
        if obs is not None:
            obs.dispatched = False
        outer = _call_deadline.get()
        budget = self.total_timeout if outer is None else min(self.total_timeout, outer[1])
        if budget <= 0:
            raise LLMTimeout(f"模型调用超过 {budget} 秒")
        deadline = time.monotonic() + self.total_timeout
        if outer is not None:
            deadline = min(deadline, outer[0])
        _check_deadline(deadline, budget)
        token = _call_deadline.set((deadline, budget))
        try:
            if on_delta is not None:
                return self._chat_stream(body, on_delta, deadline, budget)
            return self._chat_once(body, deadline, budget)
        except httpx.PoolTimeout as exc:
            if budget <= CONNECT_TIMEOUT or time.monotonic() >= deadline:
                raise LLMTimeout(f"模型调用超过 {budget} 秒") from exc
            raise
        finally:
            _call_deadline.reset(token)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        """400 是请求内容不合要求，重试也没用；服务商会在正文里说明是哪个字段，记进日志才查得到。"""
        if response.status_code == 400:
            log.warning("模型接口拒收请求：%s", response.read().decode("utf-8", "replace")[:500])
        response.raise_for_status()

    def _chat_once(self, body: dict[str, Any], deadline: float, budget: float) -> LLMResponse:
        """非流式调用：同样走 stream() 按块收响应体，防止服务端慢速滴水拖穿总时长。"""
        remaining = max(0.001, deadline - time.monotonic())
        connect = min(CONNECT_TIMEOUT, remaining)
        timeout = httpx.Timeout(remaining, connect=connect, pool=connect)
        obs = _call_observation.get()
        if obs is not None:
            obs.dispatched = True
        with self.http.stream("POST", "/chat/completions", json=body, timeout=timeout) as response:
            self._raise_for_status(response)
            try:
                chunks: list[bytes] = []
                for chunk in response.iter_bytes():
                    _check_deadline(deadline, budget)
                    chunks.append(chunk)
            except Exception as exc:
                exc._after_response_start = True  # type: ignore[attr-defined]
                raise
        _check_deadline(deadline, budget)
        data = json.loads(b"".join(chunks))
        usage = data.get("usage") or {}
        if obs is not None:
            obs.record_usage(usage)
        choice = data["choices"][0]
        message = choice["message"]
        return LLMResponse(
            content=message.get("content"),
            reasoning=message.get("reasoning_content") or message.get("reasoning"),
            tool_calls=message.get("tool_calls") or [],
            usage=usage,
            finish_reason=choice.get("finish_reason"),
        )

    def _chat_stream(
        self, body: dict[str, Any], on_delta: OnDelta, deadline: float, budget: float
    ) -> LLMResponse:
        """SSE 流式调用。每行形如 `data: {chunk}`，最后一行是 `data: [DONE]`。

        一个 chunk 的 delta 里可能有：思考片段、正文片段、工具调用片段。
        工具调用第一块带 id 和函数名，之后几块只带 index 和一段 arguments，按 index 拼起来。
        include_usage=true 时，服务端在最后额外发一个 choices 为空、只带 usage 的 chunk。
        """
        body = {**body, "stream": True, "stream_options": {"include_usage": True}}
        reasoning: list[str] = []
        content: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish_reason = None
        first_token_ms: int | None = None
        obs = _call_observation.get()

        started = time.monotonic()
        remaining = max(0.001, deadline - started)
        connect = min(CONNECT_TIMEOUT, remaining)
        step = min(READ_TIMEOUT, remaining)
        timeout = httpx.Timeout(step, connect=connect, pool=connect)
        saw_done = False
        if obs is not None:
            obs.dispatched = True
        with self.http.stream("POST", "/chat/completions", json=body, timeout=timeout) as response:
            self._raise_for_status(response)
            try:
                for line in _iter_sse_lines(response, deadline, budget):
                    if not line.startswith("data:"):
                        continue  # 空行、SSE 注释行（心跳）
                    data = line.removeprefix("data:").strip()
                    if data == "[DONE]":
                        saw_done = True
                        break
                    chunk = json.loads(data)
                    # vLLM 生成报错后仍可能发送 [DONE]，先检查错误帧再跳过没有 choices 的块。
                    if chunk.get("error") is not None:
                        raise LLMIncompleteStream("模型在流式输出中返回错误")
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                        if obs is not None:
                            obs.record_usage(usage)
                    if not chunk.get("choices"):
                        continue
                    choice = chunk["choices"][0]
                    finish_reason = choice.get("finish_reason") or finish_reason
                    delta = choice.get("delta") or {}

                    # 用 is None 判断，避免 0ms 被误判成“尚未记录”而在后续块被覆盖
                    if first_token_ms is None and _delta_has_output(delta):
                        first_token_ms = max(0, int((time.monotonic() - started) * 1000))
                        if obs is not None and obs.first_token_ms is None:
                            obs.first_token_ms = first_token_ms

                    think = delta.get("reasoning_content") or delta.get("reasoning")
                    if think:
                        reasoning.append(think)
                        on_delta("reasoning", think)
                    if delta.get("content"):
                        content.append(delta["content"])
                        on_delta("content", delta["content"])
                    for piece in delta.get("tool_calls") or []:
                        call = calls.setdefault(piece["index"], {
                            "id": None, "type": "function",
                            "function": {"name": "", "arguments": ""}})
                        call["id"] = piece.get("id") or call["id"]
                        function = piece.get("function") or {}
                        call["function"]["name"] += function.get("name") or ""
                        call["function"]["arguments"] += function.get("arguments") or ""
                if not saw_done:
                    raise LLMIncompleteStream("模型流式输出未收到 [DONE] 就提前结束")
            except Exception as exc:
                exc._after_response_start = True  # type: ignore[attr-defined]
                raise

        _check_deadline(deadline, budget)
        return LLMResponse(
            content="".join(content) or None,
            reasoning="".join(reasoning) or None,
            tool_calls=[calls[i] for i in sorted(calls)],
            usage=usage,
            finish_reason=finish_reason,
            first_token_ms=first_token_ms,
        )

    def close(self) -> None:
        self.http.close()


def describe_error(exc: Exception) -> str:
    """写进数据库、会展示给用户的错误说明。不用 str(exc)：httpx 的报错里带网关地址。"""
    code = getattr(exc, "error_code", None)
    if isinstance(code, str):
        return code
    if isinstance(exc, httpx.HTTPStatusError):
        return f"llm_http_{exc.response.status_code}"
    return type(exc).__name__
