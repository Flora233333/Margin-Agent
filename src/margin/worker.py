"""后台 worker：从 RabbitMQ 队列收到 attempt_id，领取执行权，运行 LangGraph 图，每一步写进数据库。

启动（Linux / 容器里；Celery 的多进程模式不支持 Windows）：
    celery -A margin.worker worker --concurrency 8 --loglevel INFO
--concurrency 8 = 8 个子进程，每个同一时间只执行一个任务。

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
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache, partial
from typing import Any

import redis
from celery import Celery
from sqlalchemy import Engine

from . import lease
from .assembly import build_llm, build_retriever, harness_version_of
from .budget import Budget
from .citations import CitationNumbers
from .conversation import finished_context, load_history, research_context
from .db import get_engine
from .graph.build import run_qa
from .graph.nodes import EpisodeNodes
from .graph.saver import FencedSaver
from .harness import TOOLS, Step, build_registry
from .harness.prompt import HarnessVersion
from .harness.tools.args import FinalizeArgs
from .harness.tools.base import ToolError, ToolFn, ToolRegistry
from .harness.tools.remind import with_reminders
from .live import DeltaPublisher, make_redis
from .llm import (
    ChatModel,
    LLMCallAborted,
    LLMCallRecord,
    LLMResponse,
    OnDelta,
    build_llm_call_record,
    call_abort,
    current_llm_call_observation,
    describe_error,
    is_retryable_for_attempt,
    llm_call_scope,
    observe_llm_call,
)
from .research.graph import run_research
from .research.nodes import ResearchNodes, SubAgentModel
from .retrieval import Corpus, HybridRetriever
from .retrieval.uploads import load_uploads, with_uploads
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
    # 在管理界面里看：8 个子进程，这个 worker 的通道上预取数是 8
    worker_prefetch_multiplier=1,
    # 和 RabbitMQ 断线重连时，不要临时调低预取数（M1.6 实验 V8 发现）。
    # Celery 5.6.3 默认会按“还在执行的任务数”把预取数调低（4 → 3），说好执行完再调回来，
    # 但调回时只改了自己记的数，没有通知 RabbitMQ：日志写“已恢复到 4”，RabbitMQ 一直按 3 给消息，
    # 直到 worker 重启。dispatcher 按 4 个空位发（有空位才发），多出的那条就在 RabbitMQ 里排队，
    # 重发也因为“就绪数不为 0”暂停。不调低也不会多拿：发多少条由 dispatcher 按空位决定；
    # 重连后回到队列的“正在执行的任务”的消息，claim 会在几毫秒内跳过
    worker_enable_prefetch_count_reduction=False,
    # 硬时限：一个任务超过 45 分钟，Celery 直接杀掉这个子进程（只防整个进程冻住）。
    # 正常的超时由租约线程管（普通问答 20 分钟、深度调研 40 分钟），所以这里要比 40 分钟长。
    # 被杀后库里的 attempt 还是 running，但没人续租了，租约过期后由巡检判为失败
    task_time_limit=45 * 60,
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


def _understand(
    engine: Engine, held: lease.Lease, llm: ChatModel, keeper: lease.LeaseKeeper
) -> Guess:
    """理解题目并写库（在另一个线程里和 Harness 并行），返回猜的答案格式和结论说明。"""
    try:
        # ContextVar 必须在发起调用的后台线程内部设置（pool.submit 不自动继承动态作用域）
        with llm_call_scope("understand"):
            understood = understand(llm, held.task["question"])
    except (SlotWaitCancelled, lease.LeaseLost, lease.AttemptDeadlineExceeded, LLMCallAborted):
        # 主线程已经退出、租约已丢或整次执行已到截止时间：后台理解线程无需继续，立即收工
        return "text", None
    if keeper.stopped_renewing.is_set():
        # 监督者已举旗停租，不能再调 save_understanding 把租约往后顺延 90 秒推迟接管
        return understood.answer_format, understood.label
    try:
        lease.save_understanding(engine, held, understood)
    except lease.LeaseLost:
        pass  # 执行权已被取代：标题不写了；主线程下一次提交步骤时也会发现并停止
    return understood.answer_format, understood.label


def _wait_understood(understood: Future[Guess], keeper: lease.LeaseKeeper) -> Guess:
    """等待后台理解题目的结果；一旦监督者发出停止信号（取消/失权/到截止时间），立即中断等待。

    先用 wait() 判断 Future 是否已完成，再在异常捕获外单独调 result()：
    避免后台任务自身抛出内建 TimeoutError 时被误当成“0.05s 还没等完”而在循环里高速空转占满 CPU。
    """
    while True:
        keeper.check_stop()
        done, _ = wait((understood,), timeout=0.05)
        if done:
            return understood.result()


class _SupervisedLLM:
    """包在底层客户端外面、并发信号量里面：
    1. 拿到 Redis 名额真正发起 HTTP 调用时，才给主线程登记单次 LLM 预算（排队时间不计入）；
    2. 给主线程和后台理解线程都挂上 call_abort，失权或取消时静默连接也能在 0.5 秒内本线程安全断开。
    """

    def __init__(
        self,
        inner: ChatModel,
        model: str,
        keeper: lease.LeaseKeeper,
        stop_event: threading.Event,
        *,
        verify_before_call: bool = False,
        on_call: Callable[[LLMCallRecord], None] | None = None,
    ) -> None:
        self.inner = inner
        self.model = model
        self.keeper = keeper
        self.stop_event = stop_event
        self.verify_before_call = verify_before_call
        self.on_call = on_call

    def _check_before_call(self) -> None:
        self.keeper.check_stop()
        if self.verify_before_call and not self.keeper.verify_lease():
            raise lease.LeaseLost

    def _should_abort(self) -> bool:
        self.keeper.check_stop()
        return self.stop_event.is_set()

    def _invoke(self, call_fn: Callable[[], LLMResponse]) -> LLMResponse:
        outer_obs = current_llm_call_observation()
        if outer_obs is not None:
            outer_obs.dispatched = False
        self._check_before_call()
        # 有 GovernedChatModel 时由外层退牌后统一记账；未配信号量（如单测调 execute）才在这里记
        if self.on_call is None:
            with self.keeper.phase("llm", lease.LLM_BUDGET_SECONDS), call_abort(self._should_abort):
                if outer_obs is not None:
                    outer_obs.dispatched = True
                return call_fn()
        record: LLMCallRecord | None = None
        started_at = datetime.now(UTC)
        http_started = time.monotonic()
        try:
            with (
                self.keeper.phase("llm", lease.LLM_BUDGET_SECONDS),
                call_abort(self._should_abort),
                observe_llm_call() as obs,
            ):
                obs.dispatched = True
                try:
                    resp = call_fn()
                except Exception as exc:
                    duration_ms = max(0, int((time.monotonic() - http_started) * 1000))
                    if obs.dispatched is not False:
                        record = build_llm_call_record(
                            model=self.model,
                            started_at=started_at,
                            wait_ms=0,
                            duration_ms=duration_ms,
                            obs=obs,
                            error=exc,
                        )
                    raise
                duration_ms = max(0, int((time.monotonic() - http_started) * 1000))
                record = build_llm_call_record(
                    model=self.model,
                    started_at=started_at,
                    wait_ms=0,
                    duration_ms=duration_ms,
                    obs=obs,
                    response=resp,
                )
                return resp
        finally:
            if record is not None:
                try:
                    self.on_call(record)
                except Exception:
                    log.warning(
                        "写入模型 %s 调用账本失败，跳过本次记账", self.model, exc_info=True
                    )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        tool_choice: str,
        on_delta: OnDelta | None = None,
    ) -> LLMResponse:
        return self._invoke(
            lambda: self.inner.chat(messages, tools, max_tokens, tool_choice, on_delta=on_delta)
        )

    def complete(
        self, messages: list[dict[str, Any]], max_tokens: int, on_delta: OnDelta | None = None
    ) -> LLMResponse:
        return self._invoke(
            lambda: self.inner.complete(messages, max_tokens, on_delta=on_delta)
        )


class _SupervisedRegistry(ToolRegistry):
    """给每个工具执行套上监督者阶段预算（检索 35s 硬兜底，其余工具 60s）与 HTTP 可中断开关。"""

    def __init__(self, base: ToolRegistry, keeper: lease.LeaseKeeper) -> None:
        super().__init__(base.ctx, base.tools)
        self.keeper = keeper

    def execute(self, name: str, raw_args: str) -> dict[str, Any]:
        budget = (
            lease.SEARCH_BUDGET_SECONDS
            if name in ("search_docs", "search_in_document")
            else lease.TOOL_BUDGET_SECONDS
        )
        with self.keeper.phase(f"tool:{name}", budget), call_abort(self.keeper.check_stop):
            return super().execute(name, raw_args)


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


def _finalize_with_guessed_format(finalize: ToolFn, guess: Callable[[], Guess]) -> ToolFn:
    """产品里的题没有给定格式：finalize 换成“按猜的格式试，对不上就按文本收下”。

    猜的格式来自理解题目。第一次执行时理解题目在另一个线程里，guess() 等它的结果
    （平均 6 秒，Harness 到 finalize 通常已经过了一两分钟，几乎不用真的等）；重新生成时用库里存的。
    猜错时不能退回让模型改：主流程的模型看不到格式，只看到“没法按 date 规范化”，
    会去猜系统要什么、把对的答案改成别的形式（run 66 被退回 4 次，最后推出两个日期交上去）。
    所以对不上就按文本收下，结果里记下 answer_format_fallback（猜的是什么），页面按文本显示。

    按文本收下之前先试一次去掉单位：模型看不到格式，数值题常交“541.61亿元”，按 num 收不下，
    页面就没有大号结论（10-06 实测 3 道数值题里 2 道这样）。
    单位和结论说明里的一致才去（_without_unit），raw 仍记模型交的原文，unit_removed 记去掉了什么。
    """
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

    return finalize_with_guess


def _tools_with(finalize: ToolFn) -> dict[str, Any]:
    """换掉 finalize 的实现，其余工具和所有工具说明不变。"""
    return {**TOOLS, "finalize": (finalize, FinalizeArgs)}


def _only(
    engine: Engine, owner_id: int, corpus: Corpus, retriever: HybridRetriever,
    document_ids: list[int],
) -> tuple[Corpus, HybridRetriever]:
    """只查用户选的这些文档。不在公共语料里的，就是他上传的文件。"""
    keys = [key for key, id_ in corpus.document_ids.items() if id_ in document_ids]
    others = set(document_ids) - {corpus.document_ids[key] for key in keys}
    if not others:
        return corpus, retriever.scoped(keys)
    return with_uploads(retriever, keys, load_uploads(engine, owner_id, sorted(others)))


def _citation_no(nodes: EpisodeNodes, step: Step) -> int | None:
    """这一步的引用编号：从第一步数起（citations.py）。

    每次重新数，不留一个一直累加的计数器：接管后重做同一步时，累加的计数器会把它当成重复引用，不给编号。
    """
    numbers = CitationNumbers()
    number = None
    for earlier in nodes.ordered_steps():
        if earlier.step_no <= step.step_no:
            number = numbers.number(earlier.tool_name, earlier.result)
    return number


@dataclass
class _Attempt:
    """正在执行的这一次：执行权、停止信号，和发模型请求要用的东西。"""

    engine: Engine
    held: lease.Lease
    keeper: lease.LeaseKeeper
    stop_waiting: threading.Event  # 举起后，正在排队等名额、读流的线程都会停
    make_llm: Callable[[str], ChatModel]
    semaphore: ModelSemaphore | None
    publish: DeltaPublisher
    budget: Budget | None = None  # 只有深度调研有

    def model(self, name: str, *, notify_waiting: bool = False) -> ChatModel:
        """包好的模型客户端：等名额、检查执行权、超时中断、记账。

        notify_waiting：排队等名额时告诉页面。深度调研有几个线程同时在等，不通知。
        """
        def record_call(call: LLMCallRecord) -> None:
            lease.record_llm_call(self.engine, self.held, call)

        def on_waiting(waiting: bool) -> None:
            self.publish(0, "waiting", "1" if waiting else "")

        supervised = _SupervisedLLM(
            self.make_llm(name), name, self.keeper, self.stop_waiting,
            verify_before_call=(self.semaphore is None),
            on_call=(record_call if self.semaphore is None else None),
        )
        if self.semaphore is None:
            return supervised
        return GovernedChatModel(
            supervised, name, self.semaphore,
            stop_event=self.stop_waiting,
            lease_lost=self.keeper.lost,
            check_stop=self.keeper.check_stop,
            verify_lease=self.keeper.verify_lease,
            on_waiting=on_waiting if notify_waiting else None,
            on_call=record_call,
            budget=self.budget,
        )

    def load(self, load: Callable[[], tuple[Corpus, HybridRetriever]]
             ) -> tuple[Corpus, HybridRetriever]:
        with self.keeper.phase("load", lease.LOAD_BUDGET_SECONDS):
            corpus, retriever = load()
            if self.held.document_ids is not None:
                return _only(self.engine, self.held.owner_id, corpus, retriever,
                             self.held.document_ids)
        return corpus, retriever

    def save_step(self, corpus: Corpus, step: Step, citation_no: int | None = None) -> None:
        if step.tool_name == "cite" and step.result["ok"]:
            # 只写库、发给前端（点引用翻到原页），不进模型的上下文
            data = step.result["data"]
            source = corpus.source_of(data["doc_id"], data["block_id"])
            step.result = {**step.result, "source": source}
        with self.keeper.phase("db", lease.FINISH_BUDGET_SECONDS):
            lease.commit_step(self.engine, self.held, step, citation_no)

    def finish(self, state: Mapping[str, Any], context: dict[str, Any] | None) -> None:
        with self.keeper.phase("finish", lease.FINISH_BUDGET_SECONDS):
            lease.finish(self.engine, self.held, state["final"], state.get("violation"),
                         state["written"], context=context)


def _answer(
    job: _Attempt,
    load: Callable[[], tuple[Corpus, HybridRetriever]],
    harness_version: HarnessVersion,
    pool: ThreadPoolExecutor,
) -> None:
    """普通问答。"""
    held, keeper = job.held, job.keeper
    llm = job.model(held.model, notify_waiting=True)
    # 第一次执行才理解题目；重新生成或已理解过的接管直接复用库里的标题
    understood = (pool.submit(_understand, job.engine, held, llm, keeper)
                  if held.needs_understanding else None)
    tools = TOOLS
    # 提交时没给答案格式（产品里的题）才按猜的格式软校验；评测回放带着格式，严格校验、也不提醒
    if held.task["answer_format"] is None:
        stored: Guess = (held.guessed_format or "text", held.answer_label)

        def wait_guess() -> Guess:
            if understood is None:
                return stored
            # 等待后台理解（可能排队等名额）期间暂停工具 60s 计时，防正常排队被误判卡死
            with keeper.suspend_phase():
                return _wait_understood(understood, keeper)

        finalize = TOOLS["finalize"][0]
        if harness_version != "multi_tool":  # 自训模型会查错公司、漏引用，交卷前检查一次
            finalize = with_reminders(finalize)
        tools = _tools_with(_finalize_with_guessed_format(finalize, wait_guess))
    corpus, retriever = job.load(load)
    history = load_history(job.engine, held.run_id, corpus.fingerprint)
    nodes = EpisodeNodes(
        held.task,
        llm,
        _SupervisedRegistry(build_registry(held.task, corpus, retriever, tools), keeper),
        harness_version,
        history,
        # 走流式调用：思考片段一到就 publish 到 Redis，前端逐字显示（live.py）；
        # 流式下“60 秒收不到数据就放弃”也才能对每一块生效
        on_delta=job.publish,
        on_step=lambda step: job.save_step(corpus, step, _citation_no(nodes, step)),
        should_stop=keeper.check_stop,
        steps={step.step_no: step for step in held.prior_steps},
    )
    # 有断点就从断点接着跑；写回答也在图里（graph/build.py）
    state = run_qa(nodes, FencedSaver(job.engine, held), str(held.attempt_id))
    if understood is not None:
        # 让 run_understood 事件排在 attempt_finished 前面；取消/失权时不再死等
        _wait_understood(understood, keeper)
    context = None
    if state["harness_version"] == "multi_tool":  # 自训模型只训练过单个问题，不支持追问
        context = finished_context(history, state, 1 + len(history.messages()))
    job.finish(state, context)


def _research(
    job: _Attempt,
    load: Callable[[], tuple[Corpus, HybridRetriever]],
    sub_model: str | None,
    review_model: str | None,
    sub_version: HarnessVersion,
) -> bool:
    """深度调研。停下来等用户确认清单时返回 False。"""
    engine, held, keeper = job.engine, job.held, job.keeper
    main_llm = job.model(held.model)
    corpus, retriever = job.load(load)

    def make_registry(task: dict[str, Any]) -> ToolRegistry:
        tools = _tools_with(with_reminders(TOOLS["finalize"][0]))
        return _SupervisedRegistry(build_registry(task, corpus, retriever, tools), keeper)

    failures: list[Exception] = []

    def on_failure(exc: Exception) -> None:
        """一个子 Agent 出了严重错误：现在就让另外两个停下，不等它们把手上的做完。"""
        failures.append(exc)
        if keeper.stop_reason is None and is_retryable_for_attempt(exc):
            keeper.hand_over("llm_unavailable")  # 模型接口暂时不通：换别人从断点接着做，不重来
        job.stop_waiting.set()

    def should_stop() -> bool:
        keeper.check_stop()
        return job.stop_waiting.is_set()

    def on_text(text: str) -> None:
        job.publish(0, "answer", text)

    nodes = ResearchNodes(
        question=held.task["question"],
        main_llm=main_llm,
        sub_llm=SubAgentModel(job.model(sub_model) if sub_model else None, main_llm),
        review_llm=job.model(review_model) if review_model else main_llm,
        corpus=corpus,
        retriever=retriever,
        make_registry=make_registry,
        harness_version=sub_version,
        read_checklist=partial(lease.read_checklist, engine, held),
        propose=partial(lease.propose_checklist, engine, held),
        save_step=partial(job.save_step, corpus),
        emit=partial(lease.save_progress, engine, held),
        on_failure=on_failure,
        on_text=on_text,
        should_stop=should_stop,
        prior_steps={(step.item_no, step.step_no): step for step in held.prior_steps},
    )
    confirmed = "confirmed" in (nodes.read_checklist() or {})
    try:
        state = run_research(nodes, FencedSaver(engine, held), str(held.attempt_id),
                             confirmed=confirmed)
    except Exception as exc:
        on_failure(exc)
        if failures[0] is not exc:
            raise failures[0] from exc  # 报最先出的错；后面几个是被叫停的
        raise
    if state is None:
        lease.wait_for_user(engine, held)
        return False
    job.finish(state, research_context(held.task["question"], state))
    return True


def execute(
    engine: Engine,
    load: Callable[[], tuple[Corpus, HybridRetriever]],
    make_llm: Callable[[str], ChatModel],
    live_redis: redis.Redis,
    attempt_id: int,
    worker: str,
    *,
    semaphore: ModelSemaphore | None = None,
    on_stuck_kill: Callable[[], None] | None = None,
    harness_version_of: Callable[[str], HarnessVersion] = lambda _model: "rc6c",
    research_sub_model: str | None = None,
    research_review_model: str | None = None,
) -> None:
    """执行一个 attempt。拆成普通函数（而不是直接写在 Celery 任务里），测试可以直接调用。

    load 是“加载语料和检索器”的函数（测试里传一个直接返回小语料的函数）。
    先 claim、再在续租的保护下调用它，顺序不能反（M1.6，D28）：
    加载第一次要约 2 秒，BM25 缓存丢了要重建约 100 秒。先加载的话，这段时间 PG 里
    看不出“有人收到了”，attempt 还是 pending，dispatcher 只能靠猜判断消息是不是丢了；
    子进程在这段时间死掉，attempt 就一直停在 pending。
    先 claim 之后，“消息发出”到“PG 里变成 running”只有几毫秒；加载多久都有租约保着，
    加载中死了由租约过期发现，加载出错是一次看得见的失败。

    research_sub_model：深度调研的子 Agent 用哪个模型查资料；空 = 用主模型。
    research_review_model：审核初稿用哪个模型；空 = 用主模型，另开一次对话。
    """
    held = lease.claim(engine, attempt_id, worker)
    if held is None:
        log.info("attempt %s 已被领取或已结束，跳过（重复投递）", attempt_id)
        return

    stop_waiting = threading.Event()
    keeper = lease.LeaseKeeper(
        engine,
        held,
        live_redis=live_redis,
        on_lost=stop_waiting.set,
        on_stuck_kill=on_stuck_kill,
    )
    job = _Attempt(
        engine, held, keeper, stop_waiting, make_llm, semaphore,
        DeltaPublisher(live_redis, held.run_id, held.attempt_id, held.epoch),
        Budget(engine, held) if held.kind == "research" else None,
    )

    # 退出 with 时先等理解题目的线程结束，再停止续租：那个线程写库也要校验租约
    with keeper, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            if held.kind == "research":
                # 改用主模型查资料时，也守自训模型的规则：一轮一个工具
                sub_version = (harness_version_of(research_sub_model) if research_sub_model
                               else "rc6c")
                if not _research(job, load, research_sub_model, research_review_model,
                                 sub_version):
                    log.info("attempt %s 列好了清单，等用户确认", attempt_id)
                    return
            else:
                _answer(job, load, harness_version_of(held.model), pool)
        except lease.LeaseLost:
            # 执行权已被取代或单阶段卡死停租等待接管：什么都不再写，直接退出
            log.warning("attempt %s 执行权已交出或失效，停止执行", attempt_id)
            return
        except Exception as exc:
            # 若抛异常时监督者已判定失权或单阶段超时停租，直接退出留给接管，不调 fail 判失败；
            # 若已到截止时间，则统一按 deadline_exceeded 落库失败。
            stop_waiting.set()
            if keeper.stop_reason not in (None, "deadline_exceeded"):
                log.warning(
                    "attempt %s 已停租（%s），跳过失败写库留待接管", attempt_id, keeper.stop_reason
                )
                return
            error = (
                "deadline_exceeded"
                if keeper.stop_reason == "deadline_exceeded"
                else describe_error(exc)
            )
            retry_model: str | None = None
            if (
                keeper.stop_reason is None
                and held.trigger in ("submit", "regenerate")
                and is_retryable_for_attempt(exc)
            ):
                retry_model = held.model  # 不换模型：一个对话从头到尾用同一个
            log.exception("attempt %s 执行失败", attempt_id)
            try:
                with keeper.phase("db", lease.FINISH_BUDGET_SECONDS, allow_after_stop=True):
                    retried = lease.fail(
                        engine,
                        held,
                        error,
                        retry_model=retry_model,
                    )
                if retried:
                    log.warning(
                        "attempt %s 遇上游模型临时故障（%s），已自动新建重试执行（模型=%s）",
                        attempt_id,
                        error,
                        retry_model,
                    )
            except lease.LeaseLost:
                log.warning("attempt %s 写失败结果时执行权已被取代", attempt_id)
            return
        finally:
            # 无论正常跑完还是中途抛错跳出，离开前叫醒可能仍在排队或读流的后台理解线程
            stop_waiting.set()
    # 最终结果已经写进库，断点没用了。在这之前崩溃的话，由 dispatcher 定时清理
    FencedSaver(engine, held).delete_thread(str(attempt_id))
    log.info("attempt %s 完成", attempt_id)


@celery_app.task(name="margin.execute_attempt")
def execute_attempt(attempt_id: int) -> None:
    settings = get_settings()
    execute(
        get_engine(),
        _components,
        lambda model: _llm_for(model, attempt_id),
        _live_redis(),
        attempt_id,
        worker_id(),
        semaphore=_semaphore(),
        harness_version_of=partial(harness_version_of, settings),
        research_sub_model=settings.research_sub_model,
        research_review_model=settings.research_review_model,
    )
