"""Prometheus 监控指标采集（M6，D36）：API 与 Dispatcher 双端点导出。

为什么拆成两个独立注册表（API_REGISTRY 与 DISPATCHER_REGISTRY）：
    1. api 进程负责暴露 HTTP/SSE 实时请求指标，并以只读短事务（2s 超时 + 4s 缓存）聚合
       PostgreSQL 业务账本与 Redis 并发信号量快照；
    2. dispatcher 单实例进程最清楚自己的巡检心跳、RabbitMQ 队列状态、Worker 空位和消息重发计数，
       由它自带轻量 HTTP 端口（默认 :9101/metrics）直接暴露内存状态，不绕数据库；
    3. 两个注册表分开后，测试在同一进程同时导入 api 和 dispatcher 也不会发生指标重名冲突。

为什么 5 分钟滑窗指标（*_5m）一律定义为 Gauge 而不是 Counter：
    这些值每次抓取时由 SQL 直接统计“过去 5 分钟窗口内的条数 / P95 分位数”，本身已是窗口聚合值；
    定义为 Gauge 并在末尾写明 _5m，提醒 PromQL 与 Grafana 直接读值，不要再套一层 increase()。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any

import redis
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.engine import URL

from .db import POOL_SIZE, pool_capacity
from .settings import Settings, get_settings

log = logging.getLogger(__name__)

# 快照缓存有效期略小于 Prometheus 的 5s 抓取间隔：
# 单实例 Prometheus 每次抓到最新数据；多处并发刷新 /metrics 时 4 秒内共用同一份结果防刷爆数据库。
SNAPSHOT_CACHE_TTL_SECONDS = 4.0
STALE_FALLBACK_MAX_SECONDS = 15.0
PG_CONNECT_TIMEOUT_SECONDS = 2
PG_SNAPSHOT_TIMEOUT_MS = 2000
PG_TRANSACTION_TIMEOUT_MS = 2500
REDIS_SNAPSHOT_TIMEOUT_SECONDS = 1.5
# PG 快照耗时达 3.2s 即跳过本轮 Redis 快照，配合建连 2s + PG18 事务级 2.5s 硬上限守住 4s 抓取窗口
SCRAPE_BUDGET_SECONDS = 3.2
# Dispatcher 容器内网监控端口（与 compose.yaml 健康检查和 prometheus.yml 抓取目标保持同一常量契约）
DISPATCHER_METRICS_PORT = 9101

_KNOWN_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
ATTEMPT_TERMINAL_STATUSES = ("completed", "failed", "cancelled")
DELIVERY_OUTCOMES = ("valid", "degraded", "abstained", "failed", "cancelled")
LLM_OUTCOMES = ("ok", "error", "aborted")
L3_KINDS = ("same_model", "fallback_switched")
L5_KINDS = ("compose_degraded", "understand_degraded", "uncited_accepted", "tool_timeout")
# 用户取消、失权断流、等牌取消与本地 20 分钟整题预算耗尽均属主动/本地中断，不计入上游模型网关错误率
_LOCAL_ABORT_STATUSES = (
    "LLMCallAborted",
    "LeaseLost",
    "SlotWaitCancelled",
    "deadline_exceeded",
)

# ================================================================ API 端点指标

API_REGISTRY = CollectorRegistry(auto_describe=True)

HTTP_REQUESTS_TOTAL = Counter(
    "margin_http_requests_total",
    "API 收到的 HTTP 请求总数（不含 /metrics 抓取自身）",
    ["method", "route", "status"],
    registry=API_REGISTRY,
)
HTTP_REQUEST_DURATION = Histogram(
    "margin_http_request_duration_seconds",
    "非流式 API HTTP 请求处理耗时（秒）",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    registry=API_REGISTRY,
)
SSE_ACTIVE_CONNECTIONS = Gauge(
    "margin_sse_active_connections",
    "当前处于打开状态的 SSE 事件流连接数",
    registry=API_REGISTRY,
)
SSE_CONNECTION_DURATION = Histogram(
    "margin_sse_connection_duration_seconds",
    "SSE 事件流从建连到真正断开的持续时长（秒）",
    buckets=(1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1200.0),
    registry=API_REGISTRY,
)


class ApiMetricsMiddleware:
    """纯 ASGI 监控中间件：精确追踪 StreamingResponse 流真正结束的时刻。

    为什么不用 Starlette 的 BaseHTTPMiddleware：
        SSE 是长连接流式响应，路由函数返回 StreamingResponse 时流才刚开始；
        只有拦截底层 ASGI 的 send 回调，在 finally（最后一个响应块发完或客户端断连取消）里收尾，
        margin_sse_active_connections 才不会在建连瞬间就被提前减回去。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500
        sse_opened = False

        async def wrapped_send(message: dict[str, Any]) -> None:
            nonlocal status_code, sse_opened
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                for raw_key, raw_val in message.get("headers", ()):
                    if (
                        raw_key.lower() == b"content-type"
                        and raw_val.lower().startswith(b"text/event-stream")
                    ):
                        sse_opened = True
                        SSE_ACTIVE_CONNECTIONS.inc()
                        break
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        finally:
            elapsed = max(0.0, time.perf_counter() - started)
            route = scope.get("route")
            # 统一记路由模板（如 /runs/{run_id}），未匹配路径归为 unmatched，非常规方法归为 OTHER
            route_label = getattr(route, "path", None) or "unmatched"
            raw_method = str(scope.get("method", "GET")).upper()
            method = raw_method if raw_method in _KNOWN_HTTP_METHODS else "OTHER"
            HTTP_REQUESTS_TOTAL.labels(
                method=method, route=route_label, status=str(status_code)
            ).inc()
            if sse_opened:
                SSE_ACTIVE_CONNECTIONS.dec()
                SSE_CONNECTION_DURATION.observe(elapsed)
            else:
                HTTP_REQUEST_DURATION.labels(method=method, route=route_label).observe(elapsed)


@dataclass
class PgSnapshot:
    pg_active_connections: int
    pg_max_connections: int
    inflight_pending: int
    inflight_running: int
    outbox_pending_rows: int
    outbox_eligible_due_rows: int
    outbox_oldest_pending_age_seconds: float
    attempts_finished_5m: dict[str, int]
    runs_delivery_5m: dict[str, int]
    llm_requests_5m: dict[str, int]
    llm_calls_by_model_5m: list[tuple[str, str, str, int]]
    llm_duration_p95_ms_5m: float
    llm_ttft_p95_ms_5m: float
    llm_ttft_samples_5m: int
    llm_slot_wait_p95_ms_5m: float
    l1_http_retries_5m: int
    l2_turn_retries_5m: int
    l3_attempt_retries_5m: dict[str, int]
    l4_takeovers_5m: int
    l5_degradations_5m: dict[str, int]


@dataclass
class RedisSnapshot:
    slots_in_use: dict[str, int]
    slots_limit: dict[str, int]


@dataclass
class ClusterSnapshot:
    captured_at: float
    pg_up: bool
    pg: PgSnapshot | None
    redis_up: bool
    redis_data: RedisSnapshot | None


@cache
def _metrics_redis_client(redis_url: str) -> redis.Redis:
    """监控专用短超时 Redis 客户端池：避免 Redis 故障挂住时拖慢 /metrics 响应。"""
    return redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=REDIS_SNAPSHOT_TIMEOUT_SECONDS,
        socket_timeout=REDIS_SNAPSHOT_TIMEOUT_SECONDS,
    )


def _engine_pool_stats(engine: Engine) -> tuple[int, int]:
    checked_out = int(getattr(engine.pool, "checkedout", lambda: 0)())
    size = int(getattr(engine.pool, "size", lambda: POOL_SIZE)())
    raw_overflow = getattr(engine.pool, "_max_overflow", None)
    cap = (
        size + max(0, int(raw_overflow))
        if isinstance(raw_overflow, int)
        else pool_capacity(size)
    )
    return checked_out, cap


_MONITOR_ENGINES_LOCK = threading.Lock()
_MONITOR_ENGINES: dict[URL, Engine] = {}


def _get_monitor_engine(business_engine: Engine) -> Engine:
    """获取独立于业务连接池的 1 连接只读监控 Engine。

    为什么不直接向业务 Engine 借连接：
        当业务连接池（如 15/15）被慢请求占满时，向业务池借连接会默认排队等 30 秒，
        反过来把 /metrics 拖超时，导致 MarginDBPoolHigh 告警拿不到池满指标。
        监控独占 1 条短超时（借连 0.5s、建连 2s、单句 2s）只读连接，切断业务池满对监控的反噬。
    """
    url = business_engine.url
    with _MONITOR_ENGINES_LOCK:
        mon = _MONITOR_ENGINES.get(url)
        if mon is not None:
            return mon
        while len(_MONITOR_ENGINES) >= 4:
            oldest_url = next(iter(_MONITOR_ENGINES))
            _MONITOR_ENGINES.pop(oldest_url).dispose()
        mon = create_engine(
            url,
            pool_size=1,
            max_overflow=0,
            pool_timeout=0.5,
            pool_pre_ping=True,
            connect_args={
                "connect_timeout": PG_CONNECT_TIMEOUT_SECONDS,
                "options": f"-c statement_timeout={PG_SNAPSHOT_TIMEOUT_MS}",
            },
        )
        _MONITOR_ENGINES[url] = mon
        return mon


def _collect_pg_snapshot(engine: Engine, settings: Settings) -> PgSnapshot:
    from .dispatcher import _eligible_pending_outbox

    monitor_engine = _get_monitor_engine(engine)
    # REPEATABLE READ + 只读事务：保证单次抓取的多张业务表看到同一时刻快照，避免跨表瞬时撕裂
    with (
        monitor_engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
        conn.begin(),
    ):
        conn.execute(text("SET LOCAL transaction_read_only = on"))
        conn.execute(text(f"SET LOCAL transaction_timeout = '{PG_TRANSACTION_TIMEOUT_MS}ms'"))
        conn.execute(text(f"SET LOCAL statement_timeout = '{PG_SNAPSHOT_TIMEOUT_MS}ms'"))

        pg_conn_row = conn.execute(
            text(
                "SELECT "
                "  (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()), "
                "  current_setting('max_connections')::int"
            )
        ).one()

        inflight_rows = conn.execute(
            text(
                "SELECT status, count(*) FROM attempts "
                "WHERE status IN ('pending', 'running') GROUP BY status"
            )
        ).all()
        inflight = {"pending": 0, "running": 0}
        for st, cnt in inflight_rows:
            inflight[str(st)] = int(cnt)

        outbox_row = conn.execute(
            text(
                "SELECT count(*), "
                "       COALESCE(EXTRACT(EPOCH FROM (now() - min(o.created_at))), 0) "
                "FROM outbox o "
                "JOIN attempts a ON a.id = o.attempt_id "
                "WHERE o.status = 'pending' "
                "  AND (a.status = 'pending' OR (a.status = 'running' AND a.lease_until < now()))"
            )
        ).one()

        eligible = _eligible_pending_outbox(settings.user_max_active_runs)
        eligible_due = int(
            conn.execute(
                select(func.count())
                .select_from(eligible)
                .where(eligible.c.next_attempt_at <= func.now())
            ).scalar_one()
        )

        attempts_5m = {k: 0 for k in ATTEMPT_TERMINAL_STATUSES}
        for st, cnt in conn.execute(
            text(
                "SELECT status, count(*) FROM attempts "
                "WHERE finished_at >= now() - interval '5 minutes' GROUP BY status"
            )
        ).all():
            if str(st) in attempts_5m:
                attempts_5m[str(st)] = int(cnt)

        # 执行链最终交付结果：排除后面紧跟了自动重试（trigger='retry'）的中间失败 attempt；
        # 模型主动调用 escalate 合规弃答单列为 abstained，既不虚增 valid 也不误报基础设施故障。
        deliveries_5m = {k: 0 for k in DELIVERY_OUTCOMES}
        for outcome, cnt in conn.execute(
            text(
                "SELECT "
                "  CASE "
                "    WHEN a.status = 'cancelled' THEN 'cancelled' "
                "    WHEN a.status = 'failed' OR a.violation IS NOT NULL OR a.final IS NULL "
                "      THEN 'failed' "
                "    WHEN a.final->>'name' = 'escalate' THEN 'abstained' "
                "    WHEN COALESCE(jsonb_exists(a.final->'written', 'error'), false) "
                "      THEN 'degraded' "
                "    ELSE 'valid' "
                "  END AS outcome, "
                "  count(*) "
                "FROM attempts a "
                "WHERE a.finished_at >= now() - interval '5 minutes' "
                "  AND NOT EXISTS ("
                "    SELECT 1 FROM attempts r "
                "    WHERE r.run_id = a.run_id "
                "      AND r.attempt_no = a.attempt_no + 1 "
                "      AND r.trigger = 'retry'"
                "  ) "
                "GROUP BY 1"
            )
        ).all():
            deliveries_5m[str(outcome)] = int(cnt)

        l3_retries = {k: 0 for k in L3_KINDS}
        for kind, cnt in conn.execute(
            text(
                "SELECT "
                "  CASE "
                "    WHEN prev.model IS DISTINCT FROM cur.model THEN 'fallback_switched' "
                "    ELSE 'same_model' "
                "  END AS kind, "
                "  count(*) "
                "FROM attempts cur "
                "LEFT JOIN attempts prev "
                "  ON prev.run_id = cur.run_id AND prev.attempt_no = cur.attempt_no - 1 "
                "WHERE cur.created_at >= now() - interval '5 minutes' "
                "  AND cur.trigger = 'retry' "
                "GROUP BY 1"
            )
        ).all():
            l3_retries[str(kind)] = int(cnt)

        l5_attempt_row = conn.execute(
            text(
                "SELECT "
                "  count(*) FILTER ("
                "    WHERE COALESCE(jsonb_exists(final->'written', 'error'), false)"
                "  ), "
                "  count(*) FILTER ("
                "    WHERE COALESCE((final->>'uncited')::boolean, false)"
                "  ) "
                "FROM attempts "
                "WHERE finished_at >= now() - interval '5 minutes'"
            )
        ).one()

        abort_sql = ", ".join(f"'{s}'" for s in _LOCAL_ABORT_STATUSES)
        llm_agg = conn.execute(
            text(
                "SELECT "
                "  count(*) FILTER (WHERE status = 'ok'), "
                f"  count(*) FILTER (WHERE status IN ({abort_sql})), "
                "  count(*) FILTER ("
                f"    WHERE status <> 'ok' AND status NOT IN ({abort_sql})"
                "  ), "
                "  count(*) FILTER (WHERE http_retry > 0), "
                "  count(*) FILTER (WHERE turn_retry > 0 AND http_retry = 0), "
                "  COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms), 0), "
                "  COALESCE("
                "    percentile_cont(0.95) WITHIN GROUP (ORDER BY first_token_ms) "
                "      FILTER (WHERE first_token_ms IS NOT NULL), "
                "    0"
                "  ), "
                "  count(first_token_ms), "
                "  COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY wait_ms), 0) "
                "FROM llm_calls "
                # reserved：深度调研预扣了额度、还没返回的调用，不算成功也不算失败
                "WHERE created_at >= now() - interval '5 minutes' AND status <> 'reserved'"
            )
        ).one()

        llm_by_model = [
            (str(model), str(purpose), str(outcome), int(cnt))
            for model, purpose, outcome, cnt in conn.execute(
                text(
                    "SELECT "
                    "  model, "
                    "  purpose, "
                    "  CASE "
                    "    WHEN status = 'ok' THEN 'ok' "
                    f"    WHEN status IN ({abort_sql}) THEN 'aborted' "
                    "    ELSE 'error' "
                    "  END AS outcome, "
                    "  count(*) "
                    "FROM llm_calls "
                    "WHERE created_at >= now() - interval '5 minutes' AND status <> 'reserved' "
                    "GROUP BY 1, 2, 3"
                )
            ).all()
        ]

        event_row = conn.execute(
            text(
                "SELECT "
                "  count(*) FILTER ("
                "    WHERE type = 'attempt_started' AND (payload->>'is_takeover')::boolean"
                "  ), "
                "  count(*) FILTER ("
                "    WHERE type = 'run_understood' "
                "      AND COALESCE((payload->>'degraded')::boolean, false)"
                "  ) "
                "FROM events "
                "WHERE created_at >= now() - interval '5 minutes'"
            )
        ).one()

        tool_timeouts = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM steps "
                    "WHERE created_at >= now() - interval '5 minutes' "
                    "  AND result->>'error' = 'tool_timeout'"
                )
            ).scalar_one()
        )

    return PgSnapshot(
        pg_active_connections=int(pg_conn_row[0]),
        pg_max_connections=int(pg_conn_row[1]),
        inflight_pending=inflight["pending"],
        inflight_running=inflight["running"],
        outbox_pending_rows=int(outbox_row[0]),
        outbox_eligible_due_rows=eligible_due,
        outbox_oldest_pending_age_seconds=max(0.0, float(outbox_row[1])),
        attempts_finished_5m=attempts_5m,
        runs_delivery_5m=deliveries_5m,
        llm_requests_5m={
            "ok": int(llm_agg[0]),
            "aborted": int(llm_agg[1]),
            "error": int(llm_agg[2]),
        },
        llm_calls_by_model_5m=llm_by_model,
        llm_duration_p95_ms_5m=float(llm_agg[5]),
        llm_ttft_p95_ms_5m=float(llm_agg[6]),
        llm_ttft_samples_5m=int(llm_agg[7]),
        llm_slot_wait_p95_ms_5m=float(llm_agg[8]),
        l1_http_retries_5m=int(llm_agg[3]),
        l2_turn_retries_5m=int(llm_agg[4]),
        l3_attempt_retries_5m=l3_retries,
        l4_takeovers_5m=int(event_row[0]),
        l5_degradations_5m={
            "compose_degraded": int(l5_attempt_row[0]),
            "understand_degraded": int(event_row[1]),
            "uncited_accepted": int(l5_attempt_row[1]),
            "tool_timeout": tool_timeouts,
        },
    )


def _collect_redis_snapshot(redis_url: str, settings: Settings) -> RedisSnapshot:
    client = _metrics_redis_client(redis_url)
    # 用 Redis 自身时钟只读过滤 score > now_ms 的未过期令牌，
    # 避免 ZCARD 把刚超时但尚未被下次抢牌清理掉的死令牌误算进当前占用数。
    sec, usec = client.time()
    now_ms = int(sec) * 1000 + int(usec) // 1000
    prefix = "model_slots:"
    models = sorted(
        {
            *settings.allowed_models(),
            *settings.model_concurrency_overrides.keys(),
            *(key[len(prefix) :] for key in client.scan_iter(f"{prefix}*", count=50)),
        }
    )
    in_use: dict[str, int] = {}
    limits: dict[str, int] = {}
    if models:
        pipe = client.pipeline(transaction=False)
        for model in models:
            pipe.zcount(f"{prefix}{model}", f"({now_ms}", "+inf")
        counts = pipe.execute()
        for model, count in zip(models, counts, strict=True):
            in_use[model] = int(count)
            limits[model] = int(
                settings.model_concurrency_overrides.get(model, settings.model_max_concurrency)
            )
    return RedisSnapshot(slots_in_use=in_use, slots_limit=limits)


@dataclass(frozen=True)
class _CollectorBinding:
    engine: Engine
    redis_url: str
    cache_ttl: float


class ClusterSnapshotCollector:
    """按需收集 PG + Redis 集群快照（非阻塞刷新锁 + 4s 短缓存 + 3.2s 总预算保护）。"""

    def __init__(self) -> None:
        self._binding: _CollectorBinding | None = None
        self._refresh_lock = threading.Lock()
        self._cached_key: tuple[int, str] | None = None
        self._cached: ClusterSnapshot | None = None

    def bind(self, engine: Engine, redis_url: str, *, cache_ttl: float | None = None) -> None:
        ttl = SNAPSHOT_CACHE_TTL_SECONDS if cache_ttl is None else cache_ttl
        self._binding = _CollectorBinding(engine=engine, redis_url=redis_url, cache_ttl=ttl)

    def invalidate(self) -> None:
        self._cached = None
        self._cached_key = None

    def _get_snapshot(self, binding: _CollectorBinding) -> ClusterSnapshot:
        now = time.monotonic()
        key = (id(binding.engine), binding.redis_url)
        cached = self._cached
        if (
            cached is not None
            and self._cached_key == key
            and (now - cached.captured_at) < binding.cache_ttl
        ):
            return cached

        # 非阻塞抢刷新权：若已有前序抓取正在慢依赖上等待，后续并发抓取不跟着排队卡死，
        # 直接复用近期缓存（或返回降级空快照），确保进程内 HTTP / SSE / 连接池水位始终毫秒级返回。
        if not self._refresh_lock.acquire(blocking=False):
            if (
                cached is not None
                and self._cached_key == key
                and (now - cached.captured_at) < STALE_FALLBACK_MAX_SECONDS
            ):
                return cached
            return ClusterSnapshot(
                captured_at=now, pg_up=False, pg=None, redis_up=False, redis_data=None
            )

        try:
            now = time.monotonic()
            cached = self._cached
            if (
                cached is not None
                and self._cached_key == key
                and (now - cached.captured_at) < binding.cache_ttl
            ):
                return cached

            started = time.monotonic()
            settings = get_settings()
            pg_up = False
            pg_data: PgSnapshot | None = None
            try:
                pg_data = _collect_pg_snapshot(binding.engine, settings)
                pg_up = True
            except Exception:
                log.warning("采集 PostgreSQL 监控快照失败", exc_info=True)

            redis_up = False
            redis_data: RedisSnapshot | None = None
            if (time.monotonic() - started) < SCRAPE_BUDGET_SECONDS:
                try:
                    redis_data = _collect_redis_snapshot(binding.redis_url, settings)
                    redis_up = True
                except Exception:
                    log.warning("采集 Redis 监控快照失败", exc_info=True)
            else:
                log.warning("PG 监控快照耗时已逼近抓取总预算，跳过本轮 Redis 快照防抓取超时")

            snap = ClusterSnapshot(
                captured_at=time.monotonic(),
                pg_up=pg_up,
                pg=pg_data,
                redis_up=redis_up,
                redis_data=redis_data,
            )
            self._cached_key = key
            self._cached = snap
            return snap
        finally:
            self._refresh_lock.release()

    def collect(self) -> Iterator[GaugeMetricFamily]:
        binding = self._binding
        if binding is None:
            return

        # 进程内连接池水位始终在锁外从业务 Engine 内存直接导出，不等待任何网络或数据库锁：
        # 即使业务池 15/15 耗尽或 PG 建连卡住，MarginDBPoolHigh 告警也能无阻塞拿到实时水位。
        checked_out, cap = _engine_pool_stats(binding.engine)
        yield GaugeMetricFamily(
            "margin_db_pool_checked_out",
            "当前 API 进程已从连接池借出的连接数",
            value=checked_out,
        )
        yield GaugeMetricFamily(
            "margin_db_pool_capacity",
            "当前 API 进程连接池最大容量（pool_size + max_overflow）",
            value=cap,
        )

        snap = self._get_snapshot(binding)

        yield GaugeMetricFamily(
            "margin_pg_up", "API 能否正常查询 PostgreSQL（1=正常，0=故障）", value=int(snap.pg_up)
        )
        yield GaugeMetricFamily(
            "margin_redis_up", "API 能否正常访问 Redis（1=正常，0=故障）", value=int(snap.redis_up)
        )

        # PG 故障时不输出伪造的 0 业务值，避免把“数据库连不上”混淆成“队列已清空”
        if snap.pg is not None:
            pg = snap.pg
            yield GaugeMetricFamily(
                "margin_pg_active_connections",
                "PostgreSQL 当前数据库上的总连接数（含 API / Worker / Dispatcher）",
                value=pg.pg_active_connections,
            )
            yield GaugeMetricFamily(
                "margin_pg_max_connections",
                "PostgreSQL 实例配置的 max_connections 上限",
                value=pg.pg_max_connections,
            )

            inflight = GaugeMetricFamily(
                "margin_attempts_inflight",
                "当前未结束的 attempt 数量（按 pending / running 区分）",
                labels=["status"],
            )
            inflight.add_metric(["pending"], pg.inflight_pending)
            inflight.add_metric(["running"], pg.inflight_running)
            yield inflight

            yield GaugeMetricFamily(
                "margin_outbox_pending_rows",
                "Outbox 当前等待投递或过期重排的总行数（含超出单用户并发上限排队中的题）",
                value=pg.outbox_pending_rows,
            )
            yield GaugeMetricFamily(
                "margin_outbox_eligible_due_rows",
                "Outbox 当前满足单用户并发上限且已到投递时间的待发行数",
                value=pg.outbox_eligible_due_rows,
            )
            yield GaugeMetricFamily(
                "margin_outbox_oldest_pending_age_seconds",
                "Outbox 当前待发记录自首次创建以来的最大年龄（秒，含接管/补投复用行）",
                value=pg.outbox_oldest_pending_age_seconds,
            )

            attempts_5m = GaugeMetricFamily(
                "margin_attempts_finished_5m",
                "最近 5 分钟内结束的 attempt 数量（含随后触发自动重试的中间失败）",
                labels=["status"],
            )
            for st in ATTEMPT_TERMINAL_STATUSES:
                attempts_5m.add_metric([st], pg.attempts_finished_5m[st])
            yield attempts_5m

            deliveries_5m = GaugeMetricFamily(
                "margin_runs_delivery_5m",
                "最近 5 分钟走完执行链的终端交付分布（valid/degraded/abstained/failed/cancelled）",
                labels=["outcome"],
            )
            for outcome in DELIVERY_OUTCOMES:
                deliveries_5m.add_metric([outcome], pg.runs_delivery_5m[outcome])
            yield deliveries_5m

            llm_req_5m = GaugeMetricFamily(
                "margin_llm_requests_5m",
                "最近 5 分钟内模型 HTTP 调用结果汇总（aborted 为取消或失权主动中断，不计入故障）",
                labels=["outcome"],
            )
            for outcome in LLM_OUTCOMES:
                llm_req_5m.add_metric([outcome], pg.llm_requests_5m[outcome])
            yield llm_req_5m

            llm_by_model_5m = GaugeMetricFamily(
                "margin_llm_calls_by_model_5m",
                "最近 5 分钟按模型、阶段与结果细分的模型调用次数",
                labels=["model", "purpose", "outcome"],
            )
            for model, purpose, outcome, cnt in pg.llm_calls_by_model_5m:
                llm_by_model_5m.add_metric([model, purpose, outcome], cnt)
            yield llm_by_model_5m

            yield GaugeMetricFamily(
                "margin_llm_duration_p95_ms_5m",
                "最近 5 分钟单次模型 HTTP 请求耗时 P95（毫秒）",
                value=pg.llm_duration_p95_ms_5m,
            )
            yield GaugeMetricFamily(
                "margin_llm_ttft_p95_ms_5m",
                "最近 5 分钟流式模型调用首字延迟 TTFT P95（毫秒）",
                value=pg.llm_ttft_p95_ms_5m,
            )
            yield GaugeMetricFamily(
                "margin_llm_ttft_samples_5m",
                "最近 5 分钟参与 TTFT 统计的非空流式样本数",
                value=pg.llm_ttft_samples_5m,
            )
            yield GaugeMetricFamily(
                "margin_llm_slot_wait_p95_ms_5m",
                "最近 5 分钟模型并发信号量排队等牌耗时 P95（毫秒）",
                value=pg.llm_slot_wait_p95_ms_5m,
            )

            # ---- 五层容错与局部降级防线（5m 滑窗）----
            yield GaugeMetricFamily(
                "margin_defense_l1_http_retries_5m",
                "L1 防线：最近 5 分钟网关首包前 429/502/503 退牌退避重试调用次数",
                value=pg.l1_http_retries_5m,
            )
            yield GaugeMetricFamily(
                "margin_defense_l2_turn_retries_5m",
                "L2 防线：最近 5 分钟流式中断/超时单轮原地重做发起次数（已按 http_retry=0 去重）",
                value=pg.l2_turn_retries_5m,
            )
            l3 = GaugeMetricFamily(
                "margin_defense_l3_attempt_retries_5m",
                "L3 防线：最近 5 分钟整题免费自动重跑次数（区分原模型重跑与切换备用模型）",
                labels=["kind"],
            )
            for kind in L3_KINDS:
                l3.add_metric([kind], pg.l3_attempt_retries_5m[kind])
            yield l3

            yield GaugeMetricFamily(
                "margin_defense_l4_takeovers_5m",
                "L4 防线：最近 5 分钟实际发生的新 Worker 断点接管次数",
                value=pg.l4_takeovers_5m,
            )

            l5 = GaugeMetricFamily(
                "margin_defense_l5_degradations_5m",
                "L5 防线：最近 5 分钟局部降级与工具超时转可修正错误次数",
                labels=["kind"],
            )
            for kind in L5_KINDS:
                l5.add_metric([kind], pg.l5_degradations_5m[kind])
            yield l5

        if snap.redis_data is not None:
            slots_used = GaugeMetricFamily(
                "margin_model_slots_in_use",
                "各模型当前在 Redis 信号量中未过期的并发持牌数",
                labels=["model"],
            )
            slots_limit = GaugeMetricFamily(
                "margin_model_slots_limit",
                "各模型配置的全局并发上限",
                labels=["model"],
            )
            for model, used in snap.redis_data.slots_in_use.items():
                slots_used.add_metric([model], used)
                slots_limit.add_metric([model], snap.redis_data.slots_limit[model])
            yield slots_used
            yield slots_limit


_CLUSTER_COLLECTOR = ClusterSnapshotCollector()
API_REGISTRY.register(_CLUSTER_COLLECTOR)


def invalidate_api_metrics_cache() -> None:
    """清空 API 监控的 4s 快照缓存（供测试写入新账本后立即抓取验证）。"""
    _CLUSTER_COLLECTOR.invalidate()


def render_api_metrics(
    engine: Engine,
    redis_url: str,
    *,
    cache_ttl: float | None = None,
) -> tuple[bytes, str]:
    """生成 API /metrics 响应体（Prometheus 文本格式）与 Content-Type。"""
    _CLUSTER_COLLECTOR.bind(engine, redis_url, cache_ttl=cache_ttl)
    return generate_latest(API_REGISTRY), CONTENT_TYPE_LATEST


# ================================================================ Dispatcher 端点指标

DISPATCHER_REGISTRY = CollectorRegistry(auto_describe=True)

DISPATCHER_DISPATCHED_TOTAL = Counter(
    "margin_dispatcher_dispatched_total",
    "Dispatcher 成功投递到 RabbitMQ 并确认的 attempt 消息总数",
    registry=DISPATCHER_REGISTRY,
)
DISPATCHER_PUBLISH_ERRORS_TOTAL = Counter(
    "margin_dispatcher_publish_errors_total",
    "Dispatcher 向 RabbitMQ 发送消息或等待确认失败的次数",
    registry=DISPATCHER_REGISTRY,
)
OUTBOX_REDELIVERIES_TOTAL = Counter(
    "margin_outbox_redeliveries_total",
    "L5 队列对账：消息发出超退避窗口未认领而重置回 pending 补发的次数",
    registry=DISPATCHER_REGISTRY,
)
OUTBOX_DELIVERY_LOST_TOTAL = Counter(
    "margin_outbox_delivery_lost_total",
    "消息连续补发达上限仍无人认领、最终判为 delivery_lost 的次数",
    registry=DISPATCHER_REGISTRY,
)
LEASE_EXPIRED_REQUEUES_TOTAL = Counter(
    "margin_lease_expired_requeues_total",
    "L4 租约巡检：发现租约过期并重置 Outbox 等接管的次数（原 Worker 仍可能按规则 3a 自愈）",
    registry=DISPATCHER_REGISTRY,
)
LEASE_EXPIRED_TERMINAL_TOTAL = Counter(
    "margin_lease_expired_terminal_total",
    "租约过期且已达 3 次接管（worker_lost）或 20m 上限（deadline_exceeded）判失败次数",
    registry=DISPATCHER_REGISTRY,
)


@dataclass
class _DispatcherState:
    last_inspect_ts: float = 0.0
    rabbitmq_up: bool | None = None
    messages_ready: int = 0
    consumers: int = 0
    worker_capacity_slots: int = 0
    worker_free_slots: int = 0


class DispatcherStateCollector:
    """导出 Dispatcher 最近一轮巡检与派单后的内存状态快照。

    当 RabbitMQ 连不上（rabbitmq_up=0）时，故意不输出 consumers / free_slots 等依赖队列探测的指标，
    避免把“连不上 RabbitMQ”误报成“Worker 全部下线（consumers == 0）”。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = _DispatcherState()

    def record_inspection(
        self,
        *,
        inspected_at: float,
        rabbitmq_up: bool,
        messages_ready: int = 0,
        consumers: int = 0,
        worker_capacity_slots: int = 0,
        worker_free_slots: int = 0,
    ) -> None:
        with self._lock:
            self._state = _DispatcherState(
                last_inspect_ts=inspected_at,
                rabbitmq_up=rabbitmq_up,
                messages_ready=messages_ready,
                consumers=consumers,
                worker_capacity_slots=worker_capacity_slots,
                worker_free_slots=max(0, worker_free_slots),
            )

    def update_free_slots(self, free_slots: int) -> None:
        with self._lock:
            if self._state.rabbitmq_up:
                self._state.worker_free_slots = max(0, free_slots)

    def reset(self) -> None:
        with self._lock:
            self._state = _DispatcherState()

    def collect(self) -> Iterator[GaugeMetricFamily]:
        with self._lock:
            st = _DispatcherState(
                last_inspect_ts=self._state.last_inspect_ts,
                rabbitmq_up=self._state.rabbitmq_up,
                messages_ready=self._state.messages_ready,
                consumers=self._state.consumers,
                worker_capacity_slots=self._state.worker_capacity_slots,
                worker_free_slots=self._state.worker_free_slots,
            )

        if st.last_inspect_ts > 0:
            yield GaugeMetricFamily(
                "margin_dispatcher_last_inspect_timestamp_seconds",
                "Dispatcher 最近一次完成巡检的 Unix 秒时间戳（配合 time() 检测主循环卡死）",
                value=st.last_inspect_ts,
            )
        if st.rabbitmq_up is not None:
            yield GaugeMetricFamily(
                "margin_rabbitmq_up",
                "Dispatcher 能否正常探测 RabbitMQ 任务队列（1=正常，0=不可达）",
                value=int(st.rabbitmq_up),
            )
        if st.rabbitmq_up:
            yield GaugeMetricFamily(
                "margin_rabbitmq_messages_ready",
                "RabbitMQ 任务队列当前处于 ready 状态尚未被预取的消息数",
                value=st.messages_ready,
            )
            yield GaugeMetricFamily(
                "margin_rabbitmq_consumers",
                "RabbitMQ 任务队列当前在线的 Celery Worker 消费者数",
                value=st.consumers,
            )
            yield GaugeMetricFamily(
                "margin_worker_capacity_slots",
                "当前在线 Worker 总并发槽位数（消费者数 × worker_concurrency）",
                value=st.worker_capacity_slots,
            )
            yield GaugeMetricFamily(
                "margin_worker_free_slots",
                "Dispatcher 按 PG 在途任务算出的当前剩余可派发空闲槽位数",
                value=st.worker_free_slots,
            )


DISPATCHER_STATE = DispatcherStateCollector()
DISPATCHER_REGISTRY.register(DISPATCHER_STATE)


def render_dispatcher_metrics() -> tuple[bytes, str]:
    """生成 Dispatcher /metrics 响应体（供单测和集成测试直接断言）。"""
    return generate_latest(DISPATCHER_REGISTRY), CONTENT_TYPE_LATEST


def start_dispatcher_metrics_server(
    port: int = DISPATCHER_METRICS_PORT, host: str = "0.0.0.0"
) -> None:
    """在后台守护线程启动轻量 HTTP 服务暴露 Dispatcher 指标（固定 :9101/metrics）。"""
    start_http_server(port=port, addr=host, registry=DISPATCHER_REGISTRY)
