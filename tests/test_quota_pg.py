"""每小时提交配额与 /auth/me 配额字段的集成测试（真实 PostgreSQL）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

from __future__ import annotations

import threading

import pytest
from conftest import NO_TOKENS
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from margin import api, lease, runs
from margin.models import Attempt
from margin.settings import get_settings

pytestmark = pytest.mark.integration

OWNER = 1
QUESTION = "甲公司2023年营业收入是多少亿元？"


def finish_attempt(db, attempt_id: int) -> None:
    held = lease.claim(db, attempt_id, "worker-a")
    assert held is not None
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)


def test_quota_counts_submit_and_regenerate_and_preserves_idempotency_and_status_priority(
    db, make_client, monkeypatch
):
    """提交和重新生成共用每小时配额；满额后：
    1. 新提交与对已结束题的重新生成都返回 429 + Retry-After；
    2. 同一幂等键重试回放仍返回 202（内容冲突仍返回 409），不误报 429；
    3. 还在执行中的题点重新生成仍优先报 409，不存在的题仍报 404；
    4. /auth/me、登录返回以及另一个用户的配额各自准确独立。"""
    patched = get_settings().model_copy(update={"hourly_submission_limit": 3})
    monkeypatch.setattr(api, "get_settings", lambda: patched)

    alice = make_client("test_a")
    bob = make_client("test_b")

    assert alice.get("/auth/me").json() == {
        "username": "test_a", "quota_used": 0, "quota_limit": 3, **NO_TOKENS,
    }

    r1 = alice.post("/runs", json={"question": QUESTION}, headers={"Idempotency-Key": "k1"})
    assert r1.status_code == 202
    run1 = r1.json()["run_id"]
    finish_attempt(db, 1)

    regen1 = alice.post(f"/runs/{run1}/regenerate")
    assert regen1.status_code == 202
    assert alice.get("/auth/me").json()["quota_used"] == 2

    r2 = alice.post("/runs", json={"question": QUESTION}, headers={"Idempotency-Key": "k2"})
    assert r2.status_code == 202
    assert alice.get("/auth/me").json() == {
        "username": "test_a", "quota_used": 3, "quota_limit": 3, **NO_TOKENS,
    }

    # 已满 3/3：新提交 429
    blocked = alice.post("/runs", json={"question": QUESTION}, headers={"Idempotency-Key": "k3"})
    assert blocked.status_code == 429
    assert 3500 <= int(blocked.headers["retry-after"]) <= 3600
    assert blocked.json() == {"detail": "本小时提交次数已达上限，请 60 分钟后再试"}

    # run1 的第 2 次执行还没结束：此时点重新生成优先返回 409，等结束后再点才因满额返回 429
    assert alice.post(f"/runs/{run1}/regenerate").status_code == 409
    finish_attempt(db, 2)
    assert alice.post(f"/runs/{run1}/regenerate").status_code == 429

    # 不存在的题优先返回 404
    assert alice.post("/runs/999/regenerate").status_code == 404

    # 满额时旧幂等键重放仍返回 202 原 run_id；同键改内容仍返回 409
    replay = alice.post("/runs", json={"question": QUESTION}, headers={"Idempotency-Key": "k1"})
    assert (replay.status_code, replay.json()["run_id"]) == (202, run1)
    conflict = alice.post(
        "/runs", json={"question": "另一道题？"}, headers={"Idempotency-Key": "k1"}
    )
    assert conflict.status_code == 409

    # 不影响另一个用户
    assert bob.get("/auth/me").json()["quota_used"] == 0
    assert bob.post(
        "/runs", json={"question": QUESTION}, headers={"Idempotency-Key": "b1"}
    ).status_code == 202


def test_concurrent_submissions_for_last_slot_never_exceed_limit(db):
    """同一个用户已有 1/2 次，8 个并发请求同时争最后 1 个名额：
    users 行上的 FOR UPDATE 锁把它们串行化，严格只放行 1 个、其余 7 个全部抛 QuotaExceeded。"""
    runs.create_run(db, OWNER, "init", QUESTION, None, "num", "DeepSeek", hourly_limit=2)
    barrier = threading.Barrier(8, timeout=5.0)
    accepted = 0
    rejected = 0
    lock = threading.Lock()

    def contend(idx: int) -> None:
        nonlocal accepted, rejected
        barrier.wait()
        try:
            runs.create_run(
                db, OWNER, f"race_{idx}", QUESTION, None, "num", "DeepSeek", hourly_limit=2
            )
            with lock:
                accepted += 1
        except runs.QuotaExceeded:
            with lock:
                rejected += 1

    threads = [threading.Thread(target=contend, args=(i,), daemon=True) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert (accepted, rejected) == (1, 7)
    with Session(db) as session:
        total = session.scalar(select(func.count()).select_from(Attempt))
    assert total == 2


def test_sliding_window_and_lowered_limit_compute_accurate_retry_after(db):
    """滑动 1 小时窗口与 Retry-After 基准：
    3 条分别在 50 分钟前、30 分钟前、10 分钟前提交的记录——
    上限 3 时需等最早那条（约 10 分钟），临时把上限调低到 2 时需等倒数第 2 条（约 30 分钟）；
    最早那条滑出 1 小时后立刻恢复可提交。"""
    for i in range(3):
        runs.create_run(db, OWNER, f"w_{i}", QUESTION, None, "num", "DeepSeek", hourly_limit=10)

    with db.begin() as conn:
        for attempt_id, mins in [(1, 50), (2, 30), (3, 10)]:
            conn.execute(
                text(f"UPDATE attempts SET created_at = now() - interval '{mins} minutes' "
                     f"WHERE id = {attempt_id}")
            )

    with pytest.raises(runs.QuotaExceeded) as at_3:
        runs.create_run(db, OWNER, "over_3", QUESTION, None, "num", "DeepSeek", hourly_limit=3)
    assert 590 <= at_3.value.retry_after <= 605

    with pytest.raises(runs.QuotaExceeded) as at_2:
        runs.create_run(db, OWNER, "over_2", QUESTION, None, "num", "DeepSeek", hourly_limit=2)
    assert 1790 <= at_2.value.retry_after <= 1805

    # 最早那条滑出 1 小时窗口后，已用降为 2，上限 3 下新提交放行
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET created_at = now() - interval '61 minutes' WHERE id = 1")
        )
    assert runs.count_recent_attempts(db, OWNER) == 2
    run_id, created = runs.create_run(
        db, OWNER, "recovered", QUESTION, None, "num", "DeepSeek", hourly_limit=3
    )
    assert created is True and run_id > 0


def test_recent_attempts_query_uses_created_at_index_over_history(db):
    """历史表攒下大量旧执行记录后，近 1 小时配额查询走 ix_attempts_created_at 索引而不全表扫描。"""
    run_id, _ = runs.create_run(db, OWNER, "hist", QUESTION, None, "num", "DeepSeek")
    with db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO attempts (run_id, attempt_no, trigger, model, status, created_at) "
                "SELECT :rid, g, 'regenerate', 'DeepSeek', 'completed', "
                "       now() - interval '3 days' - (g || ' minutes')::interval "
                "FROM generate_series(2, 500) AS g"
            ),
            {"rid": run_id},
        )
        conn.execute(text("ANALYZE attempts"))
        plan_rows = conn.execute(
            text(
                "EXPLAIN SELECT attempts.created_at FROM attempts "
                "JOIN runs ON runs.id = attempts.run_id "
                "WHERE runs.owner_id = :uid "
                "  AND attempts.created_at > now() - interval '1 hour' "
                "ORDER BY attempts.created_at ASC"
            ),
            {"uid": OWNER},
        ).scalars().all()

    plan_text = "\n".join(plan_rows)
    assert "ix_attempts_created_at" in plan_text
    assert "Index Cond: (created_at >" in plan_text
