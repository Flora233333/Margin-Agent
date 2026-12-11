"""后台 worker：从 RabbitMQ 队列收到 attempt_id，领取执行权，运行 Harness，每一步写进数据库。

启动（Linux / 容器里；Celery 的多进程模式不支持 Windows）：
    celery -A margin.worker worker --concurrency 4 --loglevel INFO
--concurrency 4 = 4 个子进程，每个同一时间只执行一个任务。

Celery 是什么：Python 的后台任务框架。dispatcher 往 RabbitMQ 的队列里放一条消息
“执行 attempt 12”，worker 进程从队列取消息、调用下面的 execute_attempt(12)。
队列只负责“叫醒 worker”；这个 attempt 该不该由我执行，由数据库里的租约决定（lease.py）。
"""

from __future__ import annotations

import logging
import os
import re
import socket
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import Any

import redis
from celery import Celery
from sqlalchemy import Engine

from . import lease
from .assembly import build_llm, build_retriever
from .citations import CitationNumbers
from .compose import compose
from .db import get_engine
from .harness import TOOLS, build_registry, run_episode
from .harness.tools.base import ToolError
from .live import DeltaPublisher, make_redis
from .llm import ChatModel, describe_error
from .retrieval import Corpus, HybridRetriever
from .semaphore import GovernedChatModel, ModelSemaphore, SlotWaitCancelled
from .settings import get_settings
from .understand import understand

log = logging.getLogger(__name__)

celery_app = Celery("margin", broker=get_settings().broker_url)
celery_app.conf.update(
    # 任务执行完才确认（ack）消息。默认是“取到就确认”：worker 进程取到后崩溃，消息就丢了。
    # RabbitMQ 的确认是原生的：worker 主进程的连接一断（主进程被杀、容器重启），
    # 它没确认的消息立刻回到队列，不用像 Redis 那样等“可见性超时”。
    # 只对主进程成立：子进程被杀（超过硬时限、内存不够被系统杀掉）时，
    # 主进程照样替它确认，消息不回队列。这时库里的 attempt 已经是 running
    # （先 claim 再干活），由租约过期发现（lease.py）。
    # 推出去还没确认的消息在 RabbitMQ 这边没有时限：确认期限 consumer_timeout
    # 从 4.3 起只有 quorum 队列检查，我们的 celery 是经典队列，所以不配它
    task_acks_late=True,
    # 每个子进程只预取 1 条：手上只有正在执行的那一条，不会把别的任务压在自己这里排队。
    # 在管理界面里看：4 个子进程，这个 worker 的通道上预取数是 4
    worker_prefetch_multiplier=1,
    # 和 RabbitMQ 断线重连时，不要临时调低预取数（M1.6 实验 V8 发现）。
    # Celery 5.6.3 默认会按“还在执行的任务数”把预取数调低（4 → 3），说好执行完再调回来，
    # 但调回时只改了自己记的数，没有通知 RabbitMQ：日志写“已恢复到 4”，RabbitMQ 一直按 3 给消息，
    # 直到 worker 重启。dispatcher 按 4 个空位发（有空位才发），多出的那条就在 RabbitMQ 里排队，
    # 重发也因为“就绪数不为 0”暂停。不调低也不会多拿：发多少条由 dispatcher 按空位决定；
    # 重连后回到队列的“正在执行的任务”的消息，claim 会在几毫秒内跳过
    worker_enable_prefetch_count_reduction=False,
    # 硬时限：一个任务超过 25 分钟，Celery 直接杀掉这个子进程（只防整个进程冻住）。
    # 被杀后库里的 attempt 还是 running，但没人续租了，租约过期后由巡检判为失败
    task_time_limit=25 * 60,
    task_ignore_result=True,  # 结果写在 PG 里，不需要 Celery 再存一份
    # 除了任务队列，worker 还会给自己建两个临时队列：远程控制（celery inspect 等命令）和事件广播。
    # 它们默认“不持久、不独占”，RabbitMQ 4 起禁止这种队列（实测启动即报 transient_nonexcl_queues）。
    # 改成独占（exclusive）：只属于建它的那条连接，连接断开自动删除——本来就是临时队列该有的样子
    control_queue_exclusive=True,
    event_queue_exclusive=True,
)


def worker_id() -> str:
    """租约的持有者名：主机名 + 进程号，日志里能看出是哪个容器的哪个子进程。"""
    return f"{socket.gethostname()}:{os.getpid()}"


@cache
def _components() -> tuple[Corpus, HybridRetriever]:
    """语料和检索器：每个子进程第一次执行任务时加载一次（约 2 秒），之后复用。

    加载出错时 @cache 不记结果，下一个任务会再试一次（例如语料路径改对、重启 worker 之后）。
    """
    return build_retriever(get_settings())


@cache
def _llm(model: str, replica: int) -> ChatModel:
    return build_llm(get_settings(), model, replica)


def _llm_for(model: str, attempt_id: int) -> ChatModel:
    """自训模型有多个副本时按 attempt 序号轮流分到各张卡上；网关的模型只有一份，固定用 0。

    先换算成“第几个副本”再查缓存：直接拿 attempt_id 当缓存键，每道题都会新建一个客户端
    （连同它的连接池），而且永远不释放。
    """
    replicas = len(get_settings().local_models.get(model, [])) or 1
    return _llm(model, attempt_id % replicas)


@cache
def _live_redis() -> redis.Redis:
    """发实时片段用的 Redis 客户端：每个子进程一个（内部是连接池，第一次 publish 时才连）。"""
    return make_redis(get_settings().redis_url)


@cache
def _semaphore() -> ModelSemaphore:
    """跨进程模型并发信号量：每个子进程一个，复用上面的 Redis 连接池。"""
    settings = get_settings()
    return ModelSemaphore(
        _live_redis(),
        default_limit=settings.model_max_concurrency,
        overrides=settings.model_concurrency_overrides,
    )


# 理解题目的结果里 finalize 要用的两样：猜的答案格式、结论说明
# （例如“甲公司 · 2023 年营业收入（亿元）”）
Guess = tuple[str, str | None]

# 结论说明末尾括号里的单位，例如“（亿元）”“(元/股)”
LABEL_UNIT = re.compile(r"[（(]([^（）()]+)[）)]\s*$")


def _understand(engine: Engine, held: lease.Lease, llm: ChatModel) -> Guess:
    """理解题目并写库（在另一个线程里和 Harness 并行），返回猜的答案格式和结论说明。"""
    try:
        understood = understand(llm, held.task["question"])
    except SlotWaitCancelled:
        # 主线程已经失败退出，后台理解线程无需再等模型名额，直接收工
        return "text", None
    try:
        lease.save_understanding(engine, held, understood)
    except lease.LeaseLost:
        pass  # 执行权已被取代：标题不写了；主线程下一次提交步骤时也会发现并停止
    return understood.answer_format, understood.label


def _without_unit(answers: list[str], label: str | None) -> tuple[list[str], str] | None:
    """答案都是“数字 + 单位”、并且单位和结论说明末尾括号里的一字不差时，去掉单位；否则返回 None。

    例：说明“宁德时代 · 2025 年经营活动现金流量净额（亿元）”，
    答案 ["1,332.20亿元"] -> (["1,332.20"], "亿元")。
    单位不是查表认的，就用说明里写的那个：结论行显示的是“数字 + 说明”，单位相同才能去掉。
    答案“1.2万亿元”、说明“（亿元）”时不去——去了数就错了一万倍。
    """
    match = LABEL_UNIT.search(label or "")
    if match is None:
        return None
    unit = match.group(1).strip()
    if not all(a.strip().endswith(unit) for a in answers):
        return None
    return [a.strip().removesuffix(unit).strip() for a in answers], unit


def _tools_with_guessed_format(guess: Callable[[], Guess]) -> dict[str, Any]:
    """产品里的题没有给定格式：finalize 换成“按猜的格式试，对不上就按文本收下”，其余工具不变。

    猜的格式来自理解题目。第一次执行时理解题目在另一个线程里，guess() 等它的结果
    （平均 6 秒，Harness 到 finalize 通常已经过了一两分钟，几乎不用真的等）；重新生成时用库里存的。
    猜错时不能退回让模型改：主流程的模型看不到格式，只看到“没法按 date 规范化”，
    会去猜系统要什么、把对的答案改成别的形式（run 66 被退回 4 次，最后推出两个日期交上去）。
    所以对不上就按文本收下，结果里记下 answer_format_fallback（猜的是什么），页面按文本显示。

    按文本收下之前先试一次去掉单位：模型看不到格式，数值题常交“541.61亿元”，按 num 收不下，
    页面就没有大号结论（10-06 实测 3 道数值题里 2 道这样）。
    单位和结论说明里的一致才去（_without_unit），raw 仍记模型交的原文，unit_removed 记去掉了什么。
    """
    finalize, args_model = TOOLS["finalize"]

    def finalize_with_guess(ctx: Any, args: Any) -> dict[str, Any]:
        guessed, label = guess()
        ctx.state.task["answer_format"] = guessed
        try:
            return finalize(ctx, args)
        except ToolError as exc:
            if exc.code != "answer_format_invalid":
                raise  # 没搜索过、没引用（提醒）等别的前置条件照常退回
        bare = _without_unit(args.answers, label)
        if bare is not None:
            answers, unit = bare
            try:
                result = finalize(ctx, args.model_copy(update={"answers": answers}))
                return {**result, "raw": args.answers, "unit_removed": unit}
            except ToolError:
                pass  # 去掉单位还是不像数（例如“约541亿元”）：按文本收下
        ctx.state.task["answer_format"] = "text"
        return {**finalize(ctx, args), "answer_format_fallback": guessed}

    return {**TOOLS, "finalize": (finalize_with_guess, args_model)}


def execute(engine: Engine, load: Callable[[], tuple[Corpus, HybridRetriever]],
            make_llm: Callable[[str], ChatModel], live_redis: redis.Redis, attempt_id: int,
            worker: str, *, semaphore: ModelSemaphore | None = None) -> None:
    """执行一个 attempt。拆成普通函数（而不是直接写在 Celery 任务里），测试可以直接调用。

    load 是“加载语料和检索器”的函数（测试里传一个直接返回小语料的函数）。
    先 claim、再在续租的保护下调用它，顺序不能反（M1.6，D28）：
    加载第一次要约 2 秒，BM25 缓存丢了要重建约 100 秒。先加载的话，这段时间 PG 里
    看不出“有人收到了”，attempt 还是 pending，dispatcher 只能靠猜判断消息是不是丢了；
    子进程在这段时间死掉，attempt 就一直停在 pending。
    先 claim 之后，“消息发出”到“PG 里变成 running”只有几毫秒；加载多久都有租约保着，
    加载中死了由租约过期发现，加载出错是一次看得见的失败。
    """
    held = lease.claim(engine, attempt_id, worker)
    if held is None:
        log.info("attempt %s 已被领取或已结束，跳过（重复投递）", attempt_id)
        return

    # 引用编号按这次执行里的步骤顺序累计（citations.py）：
    # 接管续跑时先回放库里已落定的步骤，保证接管前后的 [1] [2] 连续且重复引用同一段原文不重编
    numbers = CitationNumbers()
    for prior in held.prior_steps:
        numbers.number(prior.tool_name, prior.result)
    publish = DeltaPublisher(live_redis, held.run_id, held.attempt_id, held.epoch)
    stop_waiting = threading.Event()
    keeper = lease.LeaseKeeper(engine, held, on_lost=stop_waiting.set)

    raw_llm = make_llm(held.model)
    llm: ChatModel = (
        GovernedChatModel(
            raw_llm,
            held.model,
            semaphore,
            stop_event=stop_waiting,
            lease_lost=keeper.lost,
            verify_lease=lambda: lease.renew(engine, held),
            on_waiting=lambda waiting: publish(0, "waiting", "1" if waiting else ""),
        )
        if semaphore is not None
        else raw_llm
    )
    # 退出 with 时先等理解题目的线程结束，再停止续租：那个线程写库也要校验租约
    with keeper, ThreadPoolExecutor(max_workers=1) as pool:
        tools = TOOLS
        understood = None
        # 第一次执行才理解题目；重新生成时标题已经有了，不再调用
        if held.needs_understanding:
            understood = pool.submit(_understand, engine, held, llm)
        # 提交时没给答案格式（产品里的题）才按猜的格式“软校验”；评测回放带着格式，finalize 严格校验
        if held.task["answer_format"] is None:
            stored: Guess = (held.guessed_format or "text", held.answer_label)
            tools = _tools_with_guessed_format(understood.result if understood else lambda: stored)
        try:
            # 理解题目不用语料，已经在另一个线程里和加载同时进行。
            # 加载出错（语料路径不对等）和模型报错一样走下面的 except：这次执行判失败
            corpus, retriever = load()
            trace = run_episode(
                held.task,
                llm,
                build_registry(held.task, corpus, retriever, tools),
                checkpoint=held.checkpoint,
                prior_steps=held.prior_steps,
                # 走流式调用：思考片段一到就 publish 到 Redis，前端逐字显示（live.py）；
                # 流式下“60 秒收不到数据就放弃”也才能对每一块生效
                on_delta=publish,
                on_step=lambda step: lease.commit_step(
                    engine, held, step, numbers.number(step.tool_name, step.result)
                ),
                should_stop=keeper.check_stop,
            )
            written = None
            # 交了答案或放弃作答才写回答；触发停止条件（violation）时没有可写的结论
            if trace.final is not None:
                # 取最后一步的 step_no + 1（而不是 len(steps)），避免前面有协议修复空洞时撞号
                turn = (trace.steps[-1].turn + 1) if trace.steps else 0
                written = compose(
                    llm,
                    held.task["question"],
                    trace.final,
                    trace.steps,
                    on_text=lambda text: publish(turn, "answer", text),
                )
            if understood is not None:
                understood.result()  # 让 run_understood 事件排在 attempt_finished 前面
        except lease.LeaseLost:
            # 执行权已被取代：什么都不再写，直接退出
            log.warning("attempt %s 执行权已被取代，停止执行", attempt_id)
            return
        except Exception as exc:
            # 先按亮取消开关阻止后台理解线程继续抢牌发请求，再写失败状态（M4 加自动重试）
            stop_waiting.set()
            log.exception("attempt %s 执行失败", attempt_id)
            try:
                lease.fail(engine, held, describe_error(exc))
            except lease.LeaseLost:
                log.warning("attempt %s 写失败结果时执行权已被取代", attempt_id)
            return
        finally:
            # 无论正常跑完还是中途抛错跳出，离开前叫醒可能仍在排队等名额的后台理解线程
            stop_waiting.set()
        try:
            lease.finish(engine, held, trace.final, trace.violation, written)
        except lease.LeaseLost:
            log.warning("attempt %s 写完成结果时执行权已被取代", attempt_id)
            return
    log.info("attempt %s 完成：%s", attempt_id, trace.violation or trace.final)


@celery_app.task(name="margin.execute_attempt")
def execute_attempt(attempt_id: int) -> None:
    execute(get_engine(), _components, lambda model: _llm_for(model, attempt_id),
            _live_redis(), attempt_id, worker_id(), semaphore=_semaphore())
