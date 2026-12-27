"""模型并发信号量：Redis 有序集合 + Lua 脚本限制“同一时刻最多几个调用在访问某个模型”（PLAN §5.10）。

为什么不能只在单个 worker 进程里用 threading.Semaphore：
    1. worker 是 Celery 多进程（默认 8 个子进程），扩容时还会有多个 worker 容器，进程之间内存不通；
    2. 一道题里除了 Harness 主循环，后台线程还会同时调模型“理解题目”（understand.py），
       8 个子进程峰值可能同时发出 16 个以上模型请求，而模型接口对同时进行的调用数有上限。
    所以所有进程必须共用 Redis 里的同一本账，并按模型名分开记（model_slots:DeepSeek 等）。

为什么用“有序集合（ZSET）+ 随机令牌”而不是简单的整数 INCR / DECR：
    如果只存一个整数计数器，拿着名额的 worker 被 kill -9 或断电，永远来不及执行 DECR，
    名额就永久泄漏了；反过来如果给整个整数键设过期时间，到期会把别人正在正常使用的计数也一起清零。
    用有序集合：
        成员（member） = 本次调用生成的随机令牌（token）
        分数（score）  = 这张名额的到期时刻（毫秒，单次调用硬上限 180 秒 + 30 秒余量 = 210 秒）
    这样每张名额都有自己独立的寿命：
        - 抢名额（Lua 原子执行）：先删掉分数 <= 当前时刻的过期令牌（自动回收崩溃进程留下的死名额），
          再看集合里还剩几个；没满就把新令牌写进去。
        - 还名额（ZREM）：只删自己手里的令牌。就算名额已超时被清理、还被别人拿走了新名额，
          迟到的 ZREM 找不到旧令牌，只会删除 0 条，绝不会误删别人的名额。
    时间一律在 Lua 里用 Redis 自己的 TIME 命令取，不依赖各台机器的本地时钟。
"""

from __future__ import annotations

import logging
import math
import random
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn

import httpx
import redis

from .budget import Budget, estimate_tokens
from .lease import LeaseLost
from .llm.client import (
    TOTAL_TIMEOUT,
    ChatModel,
    LLMCallRecord,
    LLMResponse,
    OnDelta,
    build_llm_call_record,
    call_deadline,
    describe_error,
    is_retryable_before_output,
    not_billed,
    observe_llm_call,
)

log = logging.getLogger(__name__)

# 名额寿命必须比单次 HTTP 调用的硬截止时间（180 秒）长一截：
# 活着的进程最晚在 180 秒掐断连接并主动归还名额，不会出现“连接还在读数据，名额先到期被别人抢走”。
# 只有进程被强杀（kill -9）来不及执行 finally 时，才靠这 210 秒兜底收回。
SLOT_TTL_SECONDS = TOTAL_TIMEOUT + 30

# KEYS[1]：model_slots:<模型名>
# ARGV[1]：名额寿命（毫秒）  ARGV[2]：该模型的并发上限  ARGV[3]：本次申请的随机令牌
# 返回 1 = 抢到名额（已写入集合）；返回 0 = 名额已满
ACQUIRE_SLOT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= limit then
  return 0
end
redis.call('ZADD', KEYS[1], now + ttl, ARGV[3])
local latest = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], tonumber(latest[2]))
return 1
"""


class ModelSemaphore:
    """按模型名隔离的跨进程并发信号量。"""

    def __init__(
        self,
        client: redis.Redis,
        default_limit: int = 3,
        overrides: Mapping[str, int] | None = None,
        *,
        ttl_seconds: float = SLOT_TTL_SECONDS,
        prefix: str = "model_slots:",
    ) -> None:
        self.client = client
        self.default_limit = default_limit
        self.overrides = dict(overrides or {})
        self.ttl_ms = round(ttl_seconds * 1000)
        self.prefix = prefix
        self._acquire = client.register_script(ACQUIRE_SLOT)

    def limit_for(self, model: str) -> int:
        """返回某个模型的并发上限。"""
        return self.overrides.get(model, self.default_limit)

    def _key(self, model: str) -> str:
        return f"{self.prefix}{model}"

    def try_acquire(self, model: str) -> str | None:
        """尝试抢一张名额：成功返回令牌字符串，已满返回 None。

        Redis 连不上时让 RedisError 原样往上抛（拒绝在失去治理时裸奔调爆网关）。
        """
        token = secrets.token_hex(16)
        ok = self._acquire(
            keys=[self._key(model)],
            args=[self.ttl_ms, self.limit_for(model), token],
        )
        return token if ok else None

    def release(self, model: str, token: str) -> bool:
        """归还自己手里的那张名额（通常放在 finally 里调用），返回是否已确认从 Redis 移除。

        归还时若遇到瞬时 Redis 抖动，只记告警不抛异常：一是不覆盖业务代码块原本要抛的错
        （或把已拿到的模型回复作废），二是这张令牌在 Redis 里本就有到期时间，最多 ttl 后自动收回。
        """
        try:
            self.client.zrem(self._key(model), token)
            return True
        except redis.RedisError:
            log.warning(
                "归还模型 %s 的并发名额失败，将由 %.0f 秒到期自动收回",
                model, self.ttl_ms / 1000, exc_info=True,
            )
            return False


# 抢不到名额时的轮询间隔（带随机抖动，防多个 worker 同一毫秒醒来齐刷刷扑向 Redis）
POLL_MIN_SECONDS = 0.2
POLL_MAX_SECONDS = 0.5
# 排队超过 2 秒才通知前端显示“排队等模型…”（短暂等几百毫秒不闪提示）；仍在排队时按同样间隔重发，
# 这样用户中途刷新页面或 SSE 断线重连后，也能在 2 秒内恢复看到排队状态
WAIT_NOTICE_SECONDS = 2.0
# 单次排队等名额的硬上限（10 分钟），防配置错误或极端堆积下永久死等
MAX_WAIT_SECONDS = 600.0

# 第 1 层单次调用重试（PLAN §5.10 M3b-3）：最多重试 3 次，指数退避 1 / 2 / 4 秒 + 随机抖动；
# 若网关给了 Retry-After 头且不超过 60 秒就按它等，超过 60 秒直接快速失败、不把 worker 卡住
MAX_RETRIES = 3
RETRY_BASE_SECONDS = 1.0
RETRY_JITTER_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 60.0


def _retry_delay(exc: Exception, retry_no: int) -> float | None:
    """算出第 retry_no 次（0、1、2）重试前要睡几秒；返回 None 表示等待太久、放弃重试。"""
    if isinstance(exc, httpx.HTTPStatusError):
        header = exc.response.headers.get("Retry-After")
        if header:
            wait = _parse_retry_after(header)
            if wait is not None:
                if wait > MAX_RETRY_AFTER_SECONDS:
                    return None
                return max(0.0, wait)
    return RETRY_BASE_SECONDS * (2**retry_no) + random.uniform(0.0, RETRY_JITTER_SECONDS)


def _parse_retry_after(value: str) -> float | None:
    """解析 Retry-After 头：既支持秒数（如 '3'），也支持 HTTP 日期。"""
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (when - datetime.now(UTC)).total_seconds()


class SlotWaitCancelled(Exception):
    """主线程已结束或报错退出，通知后台仍在排队等名额的线程（如理解题目）立即收工。"""


class SlotWaitTimeout(Exception):
    """排队等模型并发名额超过上限（600 秒）：与 HTTP 调用的 180 秒 LLMTimeout 区分开，不做重试。"""


class GovernedChatModel:
    """给底层 ChatModel 套上并发治理外壳（PLAN §5.10 M3b-2）：

    主循环每一步、后台理解题目、收尾撰写回答共用同一个实例——
    每次调用前先向 Redis 申请该模型的并发名额，拿到名额并核对租约仍有效后才真正发 HTTP 请求，
    HTTP 响应流关闭后立刻在 finally 里归还名额。
    """

    def __init__(
        self,
        inner: ChatModel,
        model: str,
        semaphore: ModelSemaphore,
        *,
        stop_event: threading.Event | None = None,
        lease_lost: threading.Event | None = None,
        check_stop: Callable[[], Any] | None = None,
        verify_lease: Callable[[], bool] | None = None,
        on_waiting: Callable[[bool], None] | None = None,
        on_call: Callable[[LLMCallRecord], None] | None = None,
        budget: Budget | None = None,
    ) -> None:
        self.inner = inner
        self.model = model
        self.semaphore = semaphore
        self.stop_event = stop_event or threading.Event()
        self.lease_lost = lease_lost or threading.Event()
        self.check_stop = check_stop
        self.verify_lease = verify_lease
        self.on_waiting = on_waiting
        self.on_call = on_call  # 普通问答：调用结束后记一行账，记不上也不影响回答
        self.budget = budget  # 深度调研：发请求之前先记账、扣额度，扣不了就不发
        self._wait_lock = threading.Lock()
        # 主线程和理解线程可能同时在排队：只有最后一个排队超 2 秒的线程离开时才清掉前端提示
        self._notified_waiters = 0

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        tool_choice: str,
        on_delta: OnDelta | None = None,
    ) -> LLMResponse:
        return self._call_with_retry(
            on_delta,
            lambda tracked: self.inner.chat(
                messages, tools, max_tokens, tool_choice, on_delta=tracked
            ),
            most_tokens=lambda: estimate_tokens([messages, tools]) + max_tokens,
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
        on_delta: OnDelta | None = None,
    ) -> LLMResponse:
        return self._call_with_retry(
            on_delta,
            lambda tracked: self.inner.complete(messages, max_tokens, on_delta=tracked),
            most_tokens=lambda: estimate_tokens(messages) + max_tokens,
        )

    def _check_stopped(self) -> None:
        if self.check_stop is not None:
            self.check_stop()
        if self.lease_lost.is_set():
            raise LeaseLost
        if self.stop_event.is_set():
            raise SlotWaitCancelled

    def _acquire_slot(self) -> tuple[str, float]:
        wait_start = time.monotonic()
        next_notice_at = wait_start + WAIT_NOTICE_SECONDS
        announced = False
        try:
            while True:
                self._check_stopped()
                # 从向 Redis 申请之前就开始算本次调用的 180 秒预算：
                # 确保“验租约 + HTTP 全程”绝不会吃光 Redis 名额 210 秒寿命留出的 30 秒安全余量
                acquired_at = time.monotonic()
                token = self.semaphore.try_acquire(self.model)
                if token is not None:
                    return token, acquired_at

                now = time.monotonic()
                if now - wait_start >= MAX_WAIT_SECONDS:
                    raise SlotWaitTimeout(
                        f"等待模型 {self.model} 并发名额超过 {MAX_WAIT_SECONDS} 秒"
                    )

                if now >= next_notice_at:
                    if not announced:
                        announced = True
                        with self._wait_lock:
                            self._notified_waiters += 1
                    if self.on_waiting is not None:
                        self.on_waiting(True)
                    next_notice_at = now + WAIT_NOTICE_SECONDS

                delay = random.uniform(POLL_MIN_SECONDS, POLL_MAX_SECONDS)
                until_deadline = (wait_start + MAX_WAIT_SECONDS) - now
                until_notice = next_notice_at - now
                sleep_for = max(0.0, min(delay, until_deadline, until_notice))
                if self.stop_event.wait(sleep_for):
                    self._check_stopped()
        finally:
            if announced:
                should_clear = False
                with self._wait_lock:
                    self._notified_waiters -= 1
                    if self._notified_waiters == 0:
                        should_clear = True
                if should_clear and not self.lease_lost.is_set() and self.on_waiting is not None:
                    self.on_waiting(False)

    def _emit_call(self, record: LLMCallRecord, call_id: int | None, billed: bool) -> None:
        """尽力写调用账本：数据库短暂报错只记告警，绝不覆盖模型返回结果或原始异常。

        深度调研的结算也一样：没结算上，就按预扣的数算作花掉。
        """
        try:
            if self.budget is not None:
                self.budget.settle(call_id, record, billed=billed)
            elif self.on_call is not None:
                self.on_call(record)
        except Exception:
            log.warning("写入模型 %s 调用账本失败，跳过本次记账", self.model, exc_info=True)

    def _stop_all(self) -> NoReturn:
        """执行权已经没了：让共用这个停止标志的其他线程也停下，然后退出。"""
        self.lease_lost.set()
        self.stop_event.set()
        if self.check_stop is not None:
            self.check_stop()
        raise LeaseLost

    def _call_once(
        self, fn: Callable[[], LLMResponse], most_tokens: Callable[[], int], http_retry: int
    ) -> LLMResponse:
        """单次尝试：抢名额 -> 核对租约（深度调研再预扣额度）-> 发 HTTP 请求
        -> 先归还 Redis 名额 -> 后尽力写调用账本。

        为什么必须先 release 再写 llm_calls：
            并发名额是跨进程稀缺资源；若在归还前写 PostgreSQL，数据库抖动会白白拖长名额占用。
            同时完整保留失败退牌未确认时的 `_slot_not_released` 标记，防止在 Redis 断联时多抢名额。
        """
        wait_started = time.monotonic()
        token, acquired_at = self._acquire_slot()
        wait_ms = max(0, int((acquired_at - wait_started) * 1000))
        attempted_release = False
        record: LLMCallRecord | None = None
        call_id: int | None = None
        billed = True
        try:
            self._check_stopped()
            if self.verify_lease is not None and not self.verify_lease():
                self._stop_all()
            # 复核租约（网络查 PG）期间如果主线程恰好报错退出了，这里再看一眼，避免多发一次模型请求
            self._check_stopped()
            if self.budget is not None:
                try:
                    call_id = self.budget.reserve(self.model, most_tokens(), wait_ms, http_retry)
                except LeaseLost:  # 刚核对完租约就被取消或接管了
                    self._stop_all()
            total = float(getattr(self.inner, "total_timeout", TOTAL_TIMEOUT))
            started_at = datetime.now(UTC)
            http_started = time.monotonic()
            with call_deadline(acquired_at + total, total), observe_llm_call() as obs:
                try:
                    resp = fn()
                except Exception as exc:
                    duration_ms = max(0, int((time.monotonic() - http_started) * 1000))
                    billed = obs.dispatched is not False and not not_billed(exc)
                    if call_id is not None or obs.dispatched is not False:
                        record = build_llm_call_record(
                            model=self.model,
                            started_at=started_at,
                            wait_ms=wait_ms,
                            duration_ms=duration_ms,
                            obs=obs,
                            http_retry=http_retry,
                            error=exc,
                        )
                    raise
                duration_ms = max(0, int((time.monotonic() - http_started) * 1000))
                record = build_llm_call_record(
                    model=self.model,
                    started_at=started_at,
                    wait_ms=wait_ms,
                    duration_ms=duration_ms,
                    obs=obs,
                    http_retry=http_retry,
                    response=resp,
                )
                return resp
        except Exception as exc:
            attempted_release = True
            released = self.semaphore.release(self.model, token)
            if not released:
                # 旧令牌没能确认从 Redis 删掉时，不再进入重试去抢第二张名额，避免一人占两坑
                exc._slot_not_released = True  # type: ignore[attr-defined]
            raise
        finally:
            if not attempted_release:
                self.semaphore.release(self.model, token)
            if record is not None:
                self._emit_call(record, call_id, billed)

    def _call_with_retry(
        self,
        on_delta: OnDelta | None,
        invoke: Callable[[OnDelta | None], LLMResponse],
        most_tokens: Callable[[], int],
    ) -> LLMResponse:
        for retry_no in range(MAX_RETRIES + 1):
            saw_delta = False

            def tracked(kind: str, text: str) -> None:
                nonlocal saw_delta
                saw_delta = True
                if on_delta is not None:
                    on_delta(kind, text)

            callback = tracked if on_delta is not None else None
            try:
                return self._call_once(lambda cb=callback: invoke(cb), most_tokens, retry_no)
            except Exception as exc:
                if (
                    retry_no >= MAX_RETRIES
                    or saw_delta
                    or getattr(exc, "_slot_not_released", False)
                    or not is_retryable_before_output(exc)
                ):
                    raise
                delay = _retry_delay(exc, retry_no)
                if delay is None:
                    raise
                # 走到这里时 _call_once 的 finally 已经把 Redis 名额退回去了：
                # 退避睡眠期间不占名额，别的 worker 可立即借走；醒来下一轮再重新排队申请
                log.warning(
                    "模型 %s 调用遇到临时错误（%s），已归还名额，%.2f 秒后第 %d/%d 次重试",
                    self.model, describe_error(exc), delay, retry_no + 1, MAX_RETRIES,
                )
                if self.stop_event.wait(delay):
                    self._check_stopped()
        raise AssertionError("unreachable")
