"""模型并发信号量：Redis 有序集合 + Lua 脚本限制“同一时刻最多几个调用在访问某个模型”（PLAN §5.10）。

为什么不能只在单个 worker 进程里用 threading.Semaphore：
    1. worker 是 Celery 多进程（默认 4 个子进程），扩容时还会有多个 worker 容器，进程之间内存不通；
    2. 一道题里除了 Harness 主循环，后台线程还会同时调模型“理解题目”（understand.py），
       4 个子进程峰值可能同时发出 8 个模型请求，而学校网关到 4 个就返回 429。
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
import secrets
from collections.abc import Mapping

import redis

from .llm.client import TOTAL_TIMEOUT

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

    def release(self, model: str, token: str) -> None:
        """归还自己手里的那张名额（通常放在 finally 里调用）。

        归还时若遇到瞬时 Redis 抖动，只记告警不抛异常：一是不覆盖业务代码块原本要抛的错
        （或把已拿到的模型回复作废），二是这张令牌在 Redis 里本就有到期时间，最多 ttl 后自动收回。
        """
        try:
            self.client.zrem(self._key(model), token)
        except redis.RedisError:
            log.warning(
                "归还模型 %s 的并发名额失败，将由 %.0f 秒到期自动收回",
                model, self.ttl_ms / 1000, exc_info=True,
            )
