"""模型并发信号量的集成测试（真实 Redis）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

import secrets
import threading
import time

import httpx
import pytest

from margin.live import make_redis
from margin.llm import OpenAICompatibleClient
from margin.semaphore import GovernedChatModel, ModelSemaphore
from margin.settings import get_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def redis_env():
    """每次测试用独立随机前缀并在 finally 清理，并行运行互不干扰。"""
    client = make_redis(get_settings().redis_url)
    prefix = f"test:model_slots:{secrets.token_hex(4)}:"
    try:
        yield client, prefix
    finally:
        for key in client.scan_iter(f"{prefix}*"):
            client.delete(key)
        client.close()


def test_concurrent_callers_never_exceed_model_limit(redis_env):
    """20 个调用同时抢上限为 3 的名额：同一时刻最多 3 个拿到；多轮交替借还，峰值也不超 3。"""
    redis_client, prefix = redis_env
    sem = ModelSemaphore(redis_client, default_limit=3, prefix=prefix)
    barrier = threading.Barrier(20, timeout=5.0)
    tokens: list[str | None] = []
    lock = threading.Lock()

    def burst():
        barrier.wait()
        tok = sem.try_acquire("DeepSeek")
        with lock:
            tokens.append(tok)

    threads = [threading.Thread(target=burst, daemon=True) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    held = [tok for tok in tokens if tok is not None]
    assert len(held) == 3
    for tok in held:
        sem.release("DeepSeek", tok)

    # 再做一轮多轮借还：8 个线程各借还 4 次，统计任意时刻同时持有令牌的最大人数
    active = 0
    peak = 0
    completed = 0
    round_barrier = threading.Barrier(8, timeout=5.0)
    deadline = time.monotonic() + 5.0

    def churn():
        nonlocal active, peak, completed
        round_barrier.wait()
        for _ in range(4):
            while (tok := sem.try_acquire("DeepSeek")) is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待归还名额超时")
                time.sleep(0.01)
            try:
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.02)
            finally:
                with lock:
                    active -= 1
                    completed += 1
                sem.release("DeepSeek", tok)

    workers = [threading.Thread(target=churn, daemon=True) for _ in range(8)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=5.0)
        assert not w.is_alive()

    assert completed == 32
    assert peak == 3
    assert redis_client.zcard(f"{prefix}DeepSeek") == 0


def test_limits_are_isolated_per_model_with_overrides(redis_env):
    """DeepSeek 占满不影响 GLM 和自训模型 C2；C2 按 overrides 单独放宽上限。"""
    redis_client, prefix = redis_env
    sem = ModelSemaphore(redis_client, default_limit=2, overrides={"C2": 4}, prefix=prefix)

    ds = [sem.try_acquire("DeepSeek") for _ in range(3)]
    glm = [sem.try_acquire("GLM") for _ in range(3)]
    c2 = [sem.try_acquire("C2") for _ in range(5)]

    assert sum(tok is not None for tok in ds) == 2 and ds[2] is None
    assert sum(tok is not None for tok in glm) == 2 and glm[2] is None
    assert sum(tok is not None for tok in c2) == 4 and c2[4] is None


def test_releasing_stale_or_duplicate_token_never_frees_others_slot(redis_env):
    """旧 worker 的名额到期后已被别人顶替，它醒来迟到归还（或重复归还），绝不能误删别人的名额。"""
    redis_client, prefix = redis_env
    sem = ModelSemaphore(redis_client, default_limit=2, ttl_seconds=0.8, prefix=prefix)
    stale = sem.try_acquire("DeepSeek")
    assert stale is not None

    # 留足 0.5 秒余量（Windows 宿主与 WSL 里的 Redis 时钟流速略有偏差）
    time.sleep(1.3)

    b = sem.try_acquire("DeepSeek")
    c = sem.try_acquire("DeepSeek")
    assert b is not None and c is not None
    assert sem.try_acquire("DeepSeek") is None

    # 旧持有者迟到归还两次：只能删自己的 stale（已不存在），B 和 C 的名额完好无损
    sem.release("DeepSeek", stale)
    sem.release("DeepSeek", stale)
    assert sem.try_acquire("DeepSeek") is None

    sem.release("DeepSeek", b)
    assert sem.try_acquire("DeepSeek") is not None


def test_crashed_holder_slot_is_reclaimed_individually_while_active_slot_survives(redis_env):
    """拿着名额的 worker 被 kill -9（没调 release）：已过期的那张令牌会被 Lua 的 ZREMRANGEBYSCORE
    逐个清掉补进新请求，而同一集合里尚未到期的另一个活跃令牌（即使剩余寿命更长）仍被保留、整键不会提前消失。"""
    redis_client, prefix = redis_env
    short_sem = ModelSemaphore(redis_client, default_limit=2, ttl_seconds=0.8, prefix=prefix)
    long_sem = ModelSemaphore(redis_client, default_limit=2, ttl_seconds=3.0, prefix=prefix)

    still_alive = long_sem.try_acquire("DeepSeek")
    crashed = short_sem.try_acquire("DeepSeek")
    assert still_alive is not None and crashed is not None
    assert short_sem.try_acquire("DeepSeek") is None

    # 等 1.3 秒：crashed（0.8s）已过期，但 still_alive（3.0s）仍有效。
    # 后申请的 short_sem 用 PEXPIREAT 按集合最大分数刷新键寿命，不会把 3.0s 的整键提前抹掉。
    time.sleep(1.3)

    reclaimed = short_sem.try_acquire("DeepSeek")
    assert reclaimed is not None
    # 只收回了 crashed 那 1 个名额；still_alive 仍在集合里占着第 2 个位子
    assert short_sem.try_acquire("DeepSeek") is None


def test_real_redis_slot_is_free_for_others_during_retry_backoff(redis_env, monkeypatch):
    """真实 Redis 验证：上限为 1 时，请求 A 撞上 429 进入退避睡眠期间，Redis 集合为空，
    请求 B 可立即借走这张名额完成调用，随后 A 醒来重抢名额也成功。"""
    from margin import semaphore as semaphore_mod

    redis_client, prefix = redis_env
    sem = ModelSemaphore(redis_client, default_limit=1, prefix=prefix)
    entered_backoff = threading.Event()
    allow_retry = threading.Event()
    calls_a = 0
    orig_retry_delay = semaphore_mod._retry_delay

    def pause_at_backoff(exc: Exception, retry_no: int) -> float | None:
        entered_backoff.set()
        assert allow_retry.wait(timeout=3.0)
        return orig_retry_delay(exc, retry_no)

    monkeypatch.setattr(semaphore_mod, "_retry_delay", pause_at_backoff)

    def handler_a(request: httpx.Request) -> httpx.Response:
        nonlocal calls_a
        calls_a += 1
        if calls_a == 1:
            return httpx.Response(429, headers={"Retry-After": "0.02"})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "A完成"}, "finish_reason": "stop"}]}
        )

    raw_a = OpenAICompatibleClient("http://gateway/v1", "DeepSeek")
    raw_a.http = httpx.Client(
        base_url="http://gateway/v1", transport=httpx.MockTransport(handler_a)
    )
    llm_a = GovernedChatModel(raw_a, "DeepSeek", sem)

    result_a = []
    t = threading.Thread(
        target=lambda: result_a.append(llm_a.complete([{"role": "user", "content": "A"}], 64)),
        daemon=True,
    )
    t.start()
    assert entered_backoff.wait(timeout=2.0)

    # 此时 A 已退出 _call_once 停在退避入口，确定性地验证 Redis 唯一名额已放回、B 能借走并归还
    assert redis_client.zcard(f"{prefix}DeepSeek") == 0
    tok_b = sem.try_acquire("DeepSeek")
    assert tok_b is not None
    sem.release("DeepSeek", tok_b)
    allow_retry.set()

    t.join(timeout=3.0)
    assert not t.is_alive()
    assert result_a[0].content == "A完成"
    assert redis_client.zcard(f"{prefix}DeepSeek") == 0
