"""租约（lease）+ epoch：决定“现在谁有权执行这个 attempt”，支持断点接管，并挡住被取代的旧 worker。

为什么需要：同一个 attempt 可能被投递不止一次（outbox 重复投递、消息重发），
也可能执行它的 worker 崩溃、卡住失联。数据库是唯一的裁判（PLAN §5.2，review/03）：
    领取   一条条件 UPDATE：pending 或“running 但租约已过期（且接管未满 3 次、还没到截止时间）”
           的 attempt 才能领取，领到的人拿到新 epoch（每次领取加 1），并读出已有步骤；
    续租   执行期间每 15 秒把 lease_until 往后推 90 秒；
    提交   每一步写库时检查 epoch 仍是自己的（fencing token），同事务写入步骤和事件；
           若更新到 0 行说明执行权已被取代，整个事务回滚并停止执行；
           断点由 LangGraph 另外存，同样先检查 epoch（graph/saver.py）；
    巡检   租约过期的 running attempt：未超限时保持 running 和原 epoch 不变（若原 worker 短暂卡顿、
           在新 worker 领取前恢复，仍可按规则 3a 继续），只把 outbox 重置回 pending 唤醒新 worker；
           若接管已满 3 次再过期则判 worker_lost，过了截止时间则判 deadline_exceeded；
    等待   深度调研列好清单后要等用户确认：交回执行权，状态改成 waiting，不占 Worker。
           用户确认后改回 pending 重新领取，这不算接管；24 小时没确认就取消。
判断“过期”一律用 PostgreSQL 自己的时钟，不用各台机器本地时钟。

全局写库加锁顺序约定：凡涉及多张表的写事务统一按 Attempt -> Run -> Outbox 顺序加锁，消除行锁死锁。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import redis
from sqlalchemy import Engine, any_, func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from . import live
from .harness import Step
from .llm import LLMCallRecord
from .models import Attempt, Document, Event, LLMCall, Outbox, Run
from .models import Step as StepRow
from .runs import (
    _enqueue_attempt,
    add_event,
    notify_outbox,
)

if TYPE_CHECKING:
    from .understand import Understanding

log = logging.getLogger(__name__)

LEASE = timedelta(seconds=90)  # 租约长度：超过 90 秒没续租就算失联，允许别的 worker 接管
SUPERVISOR_EVERY_SECONDS = 5.0  # 监督者每 5 秒醒一次，检查阶段超时与整次执行的截止时间
RENEW_EVERY_SECONDS = 15.0  # 续租间隔：90 秒内有 6 次机会，偶尔一两次抖动不会丢租约
STUCK_GRACE_SECONDS = 60.0  # 举起停止标志后主线程若卡在同一阶段满 60 秒未退出，直接终结子进程

# 主线程各阶段操作预算（监督者硬兜底线；排队等 Redis 并发名额不计入单次 LLM 阶段预算）：
LOAD_BUDGET_SECONDS = 300.0  # 加载语料与检索索引（冷启动重建 BM25 约 100 秒）
SEARCH_BUDGET_SECONDS = 35.0  # 检索工具（在 DenseSearcher 30 秒软超时之上兜住彻底挂死的调用）
TOOL_BUDGET_SECONDS = 60.0  # 其余单个工具调用硬上限
LLM_BUDGET_SECONDS = 195.0  # 拿到并发名额后的单次 HTTP 调用硬兜底（客户端 180 秒之上留 15 秒余量）
FINISH_BUDGET_SECONDS = 30.0  # 收尾等待理解线程 / 写完成结果

MAX_TAKEOVERS = 3  # 同一 attempt 最多允许被接管 3 次
ATTEMPT_DEADLINE = timedelta(minutes=20)  # 普通问答一次最多执行多久（从领取算起，接管不重新算）
RESEARCH_DEADLINE = timedelta(minutes=40)  # 深度调研：列清单、确认后各算各的
CONFIRM_DEADLINE = timedelta(hours=24)  # 清单最多等用户确认多久


class LeaseLost(Exception):
    """执行权已不是自己的了（被接管、阶段卡死停租或取消）。收到它就停止，不再写任何东西。"""


class AttemptDeadlineExceeded(Exception):
    """超过了这次执行的截止时间：持租 worker 主动收口为 failed(deadline_exceeded)。"""

    error_code = "deadline_exceeded"


@dataclass
class Lease:
    """领取成功后拿到的执行权，以及执行（或从断点接管续跑）需要的上下文。"""

    attempt_id: int
    run_id: int
    epoch: int
    model: str
    # 交给 Harness 的题目：question / options / answer_format（可能为空）/ require_citation
    task: dict[str, Any]
    owner_id: int = 1
    trigger: str = "submit"
    remaining_seconds: float = ATTEMPT_DEADLINE.total_seconds()
    prior_steps: list[Step] = field(default_factory=list)  # 接管时：前面的 Worker 已经写进库的步骤
    needs_understanding: bool = False  # 这道题还没“理解”过（runs.title 为空），见 understand.py
    guessed_format: str | None = None  # 之前理解题目猜的格式（重新生成或接管时复用）
    answer_label: str | None = None  # 之前理解题目给的结论说明（取里面的单位）
    document_ids: list[int] | None = None  # 只查这些文档；空 = 全部公共文档
    kind: str = "qa"  # qa 普通问答，research 深度调研


def claim(engine: Engine, attempt_id: int, worker: str) -> Lease | None:
    """领取（或接管）执行权。返回 None 表示不该由我执行（已被领走、已达接管/时长上限或已结束）。

    先用 FOR UPDATE 锁住这一行 attempt，拿到行锁后再读数据库当前时刻 clock_timestamp() 核对条件：
        1. 两个 worker 同时收到唤醒消息时排队进锁，只有第一个能领走；
        2. 若等行锁期间恰好跨过截止时间，拿到锁后读到的新时刻会准确拦下，不会超时误接管；
        3. 接管上限与截止时间在领取端同步把关，防巡检前迟到消息越限抢领。
    """
    with Session(engine) as session, session.begin():
        attempt = session.execute(
            select(Attempt).where(Attempt.id == attempt_id).with_for_update()
        ).scalar_one_or_none()
        if attempt is None:
            return None
        now = session.scalar(select(func.clock_timestamp()))
        assert now is not None

        run = session.execute(select(Run).where(Run.id == attempt.run_id)).scalar_one()
        is_takeover = (
            attempt.status == "running"
            and attempt.lease_until < now
            and attempt.takeovers < MAX_TAKEOVERS
            and now < attempt.deadline_at
        )
        if attempt.status == "pending":
            # 第一次领取，或者用户确认清单之后重新领取：从现在起算。等用户确认的时间不算进耗时
            attempt.started_at = now
            attempt.deadline_at = now + (
                RESEARCH_DEADLINE if run.kind == "research" else ATTEMPT_DEADLINE)
        elif is_takeover:
            attempt.takeovers += 1
        else:
            return None

        attempt.status = "running"
        attempt.lease_owner = worker
        attempt.lease_epoch = attempt.lease_epoch + 1
        attempt.lease_until = now + LEASE
        session.flush()

        session.execute(update(Run).where(Run.id == attempt.run_id).values(status="running"))
        # epoch 同步推给前端：实时片段带着 (attempt_id, epoch)，旧 worker 残余片段会被自动丢弃
        add_event(
            session,
            attempt.run_id,
            "attempt_started",
            {"attempt_id": attempt_id, "epoch": attempt.lease_epoch, "is_takeover": is_takeover},
        )
        # 锁序 Attempt -> Run -> Outbox：标记这轮消息已认领，之后若再过期巡检才会重新置回 pending
        session.execute(
            update(Outbox).where(Outbox.attempt_id == attempt_id).values(status="claimed")
        )

        step_rows = session.scalars(
            select(StepRow)
            .where(StepRow.attempt_id == attempt_id)
            .order_by(StepRow.item_no, StepRow.step_no)
        ).all()
        prior_steps = [
            Step(
                step_no=s.step_no,
                turn=s.turn,
                reasoning=s.reasoning,
                tool_name=s.tool_name,
                arguments=s.arguments,
                result=s.result,
                llm_seconds=s.llm_ms / 1000.0,
                usage={
                    "prompt_tokens": s.prompt_tokens,
                    "completion_tokens": s.completion_tokens,
                },
                item_no=s.item_no,
            )
            for s in step_rows
        ]
        remaining = (attempt.deadline_at - now).total_seconds()
        task = {
            "question": run.question,
            "options": run.options,
            "answer_format": run.answer_format,
            "require_citation": run.require_citation,
        }
        return Lease(
            attempt_id=attempt_id,
            run_id=attempt.run_id,
            epoch=attempt.lease_epoch,
            model=attempt.model,
            task=task,
            owner_id=run.owner_id,
            trigger=attempt.trigger,
            remaining_seconds=remaining,
            prior_steps=prior_steps,
            needs_understanding=run.title is None,
            guessed_format=run.guessed_format,
            answer_label=run.answer_label,
            document_ids=run.document_ids,
            kind=run.kind,
        )


def _fence(session: Session, lease: Lease, **values: Any) -> None:
    """带 epoch 条件更新 attempt；更新到 0 行说明执行权已被取代，抛出 LeaseLost。

    抛出时外层的 session.begin() 会回滚整个事务：同一事务里准备写的步骤、事件全部作废。
    """
    result = session.execute(
        update(Attempt)
        .where(
            Attempt.id == lease.attempt_id,
            Attempt.lease_epoch == lease.epoch,
            Attempt.status == "running",
        )
        .values(**values)
    )
    if result.rowcount == 0:
        raise LeaseLost


def _absorb_requeued_outbox(session: Session, attempt_id: int, target_status: str) -> None:
    """原 worker 按规则 3a 恢复续租（置 claimed）或进终态（置 cancelled）时，收口未认领的补投。"""
    session.execute(
        update(Outbox)
        .where(Outbox.attempt_id == attempt_id, Outbox.status.in_(["pending", "sent"]))
        .values(status=target_status)
    )


def commit_step(
    engine: Engine, lease: Lease, step: Step, citation_no: int | None = None
) -> None:
    """把一步写进数据库：校验 epoch + 续租 + 写步骤 + 写事件，在同一个事务里。

    citation_no：这一步是通过校验的引用时的编号（citations.py），随 step 事件下发给前端；
    其他步骤为 None。

    同一步可能写两次：步骤写进库以后、断点存好之前进程死了，接管的 Worker 会重做这一步。
    结果和上次一样就不再发事件；不一样（例如上次搜索超时、这次成功）就覆盖，并发一条新事件，
    页面按步骤号替换。
    """
    result = json.loads(json.dumps(step.result))  # 变成从 JSONB 读回来的样子（元组变列表）再比较
    with Session(engine) as session, session.begin():
        _fence(session, lease, lease_until=func.now() + LEASE)
        row = session.execute(
            select(StepRow).where(StepRow.attempt_id == lease.attempt_id,
                                  StepRow.item_no == step.item_no,
                                  StepRow.step_no == step.step_no)
        ).scalar_one_or_none()
        if row is None:
            row = StepRow(attempt_id=lease.attempt_id, item_no=step.item_no,
                          step_no=step.step_no)
            session.add(row)
        elif (row.tool_name, row.arguments, row.result) == (
            step.tool_name, step.arguments, result
        ):
            _absorb_requeued_outbox(session, lease.attempt_id, "claimed")
            return
        row.turn = step.turn
        row.tool_name = step.tool_name
        row.arguments = step.arguments
        row.result = result
        row.reasoning = step.reasoning
        row.llm_ms = round(step.llm_seconds * 1000)
        row.prompt_tokens = step.usage.get("prompt_tokens", 0)
        row.completion_tokens = step.usage.get("completion_tokens", 0)
        add_event(
            session,
            lease.run_id,
            "step",
            {
                "attempt_id": lease.attempt_id,
                "item_no": step.item_no,
                "step_no": step.step_no,
                "turn": step.turn,
                "tool_name": step.tool_name,
                "arguments": step.arguments,
                "result": step.result,
                "reasoning": step.reasoning,
                "citation_no": citation_no,
            },
        )
        _absorb_requeued_outbox(session, lease.attempt_id, "claimed")


def save_progress(
    engine: Engine, lease: Lease, type_: str, payload: dict[str, Any]
) -> None:
    """深度调研的一条进度事件（开始查第几项、查完第几项）。

    接管后重做同一个节点会再发一次：内容完全相同的不重复写。
    """
    payload = {"attempt_id": lease.attempt_id, **payload}
    with Session(engine) as session, session.begin():
        _fence(session, lease, lease_until=func.now() + LEASE)
        sent = session.scalar(select(Event.seq).where(
            Event.run_id == lease.run_id, Event.type == type_, Event.payload == payload).limit(1))
        if sent is None:
            add_event(session, lease.run_id, type_, payload)


def propose_checklist(engine: Engine, lease: Lease, checklist: dict[str, Any]) -> None:
    """存下列好的清单，页面收到事件后显示确认框。"""
    with Session(engine) as session, session.begin():
        _fence(session, lease, lease_until=func.now() + LEASE)
        run = session.execute(
            select(Run).where(Run.id == lease.run_id).with_for_update()).scalar_one()
        if run.checklist == checklist:
            return  # 接管后重做这一步，上次已经存好、通知过了
        run.checklist = checklist
        run.title = checklist["title"]
        add_event(session, lease.run_id, "checklist_proposed",
                  {"attempt_id": lease.attempt_id, "checklist": checklist})


def read_checklist(engine: Engine, lease: Lease) -> dict[str, Any] | None:
    with Session(engine) as session:
        return session.get_one(Run, lease.run_id).checklist


def record_llm_call(engine: Engine, lease: Lease, call: LLMCallRecord) -> None:
    """追加写入一条已真实发生的模型 HTTP 调用账本记录（M5-2）。

    为什么这里不走 _fence 校验当前租约：
        steps / final 改的是业务执行结果，失权的旧 worker 绝不能再碰；
        而 llm_calls 只是只追加的观测账本，记录“刚才某代 worker 确实发出过一次外部模型请求”。
        例如用户点“停止”时 API 先把数据库的 lease_epoch 加 1，半秒后 worker 才断流退牌记账；
        或者旧 worker 被接管后刚退出正在读的流。允许用发起调用时的 lease.epoch 追加落库
        （不改任何业务表），才能不漏记这些已经产生的真实调用开销。
    """
    with Session(engine) as session, session.begin():
        session.add(
            LLMCall(
                attempt_id=lease.attempt_id,
                lease_epoch=lease.epoch,
                purpose=call.purpose,
                step_no=call.step_no,
                turn_retry=call.turn_retry,
                http_retry=call.http_retry,
                model=call.model,
                started_at=call.started_at,
                wait_ms=call.wait_ms,
                first_token_ms=call.first_token_ms,
                duration_ms=call.duration_ms,
                prompt_tokens=call.prompt_tokens,
                completion_tokens=call.completion_tokens,
                status=call.status,
            )
        )


def save_understanding(engine: Engine, lease: Lease, understood: Understanding) -> None:
    """写入理解题目的结果（标题、说明、猜的格式），并写 run_understood 事件（刷新页面能恢复标题）。

    和 commit_step 一样先校验 epoch：执行权已被取代的 worker 不能再改这道题。
    猜的格式写进 guessed_format，不碰 answer_format（调用方给定的格式，见迁移 0006）。
    """
    with Session(engine) as session, session.begin():
        _fence(session, lease, lease_until=func.now() + LEASE)
        session.execute(
            update(Run)
            .where(Run.id == lease.run_id)
            .values(
                title=understood.title,
                answer_label=understood.label,
                guessed_format=understood.answer_format,
            )
        )
        add_event(
            session,
            lease.run_id,
            "run_understood",
            {
                "title": understood.title,
                "label": understood.label,
                "answer_format": understood.answer_format,
                "research": understood.research,
                "degraded": understood.degraded,
            },
        )
        _absorb_requeued_outbox(session, lease.attempt_id, "claimed")


def finish(
    engine: Engine,
    lease: Lease,
    final: dict[str, Any] | None,
    violation: str | None,
    written: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    """执行正常结束：提交了答案，或触发了停止条件。

    context：这一轮的完整上下文，下一轮追问接着用（conversation.py）。

    written：撰写的回答（compose.py），存进 final.written，并写 answer_written 事件：
    前端用它替换逐字显示的片段（片段里可能有被校验删掉的 [n]）。
    """
    if written is not None:
        final = {**final, "written": written}
    with Session(engine) as session, session.begin():
        _fence(
            session,
            lease,
            status="completed",
            final=final,
            violation=violation,
            context=context,
            finished_at=func.now(),
        )
        session.execute(update(Run).where(Run.id == lease.run_id).values(status="completed"))
        if written is not None:
            add_event(
                session,
                lease.run_id,
                "answer_written",
                {"attempt_id": lease.attempt_id, **written},
            )
        add_event(
            session,
            lease.run_id,
            "attempt_finished",
            {"attempt_id": lease.attempt_id, "final": final, "violation": violation},
        )
        _absorb_requeued_outbox(session, lease.attempt_id, "cancelled")
        # 空出一个位子：叫醒 dispatcher 去发排队的下一道（M1.6，有空位才发）
        notify_outbox(session)


def fail(
    engine: Engine,
    lease: Lease,
    error: str,
    *,
    retry_model: str | None = None,
) -> bool:
    """执行出错（网关报错、超时……）；满足条件时在同一事务内免费发起 1 次自动重试。

    返回 True 表示已在同一事务内新建了 trigger='retry' 的下一次执行（系统自动兜底不额外扣配额）；
    返回 False 表示不重试（非临时模型故障、已是自动重试轮、或已过截止时间）。
    全局无死锁加锁顺序：Attempt -> Run -> Outbox。
    """
    with Session(engine) as session, session.begin():
        attempt = session.execute(
            select(Attempt)
            .where(
                Attempt.id == lease.attempt_id,
                Attempt.lease_epoch == lease.epoch,
                Attempt.status == "running",
            )
            .with_for_update()
        ).scalar_one_or_none()
        if attempt is None:
            raise LeaseLost

        now = session.scalar(select(func.clock_timestamp()))
        assert now is not None
        within_deadline = now < attempt.deadline_at
        if not within_deadline:
            error = "deadline_exceeded"
        will_retry = retry_model is not None and within_deadline

        attempt.status = "failed"
        attempt.error = error
        attempt.finished_at = now

        add_event(
            session,
            lease.run_id,
            "attempt_failed",
            {"attempt_id": lease.attempt_id, "error": error, "will_retry": will_retry},
        )
        if not will_retry:
            session.execute(update(Run).where(Run.id == lease.run_id).values(status="failed"))
            _absorb_requeued_outbox(session, lease.attempt_id, "cancelled")
            notify_outbox(session)
            return False

        assert retry_model is not None
        _absorb_requeued_outbox(session, lease.attempt_id, "cancelled")
        next_no = (
            session.scalar(
                select(func.max(Attempt.attempt_no)).where(Attempt.run_id == lease.run_id)
            )
            or 0
        ) + 1
        _enqueue_attempt(
            session,
            lease.run_id,
            next_no,
            trigger="retry",
            model=retry_model,
            created_at=now,
        )
        return True


def wait_for_user(engine: Engine, lease: Lease) -> None:
    """清单列好了，交回执行权，等用户确认（plan.confirm 会把它改回 pending 重新排队）。

    要在图返回之后调用，不能在节点里：状态一改成 waiting，图就存不了“停在等确认”这个断点了
    （写断点要求状态是 running，见 graph/saver.py）。
    """
    with Session(engine) as session, session.begin():
        # 列清单没用完的额度不再占着，确认时会另给一份正式预算
        _fence(session, lease, status="waiting", lease_owner=None, lease_until=None,
               write_tokens_left=None,
               deadline_at=func.now() + CONFIRM_DEADLINE)
        session.execute(update(Run).where(Run.id == lease.run_id).values(status="waiting"))
        add_event(session, lease.run_id, "attempt_waiting", {"attempt_id": lease.attempt_id})
        _absorb_requeued_outbox(session, lease.attempt_id, "cancelled")
        notify_outbox(session)  # 空出一个位子


def cancel_unconfirmed(engine: Engine) -> list[int]:
    """巡检：清单超过 24 小时没人确认，或者等确认时要查的文件没了，就取消。返回取消了哪些 attempt。

    文件没了还留着的话，每人只能有一个的深度调研名额要白占到 24 小时。
    """
    file_gone = (select(Document.id).join(Run, Document.id == any_(Run.document_ids))
                 .where(Run.id == Attempt.run_id, Document.status == "deleting").exists())
    with Session(engine) as session, session.begin():
        overdue = session.execute(
            select(Attempt, file_gone)
            .where(Attempt.status == "waiting",
                   or_(Attempt.deadline_at < func.now(), file_gone))
            .order_by(Attempt.id)
            # 等到锁以后 PG 会用最新的数据重新核对条件：刚好在这时确认了的，不会再被取消
            .with_for_update(of=Attempt)
        ).all()
        for attempt, gone in overdue:
            attempt.status = "cancelled"
            attempt.error = "documents_gone" if gone else "not_confirmed"
            attempt.finished_at = func.now()
            session.execute(
                update(Run).where(Run.id == attempt.run_id).values(status="cancelled"))
            add_event(session, attempt.run_id, "attempt_cancelled",
                      {"attempt_id": attempt.id, "error": attempt.error})
        return [attempt.id for attempt, _ in overdue]


def renew(engine: Engine, lease: Lease) -> bool:
    """续租。返回 False 表示执行权已经不是自己的了。"""
    with Session(engine) as session, session.begin():
        result = session.execute(
            update(Attempt)
            .where(
                Attempt.id == lease.attempt_id,
                Attempt.lease_epoch == lease.epoch,
                Attempt.status == "running",
            )
            .values(lease_until=func.now() + LEASE)
        )
        if result.rowcount != 1:
            return False
        _absorb_requeued_outbox(session, lease.attempt_id, "claimed")
        return True


def give_up(engine: Engine, lease: Lease) -> None:
    """主动交出执行权，让别的 Worker 从断点接着做：epoch 加 1，自己手上的立刻作废，租约当场到期。

    只停止续租不够：深度调研有几个线程，线程 A 卡住决定停下时，线程 B 可能正好提交一步，
    而提交步骤会把租约再续 90 秒。之后由巡检重新排队、别人领取，算一次接管。
    """
    with Session(engine) as session, session.begin():
        session.execute(
            update(Attempt)
            .where(Attempt.id == lease.attempt_id, Attempt.lease_epoch == lease.epoch,
                   Attempt.status == "running")
            .values(lease_epoch=Attempt.lease_epoch + 1, lease_until=func.clock_timestamp())
        )


def requeue_expired_leases(engine: Engine) -> tuple[list[int], list[int]]:
    """巡检过期租约：未超限的补投 outbox 等待接管，已超限的直接判终态失败。

    返回 (已重置 outbox 待接管的 attempt id, 已达上限直接判失败的 attempt id)。

    为什么可接管时不立刻把 Attempt.lease_epoch 加 1（规则 3a，review/03 §5.1）：
        如果原 worker A 只是短暂抖动没能按时续租，在真正有新 worker B 领取之前 A 又活过来了，
        只要 epoch 没变，A 还能正常续租并把题做完；一旦 B 真的执行了 claim()，epoch 才会 +1 挡住 A。
    """
    with Session(engine) as session, session.begin():
        candidate_ids = session.scalars(
            select(Attempt.id)
            .where(Attempt.status == "running", Attempt.lease_until < func.now())
            .order_by(Attempt.id.asc())
        ).all()
        requeued: list[int] = []
        failed: list[int] = []
        need_notify = False

        for attempt_id in candidate_ids:
            attempt = session.execute(
                select(Attempt).where(Attempt.id == attempt_id).with_for_update()
            ).scalar_one_or_none()
            now = session.scalar(select(func.clock_timestamp()))
            assert now is not None
            if (
                attempt is None
                or attempt.status != "running"
                or attempt.lease_until is None
                or attempt.lease_until >= now
            ):
                continue  # 等锁期间原 worker 已续租，或已被新 worker 抢先认领

            error: str | None = None
            if attempt.deadline_at < now:
                error = "deadline_exceeded"
            elif attempt.takeovers >= MAX_TAKEOVERS:
                error = "worker_lost"

            if error is not None:
                attempt.status = "failed"
                attempt.error = error
                attempt.lease_epoch = attempt.lease_epoch + 1
                attempt.finished_at = now
                session.execute(update(Run).where(Run.id == attempt.run_id).values(status="failed"))
                add_event(
                    session,
                    attempt.run_id,
                    "attempt_failed",
                    {"attempt_id": attempt.id, "error": error},
                )
                _absorb_requeued_outbox(session, attempt.id, "cancelled")
                failed.append(attempt.id)
                need_notify = True
                continue

            outbox = session.execute(
                select(Outbox)
                .where(Outbox.attempt_id == attempt.id)
                .order_by(Outbox.id.desc())
                .limit(1)
                .with_for_update()
            ).scalar_one_or_none()
            if outbox is None:
                session.add(Outbox(attempt_id=attempt.id, next_attempt_at=now))
                requeued.append(attempt.id)
                need_notify = True
            elif outbox.status in ("claimed", "cancelled"):
                # 这一轮租约过期尚未补投过：复用同一行 outbox 改回 pending，重发计数归零
                outbox.status = "pending"
                outbox.tries = 0
                outbox.redeliveries = 0
                outbox.next_attempt_at = now
                requeued.append(attempt.id)
                need_notify = True

        if need_notify:
            notify_outbox(session)
        return requeued, failed


@dataclass(eq=False)
class _Phase:
    """一个线程正在做的事，和它最晚该在什么时候做完。"""

    name: str
    deadline: float


class LeaseKeeper:
    """心跳兼监督者线程（PLAN §5.2，review/03 §3）：每 5 秒检查一次，每 15 秒续一次 90 秒租约。

    承担三件事：
        1. 续租与失权检测：每 15 秒调 renew()；一旦返回 False（被别的 worker 接管或用户点停止），
           立即举起停止标志唤醒排队线程和 0.5 秒流读取；
        2. 阶段预算与整次执行的截止时间：每个线程进入 load / llm / 工具 / finish 时登记截止时刻，
           各记各的（理解题目、深度调研的子 Agent 都不在主线程）。任何一个超时，整次执行都停下，
           交出执行权让其他 worker 从断点接管；到了截止时间则通知主线程判超时失败；
        3. 60 秒卡死自杀：举旗后若 60 秒内没有任何线程有动静、也没退出，调 on_stuck_kill
           （默认 os._exit(1)）直接结束当前子进程，由 Celery 自动补起新进程。
    """

    def __init__(
        self,
        engine: Engine,
        lease: Lease,
        *,
        live_redis: redis.Redis | None = None,
        on_lost: Callable[[], None] | None = None,
        on_stuck_kill: Callable[[], None] | None = None,
        supervisor_interval: float | None = None,
        renew_interval: float | None = None,
        stuck_grace_seconds: float | None = None,
    ) -> None:
        self.engine = engine
        self.lease = lease
        self._live_redis = live_redis
        self.lost = threading.Event()  # 供信号量等牌与收尾识别“本次执行已进入中止态”
        self.stopped_renewing = threading.Event()  # 一旦置位，后台 verify_lease 也立即返回 False
        self.stop_reason: str | None = None  # "lease_lost" | "phase_timeout" | "deadline_exceeded"
        self._on_lost = on_lost
        self._on_stuck_kill: Callable[[], None] = on_stuck_kill or (lambda: os._exit(1))
        self._supervisor_interval = (
            SUPERVISOR_EVERY_SECONDS if supervisor_interval is None else supervisor_interval
        )
        self._renew_interval = RENEW_EVERY_SECONDS if renew_interval is None else renew_interval
        self._stuck_grace = (
            STUCK_GRACE_SECONDS if stuck_grace_seconds is None else stuck_grace_seconds
        )
        self._attempt_deadline = time.monotonic() + max(0.0, lease.remaining_seconds)
        self._lock = threading.Lock()
        self._phases: dict[int, _Phase] = {}  # 线程编号 -> 它现在的阶段
        # 触发停止后，最后一次有线程切换阶段（或触发当时）的时刻：满 stuck_grace 未退出即强退
        self._flagged_at: float | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()  # 被退出信号或 Redis 取消广播立即拍醒
        self._stop_requested = threading.Event()  # Redis 收到停止广播，唤醒监督者立刻去 PG 复核租约
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._stop_thread = (
            threading.Thread(target=self._watch_stop, daemon=True)
            if live_redis is not None
            else None
        )

    @contextmanager
    def phase(
        self, name: str, budget_seconds: float, *, allow_after_stop: bool = False
    ) -> Iterator[None]:
        """登记当前线程正在做什么、最多做几秒。"""
        if not allow_after_stop:
            self.check_stop()
        with self._switch_to(_Phase(name, time.monotonic() + budget_seconds)):
            yield

    @contextmanager
    def suspend_phase(self) -> Iterator[None]:
        """finalize 等后台理解题目（可能正在排队等并发名额）时，暂停这个线程当前工具的 60s 计时。"""
        started = time.monotonic()
        paused = self._phases.get(threading.get_ident())
        with self._switch_to(None):
            try:
                yield
            finally:
                if paused is not None:  # 等了多久，截止时刻就往后推多久
                    paused.deadline += time.monotonic() - started

    @contextmanager
    def _switch_to(self, phase: _Phase | None) -> Iterator[None]:
        """把当前线程换到这个阶段（None = 不计时），结束后换回原来的。"""
        thread = threading.get_ident()
        with self._lock:
            before = self._phases.get(thread)
            self._set_phase(thread, phase)
        try:
            yield
        finally:
            with self._lock:
                self._set_phase(thread, before)

    def _set_phase(self, thread: int, phase: _Phase | None) -> None:
        if phase is None:
            self._phases.pop(thread, None)
        else:
            self._phases[thread] = phase
        if self.stop_reason is not None:
            # 有线程离开原来的阶段去收尾了，说明没有卡死：重新开始数 60 秒
            self._flagged_at = time.monotonic()

    def verify_lease(self) -> bool:
        """供 GovernedChatModel 借到名额后复核租约：监督者一旦停租就返回 False，禁后台旁路续命。"""
        if self.stopped_renewing.is_set():
            return False
        ok = renew(self.engine, self.lease)
        if not ok:
            self._trigger_stop("lease_lost")
        return ok

    def check_stop(self) -> bool:
        """主循环、流读取与信号量共用的停止检查：过了截止时间抛超限异常，其余停止抛 LeaseLost。"""
        reason = self.stop_reason
        if reason is None:
            return False
        if reason == "deadline_exceeded":
            raise AttemptDeadlineExceeded
        raise LeaseLost

    def hand_over(self, reason: str) -> None:
        """这个进程做不下去了（某一步卡住，或模型接口暂时不通）：全部线程停下，换别人从断点接着做。"""
        if not self._trigger_stop(reason):
            return
        try:
            give_up(self.engine, self.lease)
        except OperationalError:
            # 数据库也连不上：反正不再续租了，最多 90 秒后租约自己到期
            log.exception("attempt %s 交出执行权失败，等租约到期", self.lease.attempt_id)

    def _trigger_stop(self, reason: str) -> bool:
        """举起停止标志，返回这次是不是第一个举的。"""
        notify = False
        with self._lock:
            if self.stop_reason is None:
                self.stop_reason = reason
                self._flagged_at = time.monotonic()
                self.stopped_renewing.set()
                self.lost.set()
                notify = True
        if notify:
            if self._on_lost is not None:
                self._on_lost()
            log.warning(
                "attempt %s 监督者触发停止（原因=%s），停止续租", self.lease.attempt_id, reason
            )
        return notify

    def _watch_stop(self) -> None:
        """在同一条线程内订阅 Redis 取消频道：收到停止广播后立即拍醒监督者去 PG 核实失权。

        收到消息后不提前退出循环（直到 stop_reason 置位或退出 with）：即便遇到同 run 旧轮次残留广播
        或测试重置主键留下的旧标记，也不会丢失后续真正的停止通知。
        """
        assert self._live_redis is not None
        pubsub = self._live_redis.pubsub()
        try:
            pubsub.subscribe(live.stop_channel(self.lease.run_id))
            # 先收下 Redis 订阅成功回执，再查短期标记：防 SUBSCRIBE 与 SET/PUBLISH 跨连接乱序漏接
            pubsub.get_message(timeout=1.0)
            if self._live_redis.exists(live.stop_key(self.lease.attempt_id)):
                self._stop_requested.set()
                self._wake.set()
            while not self._stop.is_set() and self.stop_reason is None:
                msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
                if msg is not None:
                    self._stop_requested.set()
                    self._wake.set()
        except redis.RedisError:
            log.debug("attempt %s 监听 Redis 停止频道不可用，回退 PG 续租", self.lease.attempt_id)
        finally:
            try:
                pubsub.close()
            except redis.RedisError:
                pass

    def _run(self) -> None:
        next_renew = time.monotonic() + self._renew_interval
        while True:
            self._wake.wait(self._supervisor_interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            now = time.monotonic()
            if self.stop_reason is None:
                if now >= self._attempt_deadline:
                    self._trigger_stop("deadline_exceeded")
                    continue
                with self._lock:
                    overdue = [p.name for p in self._phases.values() if now >= p.deadline]
                if overdue:
                    log.error("attempt %s 的 %s 超过时限，交给别的 Worker 接管",
                              self.lease.attempt_id, overdue)
                    self.hand_over("phase_timeout")
                    continue
                if self._stop_requested.is_set() or now >= next_renew:
                    self._stop_requested.clear()
                    next_renew = now + self._renew_interval
                    try:
                        if not renew(self.engine, self.lease):
                            self._trigger_stop("lease_lost")
                    except OperationalError:
                        # 数据库短暂抖动（例如重启）：下一轮再试，90 秒租约内有多次机会
                        log.exception("attempt %s 续租失败，稍后重试", self.lease.attempt_id)
            else:
                should_kill = False
                stuck_where = "cleanup"
                with self._lock:
                    if (
                        not self._stop.is_set()
                        and self._flagged_at is not None
                        and now - self._flagged_at >= self._stuck_grace
                    ):
                        stuck_where = "、".join(p.name for p in self._phases.values()) or "cleanup"
                        should_kill = True
                if should_kill:
                    log.critical(
                        "attempt %s 停止（%s）后在 %s 停留超 %.1fs 未退出，强制终结当前子进程",
                        self.lease.attempt_id,
                        self.stop_reason,
                        stuck_where,
                        self._stuck_grace,
                    )
                    self._on_stuck_kill()
                    return

    def __enter__(self) -> LeaseKeeper:
        self._thread.start()
        if self._stop_thread is not None:
            self._stop_thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join()
        if self._stop_thread is not None:
            self._stop_thread.join()
