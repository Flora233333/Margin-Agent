"""任务的创建与查询（API 这一侧的数据库操作）。

每个函数是一个完整的事务：`with Session(engine) as session, session.begin():`
块正常结束就 COMMIT，中途抛异常就 ROLLBACK，不会留下“写了一半”的数据。
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import redis
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session, defer

from . import live
from .models import Attempt, Event, LLMCall, Outbox, Run, Step

OUTBOX_CHANNEL = "outbox"  # LISTEN / NOTIFY 的频道名：有新的 outbox 待投递
RUN_EVENTS_CHANNEL = "run_events"  # 频道名：某个 run 有新事件（附带 run_id），见 event_hub.py
QUOTA_WINDOW = timedelta(hours=1)
DEFAULT_HOURLY_LIMIT = 20


class RunNotFound(Exception):
    """run 不存在，或者不属于这个用户（两种情况对外一样处理，不暴露别人的 run 是否存在）。"""


class IdempotencyConflict(Exception):
    """同一个幂等键，这次提交的内容和第一次不同。"""


class RunBusy(Exception):
    """这道题还有执行没结束，不能重新生成。"""


class QuotaExceeded(Exception):
    """这个用户最近 1 小时的新建执行次数已达上限；retry_after 是腾出 1 个名额还要等几秒。"""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"quota exceeded, retry after {retry_after}s")
        self.retry_after = retry_after


def add_event(session: Session, run_id: int, type_: str, payload: dict[str, Any]) -> int:
    """给 run 追加一个事件，返回它的序号 seq。

    序号 = runs.last_seq 加 1。UPDATE 会给这一行 run 加锁直到事务提交，所以同一个 run 的两个事务
    不可能拿到同一个序号，而且后拿序号的一定后提交。SSE 按“seq 大于上次收到的”去取，就不会漏掉事件。
    （如果直接用全表自增 id 当序号：事务 A 拿到 10、B 拿到 11，B 先提交，读者先看到 11，
    之后 A 提交的 10 就被跳过了。）
    """
    seq = session.execute(
        update(Run).where(Run.id == run_id).values(last_seq=Run.last_seq + 1)
        .returning(Run.last_seq)
    ).scalar_one()
    session.add(Event(run_id=run_id, seq=seq, type=type_, payload=payload))
    # 通知 API 进程“这个 run 有新事件了”（D20）。和 outbox 的通知一样跟着事务走：提交后才发出，
    # 所以 SSE 被叫醒去查库时一定查得到这条事件。payload 只带 run_id，事件内容仍然从库里按 seq 读。
    # 同一事务里同一个 run 的多次通知会被 PG 合并成一条
    session.execute(text("SELECT pg_notify(:channel, :run_id)"),
                    {"channel": RUN_EVENTS_CHANNEL, "run_id": str(run_id)})
    return seq


def notify_outbox(session: Session) -> None:
    """通知 dispatcher：“outbox 里有新的待投递记录了”（PG 的 LISTEN / NOTIFY）。

    NOTIFY 跟着事务走：事务提交后才真正发出，回滚则取消。所以 dispatcher 被叫醒时，
    这一行 outbox 一定已经能查到。同一事务里发多次相同的通知，PG 只会送出一条。
    dispatcher 那边一条专用连接执行了 LISTEN outbox，见 dispatcher.listen。
    """
    session.execute(text(f"NOTIFY {OUTBOX_CHANNEL}"))


def _enqueue_attempt(
    session: Session,
    run_id: int,
    attempt_no: int,
    trigger: str,
    model: str,
    *,
    created_at: datetime | None = None,
) -> None:
    """新建一次执行，并在同一个事务里写一条 outbox 记录（“要把它投递给 worker”）。

    这就是 Outbox 模式：不在这里直接发 Celery 消息。如果“写库”和“发消息”分两步，
    中间进程崩溃就会出现“任务记下了却永远没人执行”；写进同一个事务，要么都有，要么都没有。
    真正的投递由 dispatcher 读 outbox 表完成。
    """
    values: dict[str, Any] = {
        "run_id": run_id, "attempt_no": attempt_no, "trigger": trigger, "model": model,
    }
    if created_at is not None:
        values["created_at"] = created_at
    attempt = Attempt(**values)
    session.add(attempt)
    session.flush()  # 先把 INSERT 发给数据库，拿到自增的 attempt.id（事务还没提交）
    session.add(Outbox(attempt_id=attempt.id))
    notify_outbox(session)
    session.execute(update(Run).where(Run.id == run_id).values(status="queued"))
    add_event(
        session,
        run_id,
        "attempt_queued",
        {"attempt_id": attempt.id, "attempt_no": attempt_no, "trigger": trigger, "model": model},
    )


def _lock_user(session: Session, owner_id: int) -> None:
    """锁住当前用户在 users 表的那一行，串行化同一个用户的并发提交。

    为什么要加这把锁：PG 默认的 READ COMMITTED 下，用户在 19/20 时手快同时双击发出两条请求，
    不加锁的话两条事务会同时数到 19、同时插入，冲破上限变成 21。
    用 FOR NO KEY UPDATE 而不是 FOR UPDATE：两个提交请求之间仍然互斥排队（防穿限效果完全一样），
    但它不挡外键检查拿的 FOR KEY SHARE 共享锁——这样后台 dispatcher 首次往 user_dispatch 表
    插入该用户的游标（外键指向 users.id）并等 RabbitMQ 确认期间，用户提交新题不会被外键锁卡住。
    """
    session.execute(
        text("SELECT id FROM users WHERE id = :uid FOR NO KEY UPDATE"),
        {"uid": owner_id},
    ).scalar_one()


def _check_quota(session: Session, owner_id: int, hourly_limit: int) -> datetime:
    """检查该用户近 1 小时主动提交/重生成的 attempt 数是否已满，未满返回数据库当前墙钟时刻。

    系统因上游网关临时故障自动发起的第 2 层重试（trigger='retry'）免扣用户配额（取舍 57）；
    用户首次提交（submit）和手动重新生成（regenerate）无论后续成败或取消均计入 1 次配额。
    时间取 clock_timestamp() 而不是 now()：PG 的 now() 返回的是“事务刚开始那一刻”的固定时间；
    如果刚才在 _lock_user 等了一会儿锁，now() 就偏早了。先单独取出常量再传进 WHERE，
    PG 才能走 ix_attempts_created_at 的 B+ 树范围索引（直接在 WHERE 里写 clock_timestamp()
    属于 VOLATILE 表达式，优化器不能拿它做索引区间条件）。统一转 UTC 再加减，不受会话时区影响。
    """
    raw_now = session.scalar(select(func.clock_timestamp()))
    assert raw_now is not None
    now = raw_now.astimezone(UTC)
    recent = session.scalars(
        select(Attempt.created_at)
        .join(Run, Run.id == Attempt.run_id)
        .where(
            Run.owner_id == owner_id,
            Attempt.trigger != "retry",
            Attempt.created_at > now - QUOTA_WINDOW,
        )
        .order_by(Attempt.created_at.asc())
    ).all()
    if len(recent) >= hourly_limit:
        # 要等第 (已用 - 上限) 条滑出 1 小时窗口，窗口内才会少于 hourly_limit 条。
        # 正常满额时 len(recent) == hourly_limit，取的就是最早那条 recent[0]；
        # 若运行中临时把配置上限调低导致已用 > 上限，这个下标也能算出真正恢复可交的时刻。
        unlock_at = recent[len(recent) - hourly_limit].astimezone(UTC) + QUOTA_WINDOW
        wait = max(1, math.ceil((unlock_at - now).total_seconds()))
        raise QuotaExceeded(wait)
    return now


def count_recent_attempts(engine: Engine, owner_id: int) -> int:
    """统计这个用户最近 1 小时已用的主动提交次数（排除系统自动重试，给 /auth/me 和侧栏配额条用）。

    这里是独立只读会话、前面没有等锁，now() 就是当前时刻，且在 PG 中是 STABLE，可直接走时间索引。
    """
    with Session(engine) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(Attempt)
                .join(Run, Run.id == Attempt.run_id)
                .where(
                    Run.owner_id == owner_id,
                    Attempt.trigger != "retry",
                    Attempt.created_at > func.now() - QUOTA_WINDOW,
                )
            )
            or 0
        )


def create_run(
    engine: Engine,
    owner_id: int,
    idempotency_key: str,
    question: str,
    options: dict[str, str] | None,
    answer_format: str | None,
    model: str,
    *,
    require_citation: bool = True,
    hourly_limit: int = DEFAULT_HOURLY_LIMIT,
) -> tuple[int, bool]:
    """提交一道题，返回 (run_id, 是否新建)。answer_format 为 None 时由 worker 理解题目后判断。

    顺序：先锁用户行 -> 先看是不是同一个幂等键的重试回放（回放不扣配额，满额也照常回原 run_id）
    -> 确认为新题后再查 1 小时配额 -> 写入 Run、Attempt 和 Outbox。
    """
    with Session(engine) as session, session.begin():
        _lock_user(session, owner_id)
        existing = session.execute(
            select(Run).where(Run.owner_id == owner_id, Run.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            if (
                existing.question,
                existing.options,
                existing.answer_format,
                existing.require_citation,
                existing.model,
            ) != (question, options, answer_format, require_citation, model):
                raise IdempotencyConflict
            return existing.id, False

        now = _check_quota(session, owner_id, hourly_limit)
        run = Run(
            owner_id=owner_id,
            idempotency_key=idempotency_key,
            question=question,
            options=options,
            answer_format=answer_format,
            model=model,
            require_citation=require_citation,
            created_at=now,
        )
        session.add(run)
        session.flush()
        _enqueue_attempt(
            session, run.id, attempt_no=1, trigger="submit", model=model, created_at=now
        )
        return run.id, True


def regenerate(
    engine: Engine,
    owner_id: int,
    run_id: int,
    *,
    hourly_limit: int = DEFAULT_HOURLY_LIMIT,
) -> int:
    """用户点“重新生成”：新建一次执行，从头再跑（同样计入每小时配额）。返回新的 attempt_no。

    顺序：先锁用户行和 run 行 -> 先判题是否存在（404）及是否在执行中（409）-> 最后查配额（429），
    这样执行中误点重新生成仍优先提示“这道题还在执行中”，不存在的题也不会泄露配额状态。
    """
    with Session(engine) as session, session.begin():
        _lock_user(session, owner_id)
        run = session.execute(
            select(Run).where(Run.id == run_id, Run.owner_id == owner_id).with_for_update()
        ).scalar_one_or_none()
        if run is None:
            raise RunNotFound
        active = session.scalar(
            select(func.count()).select_from(Attempt)
            .where(Attempt.run_id == run_id, Attempt.status.in_(["pending", "running"]))
        )
        if active:
            raise RunBusy
        now = _check_quota(session, owner_id, hourly_limit)
        attempt_no = session.scalar(
            select(func.max(Attempt.attempt_no)).where(Attempt.run_id == run_id)) + 1
        _enqueue_attempt(
            session, run_id, attempt_no, trigger="regenerate", model=run.model, created_at=now
        )
        return attempt_no


def cancel_run(
    engine: Engine,
    owner_id: int,
    run_id: int,
    *,
    attempt_no: int | None = None,
    live_redis: redis.Redis | None = None,
) -> tuple[str, bool]:
    """用户点击“停止”取消当前题目（M4-5）。返回 (当前 run 状态, 本次是否实际取消了活动执行)。

    关键约定：
        1. 加锁顺序严守 Attempt -> Run -> Outbox（先无锁验 404，再锁最新 Attempt），
           与 worker 的 commit_step / finish / fail 全局同序，绝不互锁死锁；
        2. 可选传入前端看到的 attempt_no：若恰与最新执行一致，或是同次提交刚派生的自动重试
           （attempt_no + 1 且 trigger='retry'），一并取消；若另一标签页已点手动 regenerate，
           则幂等返回当前状态，绝不误杀新执行；
        3. 已处于终态（completed / failed / cancelled）重复点取消幂等返回当前状态；已扣配额不退还。
    """
    cancelled_attempt_id: int | None = None
    with Session(engine) as session, session.begin():
        current_status = session.scalar(
            select(Run.status).where(Run.id == run_id, Run.owner_id == owner_id)
        )
        if current_status is None:
            raise RunNotFound

        # 若等行锁期间恰好赶上 lease.fail 同事务插入了自动重试的新 Attempt，循环重锁最新一条
        while True:
            latest = session.execute(
                select(Attempt)
                .where(Attempt.run_id == run_id)
                .order_by(Attempt.attempt_no.desc())
                .limit(1)
                .with_for_update()
            ).scalar_one_or_none()
            if latest is None:
                return current_status, False
            newer_id = session.scalar(
                select(Attempt.id)
                .where(Attempt.run_id == run_id, Attempt.attempt_no > latest.attempt_no)
                .limit(1)
            )
            if newer_id is None:
                break

        matches_target = (
            attempt_no is None
            or latest.attempt_no == attempt_no
            or (latest.attempt_no == attempt_no + 1 and latest.trigger == "retry")
        )
        if not matches_target or latest.status not in ("pending", "running"):
            settled = "queued" if latest.status == "pending" else latest.status
            return settled, False

        now = session.scalar(select(func.clock_timestamp()))
        assert now is not None
        latest.status = "cancelled"
        latest.lease_epoch = latest.lease_epoch + 1
        latest.checkpoint = None
        latest.finished_at = now

        session.execute(update(Run).where(Run.id == run_id).values(status="cancelled"))
        add_event(session, run_id, "attempt_cancelled", {"attempt_id": latest.id})
        session.execute(
            update(Outbox)
            .where(Outbox.attempt_id == latest.id, Outbox.status != "cancelled")
            .values(status="cancelled")
        )
        notify_outbox(session)
        cancelled_attempt_id = latest.id

    live.publish_stop(live_redis, run_id, cancelled_attempt_id)
    return "cancelled", True


def list_runs(engine: Engine, owner_id: int, limit: int) -> list[dict[str, Any]]:
    """这个用户最近提交的题目（新的在前），给前端左侧的历史列表用。"""
    with Session(engine) as session:
        rows = session.execute(
            select(Run.id, Run.question, Run.title, Run.status, Run.created_at)
            .where(Run.owner_id == owner_id).order_by(Run.id.desc()).limit(limit)
        ).all()
        return [row._asdict() for row in rows]


def get_run(
    engine: Engine, owner_id: int, run_id: int, *, include_steps: bool = True
) -> dict[str, Any]:
    """一道题的完整记录：题目、状态、每次执行及其调用账本（可选省去大体积的 steps）。

    三个查询细节（M5-3）：
        1. 用 REPEATABLE READ 只读快照让 Run、Attempt、Step、LLMCall 与事件计数看到同一时刻状态；
        2. defer(Attempt.checkpoint) 不把可能几十 KB 的断点 JSONB 从 PG 读进 API 内存；
        3. include_steps=False 时跳过 steps 表查询，steps 返回空列表（保持响应结构统一）。
    """
    with Session(engine) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        run = session.execute(
            select(Run).where(Run.id == run_id, Run.owner_id == owner_id)
        ).scalar_one_or_none()
        if run is None:
            raise RunNotFound
        attempts = session.execute(
            select(Attempt)
            .options(defer(Attempt.checkpoint))
            .where(Attempt.run_id == run_id)
            .order_by(Attempt.attempt_no)
        ).scalars().all()
        attempt_ids = [a.id for a in attempts]

        steps_by_attempt: dict[int, list[dict[str, Any]]] = defaultdict(list)
        if include_steps and attempt_ids:
            steps = session.execute(
                select(Step)
                .where(Step.attempt_id.in_(attempt_ids))
                .order_by(Step.attempt_id, Step.step_no)
            ).scalars().all()
            for s in steps:
                steps_by_attempt[s.attempt_id].append(
                    {
                        "step_no": s.step_no,
                        "tool_name": s.tool_name,
                        "arguments": s.arguments,
                        "result": s.result,
                        "reasoning": s.reasoning,
                        "llm_ms": s.llm_ms,
                    }
                )

        calls_by_attempt: dict[int, list[dict[str, Any]]] = defaultdict(list)
        if attempt_ids:
            calls = session.execute(
                select(LLMCall)
                .where(LLMCall.attempt_id.in_(attempt_ids))
                .order_by(LLMCall.attempt_id.asc(), LLMCall.started_at.asc(), LLMCall.id.asc())
            ).scalars().all()
            for c in calls:
                calls_by_attempt[c.attempt_id].append(
                    {
                        "id": c.id,
                        "lease_epoch": c.lease_epoch,
                        "purpose": c.purpose,
                        "step_no": c.step_no,
                        "turn_retry": c.turn_retry,
                        "http_retry": c.http_retry,
                        "model": c.model,
                        "started_at": c.started_at,
                        "wait_ms": c.wait_ms,
                        "first_token_ms": c.first_token_ms,
                        "duration_ms": c.duration_ms,
                        "prompt_tokens": c.prompt_tokens,
                        "completion_tokens": c.completion_tokens,
                        "status": c.status,
                    }
                )

        # 精确接管次数：每次真实认领都会写 attempt_started 事件（取消/巡检判死也会使 lease_epoch+1，
        # 所以不能简单用 lease_epoch - 1 充当接管次数）
        started_payloads = session.scalars(
            select(Event.payload).where(Event.run_id == run_id, Event.type == "attempt_started")
        ).all()
        started_counts: Counter[int] = Counter(p["attempt_id"] for p in started_payloads)

        return {
            "id": run.id,
            "question": run.question,
            "title": run.title,
            "answer_label": run.answer_label,
            "options": run.options,
            "answer_format": run.answer_format,
            "guessed_format": run.guessed_format,
            "model": run.model,
            "status": run.status,
            "created_at": run.created_at,
            "attempts": [
                {
                    "attempt_no": a.attempt_no,
                    "trigger": a.trigger,
                    "model": a.model,
                    "status": a.status,
                    "final": a.final,
                    "violation": a.violation,
                    "error": a.error,
                    "created_at": a.created_at,
                    "started_at": a.started_at,
                    "finished_at": a.finished_at,
                    "takeover_count": max(0, started_counts[a.id] - 1),
                    "steps": steps_by_attempt[a.id],
                    "llm_calls": calls_by_attempt[a.id],
                }
                for a in attempts
            ],
        }


def events_after(engine: Engine, owner_id: int, run_id: int,
                 after_seq: int) -> tuple[list[Event], str]:
    """取 seq 大于 after_seq 的事件（按 seq 排序），以及 run 当前的状态。

    使用 REPEATABLE READ 事务快照：让读取 Run.status 与读取 Event 列表看到严格同一时刻的已提交快照，
    彻底避免第 2 层自动重试（同事务写 attempt_failed + attempt_queued、状态回 queued）或紧随其后的
    终态提交在两条 SELECT 之间穿插导致“状态已结束却漏发事件”或“状态回排队却提前关流”。
    """
    with Session(engine) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        status = session.scalar(
            select(Run.status).where(Run.id == run_id, Run.owner_id == owner_id))
        if status is None:
            raise RunNotFound
        events = session.execute(
            select(Event).where(Event.run_id == run_id, Event.seq > after_seq)
            .order_by(Event.seq)
        ).scalars().all()
        return list(events), status
