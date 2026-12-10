"""租约（lease）+ epoch：决定“现在谁有权执行这个 attempt”，并挡住被取代的旧 worker。

为什么需要：同一个 attempt 可能被投递不止一次（outbox 重复投递、消息重发），
也可能执行它的 worker 卡住、失联。数据库是唯一的裁判：
    领取   一条条件 UPDATE：只有 pending 的 attempt 能被领取，领到的人拿到新的 epoch；
    续租   执行期间每 15 秒把 lease_until 往后推 90 秒；
    提交   每一步写库时检查 epoch 仍是自己的（fencing token），不是就整个事务回滚、停止执行；
    巡检   租约过期（worker 死了或卡住）的 attempt 标成失败并把 epoch 加 1，
           旧 worker 就算之后醒来，写库也会被拒绝。
判断“过期”只是 lease_until < now() 的比较，时间一律用数据库的 now()，不用各台机器自己的钟。

M1 的范围：领取只接受 pending；租约过期直接判失败（用户可点“重新生成”）。
M4 再加“接管”：过期的 attempt 由别的 worker 领取、从断点继续。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .harness import Step
from .models import Attempt, Run
from .models import Step as StepRow
from .runs import add_event, notify_outbox

if TYPE_CHECKING:
    from .understand import Understanding

log = logging.getLogger(__name__)

LEASE = timedelta(seconds=90)  # 租约长度：超过 90 秒没续租就算失联
RENEW_EVERY_SECONDS = 15  # 续租间隔：90 秒内有 6 次机会，偶尔一两次失败不会丢租约


class LeaseLost(Exception):
    """执行权已经不是自己的了（被巡检判定过期）。收到它就停止，不再写任何东西。"""


@dataclass
class Lease:
    """领取成功后拿到的执行权，以及执行需要的题目信息。"""

    attempt_id: int
    run_id: int
    epoch: int
    model: str
    # 交给 Harness 的题目：question / options / answer_format（可能为空）/ require_citation
    task: dict[str, Any]
    needs_understanding: bool = False  # 这道题还没“理解”过（runs.title 为空），见 understand.py
    guessed_format: str | None = None  # 之前理解题目猜的格式（重新生成时用）
    answer_label: str | None = None  # 之前理解题目给的结论说明（重新生成时用，取里面的单位）


def claim(engine: Engine, attempt_id: int, worker: str) -> Lease | None:
    """领取执行权。返回 None 表示不该由我执行（重复投递，或者已经结束）。

    “检查状态”和“改成我的”在同一条 UPDATE 里完成：PG 执行 UPDATE 时会锁住这一行再检查 WHERE，
    两个 worker 同时领取，只有一个能把 pending 改成 running，另一个更新 0 行。
    如果写成“先 SELECT 看看是不是 pending，再 UPDATE”，两个 worker 可能同时看到 pending。
    """
    with Session(engine) as session, session.begin():
        row = session.execute(
            update(Attempt).where(Attempt.id == attempt_id, Attempt.status == "pending")
            .values(status="running", lease_owner=worker, lease_epoch=Attempt.lease_epoch + 1,
                    lease_until=func.now() + LEASE, started_at=func.now())
            .returning(Attempt.run_id, Attempt.lease_epoch, Attempt.model)
        ).one_or_none()
        if row is None:
            return None
        session.execute(update(Run).where(Run.id == row.run_id).values(status="running"))
        # epoch 也告诉前端：实时片段带着 (attempt_id, epoch)，前端只显示和当前执行一致的片段
        add_event(session, row.run_id, "attempt_started",
                  {"attempt_id": attempt_id, "epoch": row.lease_epoch})
        run = session.execute(select(Run).where(Run.id == row.run_id)).scalar_one()
        task = {"question": run.question, "options": run.options,
                "answer_format": run.answer_format, "require_citation": run.require_citation}
        return Lease(attempt_id, row.run_id, row.lease_epoch, row.model, task,
                     needs_understanding=run.title is None, guessed_format=run.guessed_format,
                     answer_label=run.answer_label)


def _fence(session: Session, lease: Lease, **values: Any) -> None:
    """带 epoch 条件更新 attempt；更新到 0 行说明执行权已被取代，抛出 LeaseLost。

    抛出时外层的 session.begin() 会回滚整个事务：同一事务里准备写的步骤、事件全部作废。
    """
    result = session.execute(
        update(Attempt)
        .where(Attempt.id == lease.attempt_id, Attempt.lease_epoch == lease.epoch,
               Attempt.status == "running")
        .values(**values)
    )
    if result.rowcount == 0:
        raise LeaseLost


def commit_step(engine: Engine, lease: Lease, step: Step, citation_no: int | None = None) -> None:
    """把一步写进数据库：校验 epoch + 续租 + 写步骤 + 写事件，在同一个事务里。

    citation_no：这一步是通过校验的引用时的编号（citations.py），随 step 事件下发给前端；
    其他步骤为 None。
    """
    with Session(engine) as session, session.begin():
        _fence(session, lease, last_step=step.turn, lease_until=func.now() + LEASE)
        session.add(StepRow(
            attempt_id=lease.attempt_id, step_no=step.turn, tool_name=step.tool_name,
            arguments=step.arguments, result=step.result, reasoning=step.reasoning,
            llm_ms=round(step.llm_seconds * 1000),
            prompt_tokens=step.usage.get("prompt_tokens", 0),
            completion_tokens=step.usage.get("completion_tokens", 0),
        ))
        add_event(session, lease.run_id, "step", {
            "attempt_id": lease.attempt_id, "step_no": step.turn, "tool_name": step.tool_name,
            "arguments": step.arguments, "result": step.result, "reasoning": step.reasoning,
            "citation_no": citation_no,
        })


def save_understanding(engine: Engine, lease: Lease, understood: Understanding) -> None:
    """写入理解题目的结果（标题、说明、猜的格式），并写 run_understood 事件（刷新页面能恢复标题）。

    和 commit_step 一样先校验 epoch：执行权已被取代的 worker 不能再改这道题。
    猜的格式写进 guessed_format，不碰 answer_format（调用方给定的格式，见迁移 0006）。
    """
    with Session(engine) as session, session.begin():
        _fence(session, lease, lease_until=func.now() + LEASE)
        session.execute(update(Run).where(Run.id == lease.run_id).values(
            title=understood.title, answer_label=understood.label,
            guessed_format=understood.answer_format))
        add_event(session, lease.run_id, "run_understood", {
            "title": understood.title, "label": understood.label,
            "answer_format": understood.answer_format})


def finish(engine: Engine, lease: Lease, final: dict[str, Any] | None,
           violation: str | None, written: dict[str, Any] | None = None) -> None:
    """Harness 正常结束（提交了答案，或触发了停止条件）。

    written：撰写的回答（compose.py），存进 final.written，并写 answer_written 事件：
    前端用它替换逐字显示的片段（片段里可能有被校验删掉的 [n]）。
    """
    if written is not None:
        final = {**final, "written": written}
    with Session(engine) as session, session.begin():
        _fence(session, lease, status="completed", final=final, violation=violation,
               finished_at=func.now())
        session.execute(update(Run).where(Run.id == lease.run_id).values(status="completed"))
        if written is not None:
            add_event(session, lease.run_id, "answer_written",
                      {"attempt_id": lease.attempt_id, **written})
        add_event(session, lease.run_id, "attempt_finished",
                  {"attempt_id": lease.attempt_id, "final": final, "violation": violation})
        # 空出一个位子：叫醒 dispatcher 去发排队的下一道（M1.6，有空位才发）。
        # 不叫的话，积压的题要等 dispatcher 最多 10 秒一次的兜底扫描
        notify_outbox(session)


def fail(engine: Engine, lease: Lease, error: str) -> None:
    """执行出错（网关报错、超时……）。"""
    with Session(engine) as session, session.begin():
        _fence(session, lease, status="failed", error=error, finished_at=func.now())
        session.execute(update(Run).where(Run.id == lease.run_id).values(status="failed"))
        add_event(session, lease.run_id, "attempt_failed",
                  {"attempt_id": lease.attempt_id, "error": error})
        notify_outbox(session)  # 同 finish：空出位子


def renew(engine: Engine, lease: Lease) -> bool:
    """续租。返回 False 表示执行权已经不是自己的了。"""
    with Session(engine) as session, session.begin():
        result = session.execute(
            update(Attempt)
            .where(Attempt.id == lease.attempt_id, Attempt.lease_epoch == lease.epoch,
                   Attempt.status == "running")
            .values(lease_until=func.now() + LEASE)
        )
        return result.rowcount == 1


def expire_leases(engine: Engine) -> list[int]:
    """巡检：把租约已过期的 running attempt 判为失败，返回这些 attempt 的 id。

    epoch 同时加 1：原来的 worker 如果只是卡住、之后又醒来，它手里的 epoch 已经过时，
    提交步骤、续租、写结果都会被拒绝。
    """
    with Session(engine) as session, session.begin():
        rows = session.execute(
            update(Attempt).where(Attempt.status == "running", Attempt.lease_until < func.now())
            .values(status="failed", error="lease_expired", lease_epoch=Attempt.lease_epoch + 1,
                    finished_at=func.now())
            .returning(Attempt.id, Attempt.run_id)
        ).all()
        for attempt_id, run_id in rows:
            session.execute(update(Run).where(Run.id == run_id).values(status="failed"))
            add_event(session, run_id, "attempt_failed",
                      {"attempt_id": attempt_id, "error": "lease_expired"})
        if rows:
            # 空出了位子。现在只有 dispatcher 的巡检调用这里，判完同一轮接着就投递
            # （dispatcher.main），用不着这次通知，只是让 dispatcher 多醒一次、发现没东西可发；
            # 留着是让“空出位子就通知”不依赖调用方的顺序（和 finish、fail 一致，PLAN §5.9）
            notify_outbox(session)
        return [attempt_id for attempt_id, _ in rows]


class LeaseKeeper:
    """续租线程：执行期间每 15 秒续一次租。用法：with LeaseKeeper(engine, lease): 执行……

    为什么要单独的线程：主线程一次模型调用可能要两三分钟（实测单轮最长 120 秒），
    只靠“每提交一步顺带续租”，慢的那一轮里 90 秒的租约就过期了。
    M4 在这里加上超时检查和卡死判定（监督者）。
    """

    def __init__(
        self,
        engine: Engine,
        lease: Lease,
        *,
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self.lease = lease
        self.lost = threading.Event()  # 一旦发现租约已被取代就置位，排队抢模型名额的线程可立即撤退
        self._on_lost = on_lost
        self._stop = threading.Event()
        # daemon：主线程退出时不用等它
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        # Event.wait(15) 等价于“睡 15 秒”，但 stop 被设置时会立刻醒来
        while not self._stop.wait(RENEW_EVERY_SECONDS):
            try:
                if not renew(self.engine, self.lease):
                    self.lost.set()
                    if self._on_lost is not None:
                        self._on_lost()
                    log.warning("attempt %s 的租约已失效，停止续租", self.lease.attempt_id)
                    return
            except OperationalError:
                # 数据库暂时连不上（例如重启）：下一轮再试，90 秒的租约够等几次
                log.exception("attempt %s 续租失败，稍后重试", self.lease.attempt_id)

    def __enter__(self) -> LeaseKeeper:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join()
