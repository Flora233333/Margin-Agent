"""Prometheus 双端点监控指标集成测试（真实 PostgreSQL + Redis）。

覆盖场景：
  1. API /metrics 跟踪非流式路由耗时、把未匹配 404 折叠为 unmatched 防高基数、精确跟踪 SSE 流开闭；
  2. 5 分钟滑窗准确区分“L3 备用模型救回的 Attempt 中间失败”与“终端用户四类交付结果”，
     并覆盖 L1～L5 五层防线指标及 Redis ZCOUNT 未过期令牌只读统计；
  3. Redis 故障时 /metrics 独立降级（margin_redis_up=0），保留 PG 指标且不伪造 0 持牌数；
  4. Dispatcher 指标导出 Unix 巡检时间戳，并在 RabbitMQ 探测失败时隐藏 consumers 防误报。
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from kombu.exceptions import OperationalError as KombuOperationalError
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import text
from sqlalchemy.orm import Session

from margin import dispatcher, lease, metrics, runs
from margin.api import app, get_redis_url
from margin.models import Attempt, LLMCall, Outbox, Step
from margin.semaphore import ModelSemaphore
from margin.settings import get_settings

pytestmark = pytest.mark.integration


def parse_metrics(raw: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """把 Prometheus 文本格式解析为 {(样本名, 排序标签元组): 浮点值} 字典，方便精确断言。"""
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for family in text_string_to_metric_families(raw):
        for sample in family.samples:
            labels = tuple(sorted(sample.labels.items()))
            samples[(sample.name, labels)] = float(sample.value)
    return samples


def val(
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float],
    name: str,
    **labels: str,
) -> float:
    return samples[(name, tuple(sorted(labels.items())))]


def latest_attempt_id(db, run_id: int) -> int:
    with Session(db) as s:
        row = (
            s.query(Attempt)
            .filter_by(run_id=run_id)
            .order_by(Attempt.attempt_no.desc())
            .first()
        )
        assert row is not None
        return row.id


def test_api_metrics_tracks_routes_collapses_404_and_tracks_live_sse_stream(
    db, client, live_redis
):
    """未匹配 404 路径折叠为 unmatched 防标签爆炸；SSE 流打开期间连接数为 1，流结束后立即归 0。"""
    metrics.invalidate_api_metrics_cache()

    assert client.get("/scan-probe-a").status_code == 404
    assert client.get("/scan-probe-b").status_code == 404
    created = client.post(
        "/runs",
        json={"question": "甲公司2023年营业收入是多少亿元？"},
        headers={"Idempotency-Key": "m6-sse-1"},
    )
    assert created.status_code == 202
    run_id = created.json()["run_id"]
    assert client.get(f"/runs/{run_id}").status_code == 200

    # TestClient 单实例不支持跨线程并发发请求（内部共用一个 BlockingPortal）：
    # 主线程阻塞读 /events 长流，后台线程在流打开期间抓取指标快照，随后取消题目让流自然收尾。
    during_holder: dict[str, dict[tuple[str, tuple[tuple[str, str], ...]], float]] = {}

    def observe_and_cancel() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw = metrics.render_api_metrics(db, get_settings().redis_url, cache_ttl=0.0)[0]
            parsed = parse_metrics(raw.decode("utf-8"))
            if val(parsed, "margin_sse_active_connections") >= 1.0:
                during_holder["metrics"] = parsed
                break
            time.sleep(0.05)
        runs.cancel_run(db, 1, run_id, live_redis=live_redis)

    observer = threading.Thread(target=observe_and_cancel, daemon=True)
    observer.start()
    sse_resp = client.get(f"/runs/{run_id}/events")
    observer.join(timeout=5.0)

    assert sse_resp.status_code == 200
    assert "event: attempt_cancelled" in sse_resp.text
    assert "metrics" in during_holder
    assert val(during_holder["metrics"], "margin_sse_active_connections") == 1.0

    metrics.invalidate_api_metrics_cache()
    after = parse_metrics(client.get("/metrics").text)
    assert val(after, "margin_sse_active_connections") == 0.0
    assert (
        val(
            after,
            "margin_http_requests_total",
            method="GET",
            route="/runs/{run_id}",
            status="200",
        )
        >= 1.0
    )
    assert (
        val(after, "margin_http_requests_total", method="GET", route="unmatched", status="404")
        >= 2.0
    )
    # /metrics 抓取自身不应计入业务 HTTP 请求计数
    assert not any(
        dict(labels).get("route") == "/metrics"
        for (name, labels) in after
        if name == "margin_http_requests_total"
    )


def test_api_metrics_aggregates_five_defenses_merges_l3_chains_and_ignores_expired_slots(
    db, client, live_redis
):
    """核验 L1～L5 五层防线统计、L3 自动重试链合并、escalate 弃答分类及 Redis 未过期持牌数。"""
    now = datetime.now(UTC)
    # 使用随机专属测试模型名，绝不删除开发环境正在运行的真实 DeepSeek 信号量键
    test_model = f"test-metrics-{uuid.uuid4().hex[:8]}"
    slot_key = f"model_slots:{test_model}"
    live_redis.delete(slot_key)
    sem = ModelSemaphore(live_redis, default_limit=3)
    held_token = sem.try_acquire(test_model)
    assert held_token is not None
    try:
        # 往同一个 ZSET 额外塞一张已过期 5 秒、尚未被下次抢牌清理的死令牌：ZCOUNT 必须忽略它，仍报 1
        sec, usec = live_redis.time()
        now_ms = int(sec) * 1000 + int(usec) // 1000
        live_redis.zadd(slot_key, {"expired-dead-token": now_ms - 5000})

        # Run 1：主模型失败后 L3 切备用模型 GLM 成功交付 -> 终端交付应算 valid=1, failed=0
        r1, _ = runs.create_run(db, 1, "m6-r1", "问题一", None, "num", "DeepSeek")
        a1 = latest_attempt_id(db, r1)
        held1 = lease.claim(db, a1, "w1")
        assert held1 is not None
        assert lease.fail(db, held1, "llm_http_502", retry_model="GLM") is True
        a1_retry = latest_attempt_id(db, r1)
        held1_retry = lease.claim(db, a1_retry, "w2")
        assert held1_retry is not None
        lease.finish(
            db,
            held1_retry,
            {"name": "finalize", "submitted": ["120.5"], "raw": ["120.5"]},
            None,
            {"text": "营收为 120.5 亿元 [1]。", "cited": [1]},
        )

        # Run 2：理解降级 + 无引文放行 + 撰写降级（written.error） + L4 接管 + L5 tool_timeout
        r2, _ = runs.create_run(db, 1, "m6-r2", "问题二", None, None, "DeepSeek")
        a2 = latest_attempt_id(db, r2)
        with Session(db) as s, s.begin():
            att2 = s.get(Attempt, a2)
            assert att2 is not None
            att2.status = "completed"
            att2.lease_epoch = 2
            att2.final = {
                "name": "finalize",
                "submitted": ["结论"],
                "raw": ["结论"],
                "uncited": True,
                "written": {"error": "llm_http_502"},
            }
            att2.finished_at = now
            s.add(
                Step(
                    attempt_id=a2,
                    step_no=0,
                    turn=0,
                    tool_name="search_docs",
                    arguments="{}",
                    result={"ok": False, "error": "tool_timeout"},
                    reasoning=None,
                    llm_ms=30000,
                    prompt_tokens=100,
                    completion_tokens=10,
                )
            )
            runs.add_event(
                s,
                r2,
                "run_understood",
                {"title": "问题二", "label": None, "answer_format": "text", "degraded": True},
            )
            runs.add_event(s, r2, "attempt_started",
                           {"attempt_id": a2, "epoch": 2, "is_takeover": True})

        # Run 3：completed 但 violation 非空（无 final） -> 归入交付 failed，绝不误算 valid
        r3, _ = runs.create_run(db, 1, "m6-r3", "问题三", None, "num", "DeepSeek")
        a3 = latest_attempt_id(db, r3)
        held3 = lease.claim(db, a3, "w1")
        assert held3 is not None
        lease.finish(db, held3, None, "repeated_tool_error")

        # Run 4：用户主动取消 + 留下 LLMCallAborted 账单，另写入 L1 与 L2 重试账单
        r4, _ = runs.create_run(db, 1, "m6-r4", "问题四", None, "num", "DeepSeek")
        a4 = latest_attempt_id(db, r4)
        runs.cancel_run(db, 1, r4, live_redis=live_redis)

        # Run 5：模型合规调用 escalate 放弃作答 -> 单列为 abstained，既不算 valid 也不算 failed
        r5, _ = runs.create_run(db, 1, "m6-r5", "问题五", None, "text", "DeepSeek")
        a5 = latest_attempt_id(db, r5)
        held5 = lease.claim(db, a5, "w1")
        assert held5 is not None
        lease.finish(
            db,
            held5,
            {"name": "escalate", "reason": "语料无相关披露"},
            None,
            {"text": "现有语料未检索到相关披露。", "cited": []},
        )

        with Session(db) as s, s.begin():
            s.add_all(
                [
                    # L1 首包前重试
                    LLMCall(
                        attempt_id=a1,
                        lease_epoch=1,
                        purpose="harness",
                        step_no=0,
                        turn_retry=0,
                        http_retry=1,
                        model="DeepSeek",
                        started_at=now,
                        wait_ms=25,
                        first_token_ms=None,
                        duration_ms=200,
                        prompt_tokens=None,
                        completion_tokens=None,
                        status="llm_http_502",
                    ),
                    # L2 单轮重做（同一轮重做里若又发生 http_retry=1，L2 按 http_retry=0 计 1 次）
                    LLMCall(
                        attempt_id=a1_retry,
                        lease_epoch=1,
                        purpose="harness",
                        step_no=1,
                        turn_retry=1,
                        http_retry=0,
                        model="GLM",
                        started_at=now,
                        wait_ms=10,
                        first_token_ms=180,
                        duration_ms=900,
                        prompt_tokens=500,
                        completion_tokens=80,
                        status="llm_http_429",
                    ),
                    LLMCall(
                        attempt_id=a1_retry,
                        lease_epoch=1,
                        purpose="harness",
                        step_no=1,
                        turn_retry=1,
                        http_retry=1,
                        model="GLM",
                        started_at=now,
                        wait_ms=40,
                        first_token_ms=150,
                        duration_ms=850,
                        prompt_tokens=500,
                        completion_tokens=90,
                        status="ok",
                    ),
                    # 用户取消引起的主动中断：归入 aborted，不污染 error
                    LLMCall(
                        attempt_id=a4,
                        lease_epoch=1,
                        purpose="harness",
                        step_no=0,
                        turn_retry=0,
                        http_retry=0,
                        model="DeepSeek",
                        started_at=now,
                        wait_ms=0,
                        first_token_ms=120,
                        duration_ms=300,
                        prompt_tokens=None,
                        completion_tokens=None,
                        status="LLMCallAborted",
                    ),
                    # 本地 20 分钟整题预算耗尽：同样归入本地中断 aborted，不误判为上游模型网关错误
                    LLMCall(
                        attempt_id=a3,
                        lease_epoch=1,
                        purpose="harness",
                        step_no=2,
                        turn_retry=0,
                        http_retry=0,
                        model="DeepSeek",
                        started_at=now,
                        wait_ms=0,
                        first_token_ms=None,
                        duration_ms=1500,
                        prompt_tokens=None,
                        completion_tokens=None,
                        status="deadline_exceeded",
                    ),
                ]
            )

        metrics.invalidate_api_metrics_cache()
        resp = client.get("/metrics")
        assert resp.status_code == 200
        m = parse_metrics(resp.text)

        assert val(m, "margin_pg_up") == 1.0
        assert val(m, "margin_redis_up") == 1.0
        assert val(m, "margin_db_pool_capacity") == 10.0
        assert val(m, "margin_model_slots_in_use", model=test_model) == 1.0
        assert val(m, "margin_model_slots_limit", model=test_model) == float(
            get_settings().model_max_concurrency
        )

        # Attempt 原始结束：1 failed, 4 completed, 1 cancelled
        assert val(m, "margin_attempts_finished_5m", status="failed") == 1.0
        assert val(m, "margin_attempts_finished_5m", status="completed") == 4.0
        assert val(m, "margin_attempts_finished_5m", status="cancelled") == 1.0

        # 执行链最终交付：r1(valid), r2(degraded), r3(failed), r4(cancelled), r5(abstained)
        assert val(m, "margin_runs_delivery_5m", outcome="valid") == 1.0
        assert val(m, "margin_runs_delivery_5m", outcome="degraded") == 1.0
        assert val(m, "margin_runs_delivery_5m", outcome="abstained") == 1.0
        assert val(m, "margin_runs_delivery_5m", outcome="failed") == 1.0
        assert val(m, "margin_runs_delivery_5m", outcome="cancelled") == 1.0

        # 五层防线精确核对
        assert val(m, "margin_defense_l1_http_retries_5m") == 2.0
        assert val(m, "margin_defense_l2_turn_retries_5m") == 1.0
        assert val(m, "margin_defense_l3_attempt_retries_5m", kind="fallback_switched") == 1.0
        assert val(m, "margin_defense_l3_attempt_retries_5m", kind="same_model") == 0.0
        assert val(m, "margin_defense_l4_takeovers_5m") == 1.0
        assert val(m, "margin_defense_l5_degradations_5m", kind="compose_degraded") == 1.0
        assert val(m, "margin_defense_l5_degradations_5m", kind="understand_degraded") == 1.0
        assert val(m, "margin_defense_l5_degradations_5m", kind="uncited_accepted") == 1.0
        assert val(m, "margin_defense_l5_degradations_5m", kind="tool_timeout") == 1.0

        # LLM 调用结果：1 ok, 2 error, 2 aborted（取消与本地 deadline_exceeded 均不混进 error）
        assert val(m, "margin_llm_requests_5m", outcome="ok") == 1.0
        assert val(m, "margin_llm_requests_5m", outcome="error") == 2.0
        assert val(m, "margin_llm_requests_5m", outcome="aborted") == 2.0
        assert val(m, "margin_llm_ttft_samples_5m") == 3.0
        assert val(m, "margin_llm_ttft_p95_ms_5m") > 0.0
    finally:
        sem.release(test_model, held_token)
        live_redis.delete(slot_key)


def test_api_metrics_isolates_redis_failure_without_emitting_fake_zero_slots(db, client):
    """Redis 不可达时：/metrics 返回 200，redis_up=0、pg_up=1，且不伪造 0 持牌指标。"""
    metrics.invalidate_api_metrics_cache()
    app.dependency_overrides[get_redis_url] = lambda: "redis://127.0.0.1:1/0"

    resp = client.get("/metrics")
    assert resp.status_code == 200
    m = parse_metrics(resp.text)

    assert val(m, "margin_pg_up") == 1.0
    assert val(m, "margin_redis_up") == 0.0
    assert not any(name == "margin_model_slots_in_use" for (name, _) in m)


def test_api_metrics_still_exports_db_pool_saturation_when_pg_is_down(client):
    """PG 不可达时：margin_pg_up=0，但进程内连接池水位与容量仍照常导出不丢失。"""
    from margin.api import get_db
    from margin.db import make_engine

    dead_engine = make_engine(
        "postgresql://margin:margin_dev@127.0.0.1:1/margin?connect_timeout=1"
    )
    try:
        app.dependency_overrides[get_db] = lambda: dead_engine
        metrics.invalidate_api_metrics_cache()
        resp = client.get("/metrics")
        assert resp.status_code == 200
        m = parse_metrics(resp.text)
        assert val(m, "margin_pg_up") == 0.0
        assert val(m, "margin_db_pool_capacity") == 10.0
        assert val(m, "margin_db_pool_checked_out") == 0.0
        assert not any(name == "margin_outbox_pending_rows" for (name, _) in m)
    finally:
        dead_engine.dispose()


def test_api_metrics_exports_exhausted_business_pool_without_waiting_on_pool_timeout(db, client):
    """真实占满业务连接池（3/3）时：/metrics 不等 30s pool_timeout，立即导出 3/3 水位与 PG 指标。"""
    from sqlalchemy import create_engine

    from margin.api import get_db

    small_engine = create_engine(db.url, pool_size=2, max_overflow=1, pool_timeout=5.0)
    held_conns = [small_engine.connect() for _ in range(3)]
    try:
        app.dependency_overrides[get_db] = lambda: small_engine
        metrics.invalidate_api_metrics_cache()
        t0 = time.perf_counter()
        resp = client.get("/metrics")
        elapsed = time.perf_counter() - t0
        assert resp.status_code == 200
        assert elapsed < 2.0
        m = parse_metrics(resp.text)
        assert val(m, "margin_db_pool_capacity") == 3.0
        assert val(m, "margin_db_pool_checked_out") == 3.0
        assert val(m, "margin_pg_up") == 1.0
    finally:
        for conn in held_conns:
            conn.close()
        small_engine.dispose()


def test_cleanup_loadtest_data_uses_literal_prefix_and_preserves_ltabc_account(
    db, monkeypatch
):
    """压测清理用 starts_with('lt_') 字面量匹配，绝不因 SQL LIKE '_' 通配误删 ltabc 等真实用户。"""
    import sys
    from pathlib import Path

    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from loadtest import run_suite

    from margin.auth import set_password

    monkeypatch.setattr(run_suite, "get_engine", lambda: db)
    set_password(db, "lt_user_01", "temp-pass")
    set_password(db, "ltabc", "real-user-pass")
    with db.connect() as conn:
        lt_id = int(
            conn.execute(text("SELECT id FROM users WHERE username = 'lt_user_01'")).scalar_one()
        )
        real_id = int(
            conn.execute(text("SELECT id FROM users WHERE username = 'ltabc'")).scalar_one()
        )
    runs.create_run(db, lt_id, "lt-k1", "压测题", None, "num", "DeepSeek")
    real_run_id, _ = runs.create_run(db, real_id, "real-k1", "真实用户题", None, "num", "DeepSeek")

    cleaned = run_suite.cleanup_loadtest_data("lt_")
    assert cleaned == {"deleted_users": 1, "deleted_runs": 1}

    with db.connect() as conn:
        remaining_users = {
            r[0] for r in conn.execute(text("SELECT username FROM users")).all()
        }
        remaining_runs = [
            int(r[0]) for r in conn.execute(text("SELECT id FROM runs")).all()
        ]
    assert "lt_user_01" not in remaining_users
    assert "ltabc" in remaining_users
    assert remaining_runs == [real_run_id]


def test_dispatcher_metrics_exports_unix_timestamp_and_omits_consumers_on_broker_outage(db):
    """Dispatcher 导出 Unix 秒时间戳；RabbitMQ 断连时隐藏 consumers 防误报 Worker 全挂。"""
    metrics.DISPATCHER_STATE.reset()
    disp_run_id, _ = runs.create_run(db, 1, "m6-disp-1", "调度监控测试", None, "num", "DeepSeek")
    attempt_id = latest_attempt_id(db, disp_run_id)

    before_dispatched = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8")).get(
        ("margin_dispatcher_dispatched_total", ()), 0.0
    )
    before_errors = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8")).get(
        ("margin_dispatcher_publish_errors_total", ()), 0.0
    )
    before_redeliveries = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8")).get(
        ("margin_outbox_redeliveries_total", ()), 0.0
    )

    # 1. 探测正常：Unix 时间戳与当前墙上时钟相差 < 10 秒，槽位与消费者准确导出
    with patch.object(
        dispatcher,
        "read_queue_state",
        return_value=dispatcher.QueueState(ready=0, consumers=1),
    ):
        dispatcher.inspect_once(db, "amqp://unused", worker_concurrency=4)

    m_ok = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8"))
    assert abs(val(m_ok, "margin_dispatcher_last_inspect_timestamp_seconds") - time.time()) < 10.0
    assert val(m_ok, "margin_rabbitmq_up") == 1.0
    assert val(m_ok, "margin_rabbitmq_consumers") == 1.0
    assert val(m_ok, "margin_worker_capacity_slots") == 4.0
    assert val(m_ok, "margin_worker_free_slots") == 4.0

    # 2. 发送失败记 publish_errors_total，随后恢复发送记 dispatched_total 并扣减 free_slots
    def fail_publish(_aid: int) -> None:
        raise KombuOperationalError("broker timeout")

    assert dispatcher.dispatch_once(db, fail_publish, capacity=4) == 0
    with Session(db) as s, s.begin():
        ob = s.query(Outbox).filter_by(attempt_id=attempt_id).one()
        ob.next_attempt_at = datetime.now(UTC)
    assert dispatcher.dispatch_once(db, lambda _aid: None, capacity=4) == 1

    # 3. 模拟发出超过 2 分钟未被认领，触发 resend_lost 记 redeliveries_total
    with db.begin() as conn:
        conn.execute(
            text("UPDATE outbox SET sent_at = now() - interval '2 minutes' WHERE attempt_id = :a"),
            {"a": attempt_id},
        )
    resent, _ = dispatcher.resend_lost(db, dispatcher.QueueState(ready=0, consumers=1))
    assert resent == [attempt_id]

    m_after = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8"))
    assert val(m_after, "margin_dispatcher_publish_errors_total") == before_errors + 1.0
    assert val(m_after, "margin_dispatcher_dispatched_total") == before_dispatched + 1.0
    assert val(m_after, "margin_outbox_redeliveries_total") == before_redeliveries + 1.0

    # 4. RabbitMQ 探测失败（返回 None）：margin_rabbitmq_up=0，且绝不输出 consumers=0 误导告警
    with patch.object(dispatcher, "read_queue_state", return_value=None):
        dispatcher.inspect_once(db, "amqp://unused", worker_concurrency=4)
    m_down = parse_metrics(metrics.render_dispatcher_metrics()[0].decode("utf-8"))
    assert val(m_down, "margin_rabbitmq_up") == 0.0
    assert ("margin_rabbitmq_consumers", ()) not in m_down
