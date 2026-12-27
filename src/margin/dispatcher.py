"""Dispatcher：把 outbox 里待投递的 attempt 发到 RabbitMQ 队列；顺带做租约巡检和消息丢失对账。

启动：python -m margin.dispatcher（compose 里的 dispatcher 服务，单实例运行）

为什么不在 API 里直接发 Celery 消息：见 runs._enqueue_attempt 的 Outbox 说明。
API 只负责把“要投递”写进 outbox 表（和建任务同一个事务）并 NOTIFY；这里平时在 LISTEN 上等通知，
被叫醒就扫一次 outbox，发出去后标记 sent。最多等 10 秒也会自己扫一次（兜底，见 main）。

多用户公平调度（M3b-5，单实例 dispatcher 负责全局排座）：
    1. 单人并发封顶：每个用户未结束的题按先后排号，只有前 3 道（user_max_active_runs）有资格投递，
       第 4 道起留在 outbox 排队，绝不把所有 worker 占满；
    2. 按用户轮流派发：多个人都有题在等空位时，先发各人的第 1 道待发题，同一轮次内谁最久没被派过
       （user_dispatch.last_sent_at 最早，没派过的排最前）就先发谁。

投递语义是“至少一次”：消息发出去了、但标记 sent 的事务没提交成功（例如这时进程崩溃），
下一轮会再发一次。重复的消息没关系——worker 领取执行权时只有一个能成功（lease.claim）。

出错策略：发消息失败（RabbitMQ 连不上、拒收、迟迟不确认）是预期内的外部故障，记下失败次数、
推迟下次投递时间；数据库出错则让进程直接退出，由 compose 的 restart 策略重新拉起。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from amqp.exceptions import NotFound, RecoverableConnectionError
from celery import Celery
from kombu import Connection
from kombu.exceptions import OperationalError
from sqlalchemy import Engine, Subquery, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from . import lease, metrics
from .db import get_engine
from .graph.saver import delete_finished
from .models import Attempt, Outbox, Run, UserDispatch
from .runs import OUTBOX_CHANNEL, add_event, notify_outbox
from .settings import get_settings

log = logging.getLogger(__name__)

# 一轮的节奏：没有通知时最多等 10 秒也扫一次 outbox（兜底）；
# 巡检（过期租约 + 消息丢失对账）每 10 秒一次。
# 原来是两个数（兜底 10 秒、巡检 15 秒），合成一个好讲：出了事最多晚 10 秒被发现（M1.6）
TICK_SECONDS = 10.0
BATCH = 50  # 一轮最多投递多少条
MAX_BACKOFF_SECONDS = 60
CONFIRM_TIMEOUT_SECONDS = 5  # 发出一条消息后最多等 RabbitMQ 的“收到了”（发送确认）多久
SOCKET_TIMEOUT_SECONDS = 10  # 发消息连接上单次网络读 / 写最多等多久
PROBE_TIMEOUT_SECONDS = 3.0  # 巡检探测队列状态时单次建连 / socket 读写最多等多久
# ---- 重发（resend_lost）----
RESEND_AFTER = timedelta(minutes=1)  # 发出 1 分钟还没 claim 就重发；之后每次间隔翻倍
MAX_REDELIVERIES = 3  # 最多重发 3 次，之后再等一个间隔还没 claim 就把 attempt 判为失败
CLEAN_EVERY_SECONDS = 600  # 每 10 分钟清理一次已结束执行留下的断点
BACKLOG_WARN_SECONDS = 120  # RabbitMQ 里就绪数连续 2 分钟不为 0：记 warning（M6 接告警）
TASK_QUEUE = "celery"  # Celery 默认的任务队列名；worker 和 dispatcher 都没改过它
DEFAULT_USER_MAX_ACTIVE = 3  # 每个用户最多同时有几道题在途（配置项 user_max_active_runs）
RESEARCH_MAX_ACTIVE = 2  # 深度调研全站同时最多几个：一个要占 Worker 半小时左右
DEFAULT_WORKER_CONCURRENCY = 8  # 单个 worker 容器默认子进程数（配置项 worker_concurrency）


def _awaiting_claim_condition() -> Any:
    """一个 attempt 正在等待 worker 领取：要么是首次 pending，要么是 running 但租约已过期等接管。"""
    return or_(
        Attempt.status == "pending",
        and_(Attempt.status == "running", Attempt.lease_until < func.now()),
    )


def free_slots(session: Session, capacity: int) -> int:
    """worker 还有几个空位 = 总位子数 − 在途占槽数（可能为负：worker 刚少了一个时）。

    capacity 是总位子数：消费者数 × 每个 worker 的子进程数（main 里按最近一次巡检算）。
    在途占槽只算两类：
        1. 正在运行且租约尚未过期的 attempt（租约已过期的死 worker 不再占槽，否则全挂满槽时会死锁、
           永远派不出接管消息）；
        2. 已经发往 RabbitMQ（outbox.status='sent'）、还在等 worker 认领的消息（含首次和接管派发；
           worker 一旦 claim 成功会把 outbox 标为 'claimed'，不会和第 1 类重复计数）。
    """
    running = (
        select(func.count())
        .select_from(Attempt)
        .where(Attempt.status == "running", Attempt.lease_until >= func.now())
        .scalar_subquery()
    )
    unclaimed = (
        select(func.count())
        .select_from(Outbox)
        .join(Attempt, Attempt.id == Outbox.attempt_id)
        .where(Outbox.status == "sent", _awaiting_claim_condition())
        .scalar_subquery()
    )
    return capacity - session.scalar(select(running + unclaimed))


def _eligible_pending_outbox(user_max_active: int) -> Subquery:
    """找出每个用户排进前 user_max_active 名、目前还在 outbox 待投递（含过期补投待接管）的记录。

    普通问答和深度调研分开排：深度调研每人本来就只能有 1 个，不占普通问答的 3 个。

    深度调研另有一条：全站同时最多 RESEARCH_MAX_ACTIVE 个，免得把 Worker 全占满，普通问答没人做。
    已经在跑的（租约过期、等接管）本来就占着名额，照发；还没开始的，已占的加上自己的排位不能超。

    为什么按“该用户全部未结束的 attempt（running + pending）”统一排号 user_pos：
        1. 前 3 道只要还没结束（不管是正在跑、租约刚过期等接管、已发 MQ 等认领、还是退避重发），
           第 4 道就一直是第 4 名，绝不会趁第 3 道崩溃等接管的空档越位发出；
        2. 外层校验 _awaiting_claim_condition()：如果巡检刚把 outbox 置回 pending，原 worker 紧接着
           按规则 3a 恢复续租了，这里自动跳过，既不多发废消息，也不让 seconds_until_due 空转。
    """
    unfinished = (
        select(
            Attempt.id.label("attempt_id"),
            Run.owner_id.label("owner_id"),
            func.row_number()
            .over(partition_by=(Run.owner_id, Run.kind), order_by=Attempt.id)
            .label("user_pos"),
        )
        .join(Run, Run.id == Attempt.run_id)
        .where(Attempt.status.in_(["running", "pending"]))
        .subquery("unfinished")
    )
    waiting = (
        select(
            Outbox.id.label("outbox_id"),
            Outbox.next_attempt_at.label("next_attempt_at"),
            unfinished.c.owner_id.label("owner_id"),
            Attempt.status.label("status"),
            Run.kind.label("kind"),
            func.row_number()
            .over(partition_by=(Run.kind, Attempt.status), order_by=Outbox.id)
            .label("kind_pos"),
        )
        .join(unfinished, unfinished.c.attempt_id == Outbox.attempt_id)
        .join(Attempt, Attempt.id == Outbox.attempt_id)
        .join(Run, Run.id == Attempt.run_id)
        .where(
            unfinished.c.user_pos <= user_max_active,
            Outbox.status == "pending",
            _awaiting_claim_condition(),
        )
        .subquery("waiting")
    )
    research_active = (
        select(func.count(func.distinct(Attempt.id)))
        .join(Run, Run.id == Attempt.run_id)
        .outerjoin(Outbox, and_(Outbox.attempt_id == Attempt.id, Outbox.status == "sent"))
        .where(
            Run.kind == "research",
            or_(Attempt.status == "running",
                and_(Attempt.status == "pending", Outbox.id.is_not(None))),
        )
        .scalar_subquery()
    )
    return (
        select(waiting.c.outbox_id, waiting.c.next_attempt_at, waiting.c.owner_id)
        .where(or_(
            waiting.c.kind != "research",
            waiting.c.status == "running",
            research_active + waiting.c.kind_pos <= RESEARCH_MAX_ACTIVE,
        ))
        .subquery("eligible")
    )


def dispatch_once(
    engine: Engine,
    publish: Callable[[int], None],
    capacity: int,
    *,
    user_max_active: int = DEFAULT_USER_MAX_ACTIVE,
) -> int:
    """投递一轮：worker 有几个空位就取几条合格且到期的 pending 记录逐条发送，返回发送成功的条数。

    有空位才发（M1.6，D28）+ 单人封顶与跨用户公平轮转（M3b-5，D30）：
        1. 先用 _eligible_pending_outbox 卡住每人最多同时 user_max_active 道；
        2. 对每个用户当前到期的可发记录按先后编轮次号 pending_rn = 1, 2, 3……
           先取各人的第 1 道，再取第 2 道；同一轮次号内按 user_dispatch.last_sent_at 升序
           （NULLS FIRST：新用户最优先，最久没派过的排前面），避免慢任务用户被快任务饿死。
    先查出本轮按公平轮转排好序的候选名单，再对每条消息用独立的小事务发送并立刻提交：
        1. 一条消息一旦经 RabbitMQ 确认收到，它的 Outbox 行锁立刻随事务提交释放——
           worker 毫秒级收到消息调 lease.claim 更新 Outbox='claimed' 时，绝不会被同批下一条消息的
           RabbitMQ 慢确认（告警时最长 27 秒）卡住；
        2. 前面已成功发进 RabbitMQ 的消息立刻落定为 sent，不会因为同批后一条异常而回滚成 pending。
    """
    with Session(engine) as session:
        free = free_slots(session, capacity)
        if free <= 0:
            return 0
        eligible = _eligible_pending_outbox(user_max_active)
        ranked = (
            select(
                eligible.c.outbox_id,
                eligible.c.owner_id,
                func.row_number()
                .over(partition_by=eligible.c.owner_id, order_by=eligible.c.outbox_id)
                .label("pending_rn"),
            )
            .where(eligible.c.next_attempt_at <= func.now())
            .subquery("ranked")
        )
        plan = session.execute(
            select(Outbox.id, ranked.c.owner_id)
            .join(ranked, ranked.c.outbox_id == Outbox.id)
            .outerjoin(UserDispatch, UserDispatch.owner_id == ranked.c.owner_id)
            .where(Outbox.status == "pending", Outbox.next_attempt_at <= func.now())
            .order_by(
                ranked.c.pending_rn.asc(),
                UserDispatch.last_sent_at.asc().nulls_first(),
                Outbox.id.asc(),
            )
            .limit(min(free, BATCH))
        ).all()

    sent = 0
    for outbox_id, owner_id in plan:
        with Session(engine) as session, session.begin():
            row = session.execute(
                select(Outbox)
                .join(Attempt, Attempt.id == Outbox.attempt_id)
                .where(
                    Outbox.id == outbox_id,
                    Outbox.status == "pending",
                    Outbox.next_attempt_at <= func.clock_timestamp(),
                    _awaiting_claim_condition(),
                )
                .with_for_update(of=Outbox, skip_locked=True)
            ).scalar_one_or_none()
            if row is None:
                continue
            try:
                publish(row.attempt_id)
            except OperationalError:
                # 发送失败（连不上、拒收、等确认超时，实测都是这一个异常，见 make_publisher）：
                # 这条推迟 2、4、8……最多 60 秒再试，本轮剩下的也先不发了
                metrics.DISPATCHER_PUBLISH_ERRORS_TOTAL.inc()
                row.tries += 1
                delay = timedelta(seconds=min(2**row.tries, MAX_BACKOFF_SECONDS))
                row.next_attempt_at = func.clock_timestamp() + delay
                log.exception("投递 attempt %s 失败（第 %s 次）", row.attempt_id, row.tries)
                break
            sent_at = session.execute(
                pg_insert(UserDispatch)
                .values(owner_id=owner_id, last_sent_at=func.clock_timestamp())
                .on_conflict_do_update(
                    index_elements=[UserDispatch.owner_id],
                    set_={"last_sent_at": func.clock_timestamp()},
                )
                .returning(UserDispatch.last_sent_at)
            ).scalar_one()
            row.status = "sent"
            row.sent_at = sent_at
            sent += 1
    if sent:
        metrics.DISPATCHER_DISPATCHED_TOTAL.inc(sent)
    with Session(engine) as session:
        metrics.DISPATCHER_STATE.update_free_slots(free_slots(session, capacity))
    return sent


def make_publisher(broker_url: str) -> Callable[[int], None]:
    """返回一个“把 attempt_id 发到队列、等到 RabbitMQ 确认收到才返回”的函数。

    只用来发消息的 Celery 实例：send_task 按任务名发送，不需要导入 worker 的任务代码。
    任务名、队列名（默认 celery）和 worker 那边一致，消息就会进同一个队列。

    发送确认（publisher confirm）：RabbitMQ 把消息写进队列（持久化消息要先写盘）后回一个“收到了”，
    这里收到才返回，dispatcher 才把 outbox 标记为 sent。没有确认时 sent 只代表“交给了网络”。
    三种失败实测都抛 kombu 的 OperationalError（2026-10-06，celery 5.6、RabbitMQ 4.3）：
        连不上              原因是 ConnectionRefusedError
        拒收（nack）        原因是 MessageNacked，例如队列满了且设置为拒收新消息
        迟迟不确认          原因是 TimeoutError，例如 RabbitMQ 内存 / 磁盘告警时会暂停所有发送方
    后两种必须设超时：等确认默认不设上限；而且实测只设 confirm_timeout 不够——超时后 kombu 关闭通道时
    还要等 RabbitMQ 回复，告警期间等不到，dispatcher 会永远卡在这里。socket 读写超时兜住这一步
    （容器里实测：告警时约 27 秒抛出 = 等确认 5 秒 + 关闭通道、连接各等一次读超时）。
    注意 read_timeout 只在 Linux 上按“秒”生效：py-amqp 按 Linux 的格式设置 SO_RCVTIMEO，
    Windows 会把它当成毫秒。dispatcher 只跑在容器里，所以没关系；在 Windows 上做实验时别被误导。

    task_publish_retry=False：Celery 默认会在发送失败时立即重试 3 次。dispatcher 自己有退避重试，
    再叠一层会让一次失败卡住 4 倍时间，所以关掉，失败直接交给 dispatch_once。
    """
    app = Celery("margin", broker=broker_url)
    app.conf.update(
        broker_transport_options={
            "confirm_publish": True,
            "read_timeout": SOCKET_TIMEOUT_SECONDS,
            "write_timeout": SOCKET_TIMEOUT_SECONDS,
        },
        task_publish_retry=False,
    )

    def publish(attempt_id: int) -> None:
        app.send_task("margin.execute_attempt", args=[attempt_id],
                      confirm_timeout=CONFIRM_TIMEOUT_SECONDS)

    return publish


@dataclass
class QueueState:
    """RabbitMQ 里任务队列此刻的状态。"""

    ready: int  # 就绪消息数：排队等着被取走的（不含已经推给 worker、还没确认的）
    consumers: int  # 消费者数：正在监听这个队列的 worker 通道


def read_queue_state(broker_url: str, *,
                     timeout: float = PROBE_TIMEOUT_SECONDS) -> QueueState | None:
    """用“被动声明”读任务队列的就绪消息数和消费者数；RabbitMQ 连不上或超时返回 None。

    被动声明（queue_declare passive=True）：只问“这个队列在不在、现在什么状态”，不创建、不修改队列。
    每次巡检（10 秒）开一条新连接、用完就关，比一直占着一条连接简单，开销可以忽略。
    max_retries=0：连不上就立刻返回，不在这里重试——下一轮巡检本来就会再试。

    为什么建连后还要对底层 socket 调 settimeout：
        connect_timeout 只管 TCP 握手与 AMQP 登录握手，py-amqp 在握手前会把 socket 设回无限阻塞
        （settimeout(None)）。若连接已建立但 broker 假死不回 queue_declare，没有这层超时就会把
        单线程 dispatcher 永远卡死。这里不用 transport_options 的 read_timeout（SO_RCVTIMEO）：
        py-amqp 在读帧体中途遇到 EAGAIN 会继续循环重读，且 SO_RCVTIMEO 在 Windows 上按毫秒解释；
        直接设 sock.settimeout 抛出的 TimeoutError（OSError 子类）在各平台行为一致。
    关闭方式：正常读完走 release() 礼貌关闭（避免 RabbitMQ 日志每 10 秒记一次异常断连警告）；
    超时或连接异常时在 finally 里调 collect() 直接关本地 socket，不再等假死的 broker 回关闭确认。
    """
    conn = Connection(broker_url, connect_timeout=timeout,
                      transport_options={"max_retries": 0})
    closed = False
    try:
        conn.ensure_connection(max_retries=0)
        conn.connection.sock.settimeout(timeout)
        _, ready, consumers = conn.default_channel.queue_declare(TASK_QUEUE, passive=True)
        conn.release()
        closed = True
        return QueueState(ready, consumers)
    except NotFound:
        # 队列不存在：worker 启动时、dispatcher 发消息时都会建它，不存在只能是 RabbitMQ 的数据没了
        # 而且 worker 也没在线。等同于“没有消费者”：不投递、不重发
        conn.release()
        closed = True
        return QueueState(ready=0, consumers=0)
    except (OperationalError, OSError, RecoverableConnectionError) as exc:
        # 建连异常由 Kombu 包装，但查询途中 broker 主动断开时，py-amqp 会直接抛异常。
        log.warning("读不到 RabbitMQ 队列状态（%s）：这一轮不投递、不判重发", type(exc).__name__)
        return None
    finally:
        if not closed:
            conn.collect()


def resend_lost(engine: Engine, queue: QueueState | None) -> tuple[list[int], list[int]]:
    """重发：消息发出去 1 分钟还没被 claim，就当它丢了，把 outbox 改回 pending 重新投递。

    queue 是 RabbitMQ 队列此刻的状态，读不到（RabbitMQ 连不上）时是 None。
    返回 (重发了的 attempt id, 重发次数用完、判为失败的 attempt id)。

    为什么需要：outbox 标成 sent 之后，消息还可能在 RabbitMQ 里丢掉（队列被清空、磁盘损坏），
    attempt 就会永远停在 pending——没有 worker 收到消息，重新生成也因为“还有执行没结束”被拒绝。
    PG 是唯一的裁判：判断错了的代价只是多一条消息，worker 领取时（lease.claim）会把重复的挡掉。

    为什么只看时间就够（M1.6，D28）：worker 收到消息先 claim（worker.execute），
    dispatcher 只在有空位时才发（dispatch_once），所以正常情况下“发出 → claim”只有几毫秒，
    RabbitMQ 里也没有排队的消息。
    发出 1 分钟还没 claim，只可能是丢了。

    判定：attempt 是 pending、outbox 是 sent、sent_at 早于 now − 1 分钟 × 2^重发次数。
    即第一次发出 1 分钟后重发，之后间隔 2、4 分钟（每次重发由投递更新 sent_at）；
    第 3 次重发后再过 8 分钟还没 claim，判 delivery_lost（从第一次发出算约 15 分钟）。
    一直送不到说明问题不是偶发丢消息（例如 worker 不认识这个任务名），继续发只会掩盖问题。

    前提（不满足就这一轮不判，10 秒后再看）：
        读得到队列状态      读不到时不知道 worker 在不在；
        消费者数不为 0      没有 worker 在线，发了也没人收——这是“worker 全挂了”，交给告警；
        就绪数为 0          有了“有空位才发”，正常时几乎总是 0。不为 0 说明出了别的问题
                            （子进程数配错、RabbitMQ 刚重启、worker 卡住），消息其实还在队列里排着，
                            这时按时间判会把排队的当成丢了。
    """
    if queue is None or queue.consumers == 0 or queue.ready > 0:
        return [], []
    with Session(engine) as session, session.begin():
        # 候选：发出去了（sent）但迟迟未被认领的（含首次 pending 与过期接管 running）。
        # 按 attempt_id 升序并按 Attempt -> Run -> Outbox 锁序逐条复核，防与 worker 续租/认领冲突
        candidate_pairs = session.execute(
            select(Outbox.id, Outbox.attempt_id)
            .join(Attempt, Attempt.id == Outbox.attempt_id)
            .where(Outbox.status == "sent", _awaiting_claim_condition())
            .order_by(Outbox.attempt_id.asc())
        ).all()
        resent, failed = [], []
        for outbox_id, attempt_id in candidate_pairs:
            attempt = session.execute(
                select(Attempt).where(Attempt.id == attempt_id).with_for_update()
            ).scalar_one_or_none()
            now = session.scalar(select(func.clock_timestamp()))
            assert now is not None
            if attempt is None:
                continue
            still_awaiting = attempt.status == "pending" or (
                attempt.status == "running"
                and attempt.lease_until is not None
                and attempt.lease_until < now
            )
            if not still_awaiting:
                continue  # 并发窗口内已被新 worker 认领，或原 worker 已按规则 3a 恢复续租
            outbox = session.get(Outbox, outbox_id)
            if outbox is None or outbox.status != "sent" or outbox.sent_at is None:
                continue
            if outbox.sent_at > now - RESEND_AFTER * (2**outbox.redeliveries):
                continue  # 还没到退避重发时间
            if outbox.redeliveries >= MAX_REDELIVERIES:
                _fail_undelivered(session, attempt, outbox, now)
                failed.append(attempt_id)
                continue
            outbox.status = "pending"
            outbox.next_attempt_at = now
            outbox.redeliveries = outbox.redeliveries + 1
            resent.append(attempt_id)
    if resent:
        metrics.OUTBOX_REDELIVERIES_TOTAL.inc(len(resent))
    if failed:
        metrics.OUTBOX_DELIVERY_LOST_TOTAL.inc(len(failed))
    return resent, failed


def _fail_undelivered(session: Session, attempt: Attempt, outbox: Outbox, now: datetime) -> None:
    """补发次数用完（首次或接管重发 3 次仍无人认领）：按 Attempt -> Run -> Outbox 锁序判失败。"""
    attempt.status = "failed"
    attempt.error = "delivery_lost"
    attempt.lease_epoch = attempt.lease_epoch + 1
    attempt.finished_at = now
    session.execute(update(Run).where(Run.id == attempt.run_id).values(status="failed"))
    add_event(
        session,
        attempt.run_id,
        "attempt_failed",
        {"attempt_id": attempt.id, "error": "delivery_lost"},
    )
    outbox.status = "cancelled"
    notify_outbox(session)


def listen(database_url: str, channel: str = OUTBOX_CHANNEL) -> psycopg.Connection:
    """开一条专用连接，在上面 LISTEN 一个频道（解析进程也用它，听有没有新上传的文档）。

    为什么专用、不从连接池借：LISTEN 是“这条连接”在听，通知只会送到这条连接上；
    池里的连接用完就还回去给别人用了。另外 PG 只在连接不处于未提交的事务里时才把通知交出来，
    所以用自动提交（autocommit）模式：每条语句执行完就提交，连接永远不会卡在一个打开的事务里。
    """
    conn = psycopg.connect(database_url, autocommit=True)
    conn.execute(f"LISTEN {channel}")
    return conn


def wait_for_notify(listener: psycopg.Connection, timeout: float) -> bool:
    """最多等 timeout 秒，收到通知就立刻返回 True，超时返回 False。

    notifies() 在等待期间不占 CPU（阻塞在 socket 上），和 time.sleep 一样省，但有通知时马上醒。
    连接断了（PG 重启）会抛 psycopg.OperationalError：不捕获，让进程退出、由 compose 重启，
    重启后重新 LISTEN；中间错过的通知由兜底扫描补上（通知不持久，没人在听就丢了）。
    """
    for _ in listener.notifies(timeout=timeout, stop_after=1):
        return True
    return False


def seconds_until_due(
    engine: Engine,
    capacity: int,
    *,
    user_max_active: int = DEFAULT_USER_MAX_ACTIVE,
) -> float:
    """离下一条“具备投递资格”的 pending 记录到期还有几秒（最多 TICK_SECONDS）。

    通知只负责“有新任务”“有题结束、空出位子”。投递失败后退避的记录到期时不会有人发通知，
    所以等待时间不能超过它的到期时间；已经到期的（例如一轮超过 BATCH 条没发完）返回 0，
    马上再扫一轮。
    必须和 dispatch_once 用同一个 _eligible_pending_outbox 过滤：如果全局还有空位，
    但唯一有积压的用户已经占满 3 道在途，他的第 4 道目前根本不具备投递资格——这里若不把它排除，
    就会一直返回 0 让主循环 100% CPU 空转查库。排除后返回 TICK_SECONDS 安静等题结束通知。
    """
    with Session(engine) as session:
        if free_slots(session, capacity) <= 0:
            return TICK_SECONDS
        eligible = _eligible_pending_outbox(user_max_active)
        due = session.scalar(
            select(func.extract("epoch", func.min(eligible.c.next_attempt_at) - func.now()))
        )
    if due is None:
        return TICK_SECONDS
    return max(0.0, min(float(due), TICK_SECONDS))


def inspect_once(
    engine: Engine,
    broker_url: str,
    *,
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY,
) -> QueueState | None:
    """一轮巡检：先在 PG 处理过期租约（补投待接管或超限判失败），再探测 RabbitMQ 并重发丢失的消息。

    把 requeue_expired_leases 放在队列探测前面：它只查 PG、不依赖队列状态，即使 RabbitMQ 没有回复，
    过期租约也已经先一步补投或收口完毕。
    """
    requeued, expired_failed = lease.requeue_expired_leases(engine)
    if requeued:
        metrics.LEASE_EXPIRED_REQUEUES_TOTAL.inc(len(requeued))
        log.warning("租约过期，重新排队等待接管：attempt %s", requeued)
    if expired_failed:
        metrics.LEASE_EXPIRED_TERMINAL_TOTAL.inc(len(expired_failed))
        log.error("租约过期且已达接管或总时长上限，判为失败：attempt %s", expired_failed)
    unconfirmed = lease.cancel_unconfirmed(engine)
    if unconfirmed:
        log.info("没有等到确认清单（超过 24 小时，或文件已到期），取消：attempt %s", unconfirmed)
    queue = read_queue_state(broker_url)
    resent, failed = resend_lost(engine, queue)
    if resent:
        log.warning("发出 1 分钟以上仍没有 worker 领取，重发：attempt %s", resent)
    if failed:
        log.error("重发 %s 次仍未送达，判为失败：attempt %s", MAX_REDELIVERIES, failed)

    inspected_at = time.time()
    if queue is None:
        metrics.DISPATCHER_STATE.record_inspection(
            inspected_at=inspected_at,
            rabbitmq_up=False,
        )
    else:
        capacity = queue.consumers * worker_concurrency
        with Session(engine) as session:
            free = free_slots(session, capacity)
        metrics.DISPATCHER_STATE.record_inspection(
            inspected_at=inspected_at,
            rabbitmq_up=True,
            messages_ready=queue.ready,
            consumers=queue.consumers,
            worker_capacity_slots=capacity,
            worker_free_slots=free,
        )
    return queue


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    engine = get_engine()
    publish = make_publisher(settings.broker_url)
    # 先 LISTEN 再进循环：启动前就已经在 outbox 里的记录由第一轮扫描处理，之后的靠通知
    listener = listen(settings.database_url)
    last_inspect = 0.0
    last_clean = 0.0
    queue: QueueState | None = None  # 最近一次巡检读到的队列状态；读不到时是 None
    backlog_since: float | None = None  # RabbitMQ 里的就绪数从什么时候起一直不为 0
    backlog_warned = False  # 这一段积压记过 warning 了没有
    metrics.start_dispatcher_metrics_server()
    log.info("dispatcher 启动（监控端点 :%s/metrics）", metrics.DISPATCHER_METRICS_PORT)
    while True:
        # 巡检按自己的计时器：通知随时会叫醒循环（每提交一道题就醒一次），不能醒一次就巡检一次。
        # 放在投递前面：启动后的第一轮要先读到队列状态（有几个 worker），才知道能发几条
        if time.monotonic() - last_inspect >= TICK_SECONDS:
            queue = inspect_once(
                engine,
                settings.broker_url,
                worker_concurrency=settings.worker_concurrency,
            )
            # 有空位才发以后，就绪数正常时几乎总是 0；一直不为 0 时重发也暂停了，要让人知道。
            # 每段积压只在满 2 分钟时记一条，不每 10 秒刷一次
            if queue is not None and queue.ready > 0:
                if backlog_since is None:
                    backlog_since = time.monotonic()
                if not backlog_warned and time.monotonic() - backlog_since >= BACKLOG_WARN_SECONDS:
                    log.warning("RabbitMQ 里有 %s 条消息排队超过 2 分钟（子进程数配错？"
                                "worker 卡住？），这期间不判重发", queue.ready)
                    backlog_warned = True
            else:
                backlog_since, backlog_warned = None, False
            last_inspect = time.monotonic()
        if time.monotonic() - last_clean >= CLEAN_EVERY_SECONDS:
            cleaned = delete_finished(engine)
            if cleaned:
                log.info("清理了 %s 次已结束执行的断点", cleaned)
            last_clean = time.monotonic()
        # 总位子数用最近一次巡检的消费者数（最多 10 秒前），不在每次投递时都连一次 RabbitMQ
        capacity = queue.consumers * settings.worker_concurrency if queue else 0
        max_active = settings.user_max_active_runs
        sent = dispatch_once(engine, publish, capacity, user_max_active=max_active)
        if sent:
            log.info("投递 %s 条", sent)
        # 等到：有通知、或最早的退避记录到期、或该巡检了（最多 10 秒）——哪个先到算哪个
        until_inspect = TICK_SECONDS - (time.monotonic() - last_inspect)
        due = seconds_until_due(engine, capacity, user_max_active=max_active)
        wait_for_notify(listener, max(0.0, min(due, until_inspect)))


if __name__ == "__main__":
    main()
