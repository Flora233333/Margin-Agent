"""任务创建、幂等、租约与 epoch 的集成测试（真实 PostgreSQL）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

import threading
import time

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from margin import lease, runs
from margin.harness import Step
from margin.models import Attempt, Event, Outbox, Run
from margin.models import Step as StepRow
from margin.understand import Understanding

pytestmark = pytest.mark.integration

OWNER = 1  # 迁移预置的开发用户


def submit(db, key="k1", question="甲公司2023年营业收入是多少亿元？"):
    return runs.create_run(db, OWNER, key, question, None, "num", "DeepSeek")


def count(db, model) -> int:
    with db.connect() as conn:
        return conn.scalar(select(func.count()).select_from(model))


def make_step(step_no=0) -> Step:
    return Step(
        step_no,
        step_no,
        "先检索",
        "search_docs",
        '{"query": "甲公司"}',
        {"ok": True, "data": {}},
        1.5,
        {"prompt_tokens": 900, "completion_tokens": 40},
    )


def test_same_idempotency_key_creates_only_one_run(db):
    """网络超时后前端重试、用户连点两下：同一个幂等键只能建一个 run、投递一次。"""
    first = submit(db)
    second = submit(db)

    assert first == (first[0], True)
    assert second == (first[0], False)
    assert (count(db, Run), count(db, Attempt), count(db, Outbox)) == (1, 1, 1)


def test_same_idempotency_key_with_different_question_is_rejected(db):
    """幂等键相同但内容不同，多半是前端 bug：拒绝，而不是悄悄返回旧题的结果。"""
    submit(db)
    with pytest.raises(runs.IdempotencyConflict):
        submit(db, question="乙公司的票面利率是多少？")


def test_duplicate_delivery_is_executed_only_once(db):
    """同一个 attempt 被投递两次（outbox 重复投递），只有第一个 worker 能领到。"""
    submit(db)
    first = lease.claim(db, 1, "worker-a")
    second = lease.claim(db, 1, "worker-b")

    assert first.epoch == 1
    assert first.task == {"question": "甲公司2023年营业收入是多少亿元？", "options": None,
                          "answer_format": "num", "require_citation": True}
    assert second is None


def test_step_from_replaced_worker_is_rejected_and_not_written(db):
    """执行权已被取代（epoch 变了）的 worker 提交步骤：整个事务回滚，步骤和事件都不留下。"""
    submit(db)
    old = lease.claim(db, 1, "worker-a")
    with db.begin() as conn:  # 模拟执行权被取代：epoch 已经前进
        conn.execute(update(Attempt).where(Attempt.id == 1).values(lease_epoch=2))
    events_before = count(db, Event)

    with pytest.raises(lease.LeaseLost):
        lease.commit_step(db, old, make_step())
    assert count(db, StepRow) == 0
    assert count(db, Event) == events_before


def test_fenced_old_worker_cannot_commit_step_understanding_finish_or_fail(db):
    """故障注入 #2：worker A 租约过期并被 worker B 接管（epoch 1 -> 2）后，
    旧 worker A 无论调 commit_step、save_understanding、finish 还是 fail 全部抛 LeaseLost 回滚，
    库里零脏步骤、零脏事件，且不篡改 B 正在运行的任务状态；租约未过期的同伴不受影响。"""
    submit(db, key="dead")
    submit(db, key="alive")
    old_a = lease.claim(db, 1, "worker-a")
    alive = lease.claim(db, 2, "worker-c")
    assert old_a is not None and alive is not None

    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() - interval '2 minutes' WHERE id = 1")
        )
    # 第 1 次过期：巡检只把 outbox 置回 pending 等接管，还不把任务判死
    assert lease.requeue_expired_leases(db) == ([1], [])

    new_b = lease.claim(db, 1, "worker-b")
    assert new_b is not None and new_b.epoch == 2
    events_before = count(db, Event)

    with pytest.raises(lease.LeaseLost):
        lease.commit_step(db, old_a, make_step())
    with pytest.raises(lease.LeaseLost):
        lease.save_understanding(
            db, old_a, Understanding(title="脏标题", label=None, answer_format="num")
        )
    with pytest.raises(lease.LeaseLost):
        lease.finish(db, old_a, {"name": "finalize", "submitted": ["0"]}, None)
    with pytest.raises(lease.LeaseLost):
        lease.fail(db, old_a, "ReadTimeout")
    with pytest.raises(lease.LeaseLost):
        lease.fail(db, old_a, "llm_http_502", retry_model="GLM")

    assert count(db, Attempt) == 2  # 被取代的旧 worker 也绝不能越权派生出第 2 层自动重试
    assert count(db, StepRow) == 0
    assert count(db, Event) == events_before
    assert lease.renew(db, alive)
    assert lease.renew(db, new_b)
    detail = runs.get_run(db, OWNER, 1)
    assert (detail["status"], detail["title"]) == ("running", None)


def test_poison_attempt_stops_at_three_takeovers_with_worker_lost_and_respects_deadline(db):
    """故障注入 #7 + 截止时间：
    1. 一跑就崩的毒任务最多允许接管 3 次，且截止时间保持第一次领取时定下的不变；
       第 3 次接管再过期后，即使巡检未跑，迟到消息调 claim() 也会被拒，巡检随后落定 worker_lost；
    2. 过了截止时间的过期任务拒绝接管并由巡检判 deadline_exceeded。"""
    submit(db, key="poison")
    first_deadline = None
    for expected_epoch in (1, 2, 3, 4):
        held = lease.claim(db, 1, f"worker-{expected_epoch}")
        assert held is not None and held.epoch == expected_epoch
        with db.connect() as conn:
            deadline = conn.scalar(select(Attempt.deadline_at).where(Attempt.id == 1))
        if first_deadline is None:
            first_deadline = deadline
        else:
            assert deadline == first_deadline  # 接管绝不重新计时

        with db.begin() as conn:
            conn.execute(
                text("UPDATE attempts SET lease_until = now() - interval '10 seconds' WHERE id = 1")
            )
        if expected_epoch < 4:
            assert lease.requeue_expired_leases(db) == ([1], [])

    # 已接管 3 次又过期：巡检前若有迟到重复消息到达 worker，claim() 直接拒绝，绝不领出第 5 代
    assert lease.claim(db, 1, "late-worker") is None
    assert lease.requeue_expired_leases(db) == ([], [1])
    detail = runs.get_run(db, OWNER, 1)
    assert (detail["status"], detail["attempts"][0]["error"]) == ("failed", "worker_lost")

    # 另一道第一次执行就过了截止时间、之后失联的题：禁止接管，巡检直接判 deadline_exceeded
    submit(db, key="overtime")
    overtime = lease.claim(db, 2, "worker-slow")
    assert overtime is not None and overtime.epoch == 1
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE attempts SET deadline_at = now() - interval '1 minute', "
                "lease_until = now() - interval '10 seconds' WHERE id = 2"
            )
        )
    assert lease.claim(db, 2, "worker-rescue") is None
    assert lease.requeue_expired_leases(db) == ([], [2])
    detail2 = runs.get_run(db, OWNER, 2)
    assert (detail2["status"], detail2["attempts"][0]["error"]) == ("failed", "deadline_exceeded")

    # 离截止时间只剩 0.15 秒时接管，但等行锁跨过了它：拿到锁后重取时钟必须当场拒领
    submit(db, key="lock-cross-deadline")
    assert lease.claim(db, 3, "worker-init") is not None
    with db.begin() as conn:
        conn.execute(
            text(
                "UPDATE attempts SET deadline_at = clock_timestamp() + interval '0.15 seconds', "
                "lease_until = clock_timestamp() - interval '5 seconds' WHERE id = 3"
            )
        )
    lock_ready = threading.Event()
    release_lock = threading.Event()

    def hold_row_past_deadline() -> None:
        with Session(db) as s, s.begin():
            s.execute(select(Attempt).where(Attempt.id == 3).with_for_update()).scalar_one()
            lock_ready.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_row_past_deadline, daemon=True)
    holder.start()
    assert lock_ready.wait(timeout=1.0)

    claimed_result: list[object] = []
    claimer = threading.Thread(
        target=lambda: claimed_result.append(lease.claim(db, 3, "worker-late")), daemon=True
    )
    claimer.start()
    time.sleep(0.25)  # 让 claim() 在等锁期间跨过截止时间
    release_lock.set()
    holder.join(timeout=2.0)
    claimer.join(timeout=2.0)
    assert claimed_result == [None]


def test_events_are_numbered_continuously_in_commit_order(db):
    """SSE 断线重连按 seq 补发：同一个 run 的事件序号必须从 1 开始连续、不重复、不跳号。"""
    submit(db)
    held = lease.claim(db, 1, "worker-a")
    lease.commit_step(db, held, make_step(0))
    lease.commit_step(db, held, make_step(1))
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    events, status = runs.events_after(db, OWNER, 1, after_seq=0)
    assert [(e.seq, e.type) for e in events] == [
        (1, "attempt_queued"), (2, "attempt_started"), (3, "step"), (4, "step"),
        (5, "attempt_finished")]
    assert status == "completed"
    assert [e.seq for e in runs.events_after(db, OWNER, 1, after_seq=3)[0]] == [4, 5]


def test_regenerate_is_rejected_while_an_attempt_is_still_active(db):
    """还在执行时又点“重新生成”：拒绝，否则同一道题会有两个执行同时跑。"""
    submit(db)
    with pytest.raises(runs.RunBusy):
        runs.regenerate(db, OWNER, 1)


def test_regenerate_after_finish_starts_new_attempt_and_keeps_history(db):
    """重新生成：新建第 2 次执行并投递；第 1 次的步骤和结果原样保留。"""
    submit(db)
    held = lease.claim(db, 1, "worker-a")
    lease.commit_step(db, held, make_step())
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    assert runs.regenerate(db, OWNER, 1) == 2
    detail = runs.get_run(db, OWNER, 1)
    assert detail["status"] == "queued"
    assert [(a["attempt_no"], a["trigger"], a["status"], len(a["steps"]))
            for a in detail["attempts"]] == [(1, "submit", "completed", 1),
                                             (2, "regenerate", "pending", 0)]
    assert count(db, Outbox) == 2


def test_other_users_run_is_not_visible(db):
    """访问别人的 run 和访问不存在的 run 一样，都是“找不到”。"""
    submit(db)
    with pytest.raises(runs.RunNotFound):
        runs.get_run(db, 999, 1)


def test_idempotency_checks_model_and_get_run_orders_calls_counts_takeovers_and_omits_steps(db):
    """M5-3 数据查询与幂等契约：
    1. 同幂等键换模型抛 IdempotencyConflict；
    2. llm_calls 按 (started_at, id) 排序，解决后台理解与主循环落库自增 id 乱序；
    3. takeover_count 统计真实接管次数（后续取消导致 lease_epoch+1 不会虚增接管数）；
    4. include_steps=False 省去 steps 查询返回空列表，保留 created_at 与 llm_calls。"""
    from datetime import UTC, datetime, timedelta

    from margin.llm import LLMCallRecord

    run_id, created = runs.create_run(db, OWNER, "k-m5-3", "甲公司营收？", None, "num", "DeepSeek")
    assert created is True
    assert runs.create_run(db, OWNER, "k-m5-3", "甲公司营收？", None, "num", "DeepSeek") == (
        run_id, False,
    )
    with pytest.raises(runs.IdempotencyConflict):
        runs.create_run(db, OWNER, "k-m5-3", "甲公司营收？", None, "num", "C3")

    first_lease = lease.claim(db, 1, "worker-a")
    assert first_lease is not None and first_lease.epoch == 1
    lease.commit_step(db, first_lease, make_step(0))

    # 先落库的是较晚发起的 understand，后落库的是较早发起的 harness：查询必须按 started_at 排正
    t_early = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
    t_late = t_early + timedelta(milliseconds=120)
    lease.record_llm_call(
        db,
        first_lease,
        LLMCallRecord(
            purpose="understand",
            step_no=None,
            turn_retry=0,
            http_retry=0,
            model="DeepSeek",
            started_at=t_late,
            wait_ms=0,
            first_token_ms=None,
            duration_ms=80,
            prompt_tokens=40,
            completion_tokens=15,
            status="ok",
        ),
    )
    lease.record_llm_call(
        db,
        first_lease,
        LLMCallRecord(
            purpose="harness",
            step_no=0,
            turn_retry=0,
            http_retry=0,
            model="DeepSeek",
            started_at=t_early,
            wait_ms=15,
            first_token_ms=35,
            duration_ms=420,
            prompt_tokens=300,
            completion_tokens=28,
            status="ok",
        ),
    )

    # 过期后被 worker-b 接管 1 次（epoch=2），随后用户取消（epoch 升到 3）：真实接管数仍应为 1
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() - interval '10 seconds' WHERE id = 1")
        )
    second_lease = lease.claim(db, 1, "worker-b")
    assert second_lease is not None and second_lease.epoch == 2
    lease.record_llm_call(db, second_lease, LLMCallRecord(
            purpose="harness",
            step_no=1,
            turn_retry=0,
            http_retry=0,
            model="DeepSeek",
            started_at=t_late + timedelta(seconds=200),
            wait_ms=0,
            first_token_ms=30,
            duration_ms=400,
            prompt_tokens=300,
            completion_tokens=20,
            status="ok",
        ))
    assert runs.cancel_run(db, OWNER, run_id) == ("cancelled", True)

    slim = runs.get_run(db, OWNER, run_id, include_steps=False)["attempts"][0]
    assert slim["steps"] == []
    assert slim["created_at"] is not None
    assert slim["takeover_count"] == 1
    assert [(c["purpose"], c["taken_over"]) for c in slim["llm_calls"]] == [
        ("harness", False), ("understand", False), ("harness", True)]

    full = runs.get_run(db, OWNER, run_id, include_steps=True)["attempts"][0]
    assert len(full["steps"]) == 1
    assert len(full["llm_calls"]) == 3
