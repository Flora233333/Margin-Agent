"""worker 执行、dispatcher 投递与唤醒的集成测试（真实 PostgreSQL；FakeLLM；不连 RabbitMQ）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

import contextlib
import dataclasses
import json
import secrets
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fakes import FakeLLM, call, say
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from margin import compose, lease, live, runs
from margin import semaphore as semaphore_mod
from margin import worker as worker_mod
from margin.dispatcher import (
    TICK_SECONDS,
    dispatch_once,
    listen,
    make_publisher,
    wait_for_notify,
)
from margin.harness.turn import Step
from margin.live import make_redis
from margin.llm import LLMTimeout, OpenAICompatibleClient
from margin.models import Attempt, Document, LLMCall, Outbox, Run
from margin.semaphore import ModelSemaphore, SlotWaitTimeout
from margin.worker import execute

pytestmark = pytest.mark.integration

OWNER = 1
CAPACITY = 4  # 投递时的总位子数：1 个 worker × 4 个子进程


def submit(db, key="k1", answer_format="num", require_citation=False):
    """require_citation 默认关：多数测试的假模型不引用，和引用提醒无关。"""
    return runs.create_run(db, OWNER, key, "甲公司2023年营业收入是多少亿元？", None,
                           answer_format, "DeepSeek", require_citation=require_citation)[0]


UNDERSTOOD = ('{"title": "甲公司 2023 年营业收入", "label": "甲公司 · 2023 年营业收入（亿元）", '
              '"answer_format": "num"}')


@pytest.fixture
def load(corpus, retriever):
    """worker 加载语料和检索器的函数：测试里直接返回 conftest 的小语料。"""
    return lambda: (corpus, retriever)


def gateway_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://gateway/v1/chat/completions")
    return httpx.HTTPStatusError(str(status), request=request,
                                 response=httpx.Response(status, request=request))


class BrokenGateway:
    """第一轮正常，第二轮网关返回 502。"""

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools, max_tokens, tool_choice, on_delta=None):
        self.calls += 1
        if self.calls == 1:
            return call("search_docs", query="甲公司 营业收入")
        raise gateway_error(502)


def test_worker_runs_attempt_and_persists_every_step(db, load, live_redis):
    """提交 -> worker 执行 -> 每一步和最终答案都在库里，刷新页面能看到完整过程。"""
    run_id = submit(db)
    llm = FakeLLM([
        call("search_docs", reasoning="先找年报", query="甲公司 2023 营业收入"),
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
        call("finalize", answers=["120.5"]),
    ])

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    attempt = detail["attempts"][0]
    assert (detail["status"], attempt["status"], attempt["violation"]) == (
        "completed", "completed", None)
    assert attempt["final"]["submitted"] == ["120.50"]
    assert [s["tool_name"] for s in attempt["steps"]] == [
        "search_docs", "read_section", "finalize"]
    assert attempt["steps"][0]["reasoning"] == "先找年报"


def add_public_document(session, doc_key) -> int:
    document = Document(doc_key=doc_key, title=doc_key, scope="public", status="ready",
                        is_active=True)
    session.add(document)
    session.flush()
    return document.id


def test_step_events_carry_citation_numbers(db, load, live_redis):
    """引用编号由 worker 随 step 事件下发。

    前端来源卡片和以后的撰写回答都按这个编号，不再各算各的。
    """
    run_id = submit(db)
    quote = {"doc_id": "jia_2023", "block_id": "jia_2023_b0001"}
    llm = FakeLLM([
        call("search_docs", query="甲公司 2023 营业收入"),
        call("read_section", **quote),
        call("cite", quote="实现营业收入120.5亿元", **quote),
        call("cite", quote="实现营业收入120.5亿元", **quote),  # 重复引用同一处
        call("cite", quote="同比增长12.4%", **quote),
        call("finalize", answers=["120.5"]),
    ])

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    events, _ = runs.events_after(db, OWNER, run_id, 0)
    steps = [e.payload for e in events if e.type == "step"]
    assert [(s["tool_name"], s["citation_no"]) for s in steps] == [
        ("search_docs", None), ("read_section", None),
        ("cite", 1), ("cite", None), ("cite", 2), ("finalize", None)]
    # 出处（哪份文件、哪几页）发给前端，但不进模型的上下文
    assert steps[2]["result"]["source"] == {
        "document_id": None, "name": None, "regions": None}
    tool_messages = [m["content"] for m in llm.requests[3]["messages"] if m["role"] == "tool"]
    assert "source" not in json.loads(tool_messages[-1])


def test_chosen_documents_limit_the_search_and_a_replaced_one_stops_the_run(
    db, corpus, retriever, live_redis
):
    """提交时选了文档：只能搜到这一份。选的那份后来换了新版：停下来说明，不能悄悄改成查全库。"""
    with Session(db) as session, session.begin():
        ids = {key: add_public_document(session, key) for key in ("jia_2022", "jia_2023")}
    for n, key in enumerate(("k1", "k2"), 1):
        runs.create_run(db, OWNER, key, "营业收入是多少？", None, "text", "DeepSeek",
                        document_ids=[ids["jia_2022"]], require_citation=False)
        loaded = ids if n == 1 else {"jia_2023": ids["jia_2023"]}
        execute(db, lambda known=loaded: (dataclasses.replace(corpus, document_ids=known),
                                          retriever),
                lambda _m: FakeLLM([call("search_docs", query="甲公司 营业收入"),
                                    call("finalize", answers=["107.2"])]),
                live_redis, n, "worker-a")
    searched, stopped = (runs.get_run(db, OWNER, n)["attempts"][0] for n in (1, 2))
    results = searched["steps"][0]["result"]["data"]["results"]
    assert [row["doc_id"] for row in results] == ["jia_2022"]
    assert (stopped["status"], stopped["error"]) == ("failed", "documents_gone")


def test_answer_format_comes_from_understanding_when_not_submitted(db, load,
                                                                  live_redis):
    """产品里提交不带答案格式：理解题目判断为 num，finalize 按 num 规范化（120.5 -> 120.50）；
    标题写进库，run_understood 事件排在 attempt_finished 前面（刷新页面先看到标题）。"""
    run_id = submit(db, answer_format=None)
    llm = FakeLLM([call("search_docs", query="甲公司 2023 营业收入"),
                   call("finalize", answers=["120.5"])], understand=UNDERSTOOD)

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    assert detail["attempts"][0]["final"]["submitted"] == ["120.50"]
    assert (detail["title"], detail["guessed_format"]) == ("甲公司 2023 年营业收入", "num")
    assert detail["answer_format"] is None  # 猜的格式不写进“给定的格式”，见迁移 0006
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    types = [e.type for e in events]
    assert types.index("run_understood") < types.index("attempt_finished")


def test_answer_not_matching_guessed_format_is_accepted_as_text(db, load, live_redis):
    """理解题目把“有什么时间要求”猜成了日期，模型交的是规定原文：按文本收下，不退回。
    退回的话模型看不到格式，只能猜系统要什么，会把对的答案改成编出来的日期（run 66）。
    重新生成时用库里存的猜测，同样不硬卡。"""
    run_id = submit(db, answer_format=None)
    reply = "自施行之日起6个月内完成较高风险客户，2年内完成全部存量客户"
    guessed_date = '{"title": "存量客户识别时限", "answer_format": "date"}'
    first = FakeLLM([call("search_docs", query="存量客户 受益所有人 时间"),
                     call("finalize", answers=[reply])], understand=guessed_date)
    execute(db, load, lambda model: first, live_redis, 1, "worker-a")
    runs.regenerate(db, OWNER, run_id)
    second = FakeLLM([call("search_docs", query="存量客户 受益所有人 时间"),
                      call("finalize", answers=[reply])])
    execute(db, load, lambda model: second, live_redis, 2, "worker-a")

    for attempt in runs.get_run(db, OWNER, run_id)["attempts"]:
        assert [s["tool_name"] for s in attempt["steps"]] == ["search_docs", "finalize"]
        assert attempt["final"]["raw"] == [reply]  # 一次就收下（文本规范化会把全角逗号换成半角）
        assert attempt["final"]["answer_format_fallback"] == "date"


def test_number_with_the_labelled_unit_is_accepted_as_number(db, load, live_redis):
    """模型看不到格式，数值题常带着单位交（“120.5亿元”）：单位和结论说明“（亿元）”一致，去掉单位按数值收，
    页面才有大号结论。单位对不上（“0.012万亿元”）不能去——去了数就错了，按文本收下。
    重新生成时说明从库里取，规则相同。"""
    run_id = submit(db, answer_format=None)
    first = FakeLLM([call("search_docs", query="甲公司 营业收入"),
                     call("finalize", answers=["120.5 亿元"])], understand=UNDERSTOOD)
    execute(db, load, lambda model: first, live_redis, 1, "worker-a")
    runs.regenerate(db, OWNER, run_id)
    second = FakeLLM([call("search_docs", query="甲公司 营业收入"),
                      call("finalize", answers=["0.012万亿元"])])
    execute(db, load, lambda model: second, live_redis, 2, "worker-a")

    first_final, second_final = [a["final"] for a in runs.get_run(db, OWNER, run_id)["attempts"]]
    assert (first_final["submitted"], first_final["raw"], first_final["unit_removed"]) == (
        ["120.50"], ["120.5 亿元"], "亿元")
    assert (second_final["submitted"], second_final["answer_format_fallback"]) == (
        ["0.012万亿元"], "num")


def test_failed_understanding_does_not_fail_the_run(db, load, live_redis):
    """理解题目时网关报错：这道题照常答完，标题退回问题原句的前 20 个字，格式按文本。"""
    run_id = submit(db, answer_format=None)
    llm = FakeLLM([call("search_docs", query="甲公司 2023 营业收入"),
                   call("finalize", answers=["120.5亿元"])], understand=TimeoutError())

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    assert (detail["status"], detail["guessed_format"]) == ("completed", "text")
    assert detail["title"] == "甲公司2023年营业收入是多少亿元？"[:20]


def test_regenerate_does_not_understand_the_question_again(db, load, live_redis):
    """重新生成：标题和格式第一次已经有了，不再多花一次模型调用。"""
    run_id = submit(db, answer_format=None)
    first = FakeLLM([call("search_docs", query="甲公司 营业收入"),
                     call("finalize", answers=["120.5"])], understand=UNDERSTOOD)
    execute(db, load, lambda model: first, live_redis, 1, "worker-a")
    runs.regenerate(db, OWNER, run_id)
    second = FakeLLM([call("search_docs", query="甲公司 营业收入"),
                      call("finalize", answers=["120.5"])])

    execute(db, load, lambda model: second, live_redis, 2, "worker-a")

    assert "understand" not in second.completions
    detail = runs.get_run(db, OWNER, run_id)
    assert detail["attempts"][1]["final"]["submitted"] == ["120.50"]


def test_product_run_without_citation_is_reminded_and_marked_uncited(db, load,
                                                                     live_redis):
    """产品题（提交时默认打开引用提醒）：开关从 runs 一路带到 finalize，
    模型不引用就交会被提醒一次，第二次照收，答案标 uncited。"""
    run_id = submit(db, require_citation=True)
    llm = FakeLLM([call("search_docs", query="甲公司 2023 营业收入"),
                   call("finalize", answers=["120.5"]),
                   call("finalize", answers=["120.5"])])

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    attempt = runs.get_run(db, OWNER, run_id)["attempts"][0]
    assert [s["result"].get("error") for s in attempt["steps"]] == [
        None, "citation_required", None]
    assert (attempt["status"], attempt["final"]["uncited"]) == ("completed", True)


def test_written_answer_is_checked_then_stored(db, load, live_redis):
    """撰写的回答：模型看到的引用编号和右侧卡片一致（重复引用不另编号），
    写错的 [n] 在进库前删掉；answer_written 事件排在 attempt_finished 前面。"""
    run_id = submit(db)
    quote = {"doc_id": "jia_2023", "block_id": "jia_2023_b0001"}
    llm = FakeLLM([
        call("search_docs", query="甲公司 2023 营业收入"),
        call("read_section", **quote),
        call("cite", quote="实现营业收入120.5亿元", **quote),
        call("cite", quote="实现营业收入120.5亿元", **quote),
        call("cite", quote="同比增长12.4%", **quote),
        call("finalize", answers=["120.5"]),
    ], compose="年报披露营业收入120.5亿元[1]，同比增长12.4%[2][3]。")

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    told = llm.last_messages[1]["content"]
    assert "[2] jia_2023 · jia_2023_b0001（章节：第三节 管理层讨论与分析）：…" in told
    assert "[3]" not in told
    written = runs.get_run(db, OWNER, run_id)["attempts"][0]["final"]["written"]
    assert written == {"text": "年报披露营业收入120.5亿元[1]，同比增长12.4%[2]。",
                       "citations": [1, 2], "unverified": []}
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    assert [e.type for e in events][-2:] == ["answer_written", "attempt_finished"]


def test_failed_compose_still_completes_with_short_answer(db, load, live_redis):
    """撰写回答时网关报错：这道题照常完成，页面退回短答案；记下的错误不带网关地址。"""
    run_id = submit(db)
    llm = FakeLLM([call("search_docs", query="甲公司 2023 营业收入"),
                   call("finalize", answers=["120.5"])], compose=gateway_error(502))

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    final = detail["attempts"][0]["final"]
    assert (detail["status"], final["submitted"]) == ("completed", ["120.50"])
    assert final["written"] == {"error": "llm_http_502"}


def test_gateway_error_fails_attempt_but_keeps_finished_steps(db, load, live_redis):
    """网关中途报 502：第 1 次执行判为失败但保留已完成步骤，并在同事务排入 1 次自动重试；
    自动重试若再次遇 502 则彻底落定 failed（最多自动重试 1 次，用户之后仍可手动点重新生成）。"""
    run_id = submit(db)

    execute(db, load, lambda model: BrokenGateway(), live_redis, 1, "worker-a")

    first = runs.get_run(db, OWNER, run_id)
    assert first["status"] == "queued"
    assert [a["trigger"] for a in first["attempts"]] == ["submit", "retry"]
    assert (first["attempts"][0]["status"], first["attempts"][0]["error"]) == (
        "failed",
        "llm_http_502",
    )
    assert len(first["attempts"][0]["steps"]) == 1

    # 自动重试的那一次（attempt 2）再次遇到 502：不再无限派生第 3 次，整道题最终判 failed
    execute(db, load, lambda model: BrokenGateway(), live_redis, 2, "worker-a")
    second = runs.get_run(db, OWNER, run_id)
    assert len(second["attempts"]) == 2
    assert (second["status"], second["attempts"][1]["error"]) == ("failed", "llm_http_502")
    assert len(second["attempts"][1]["steps"]) == 1


def test_corpus_is_loaded_after_claim_and_load_error_fails_the_attempt(db, live_redis):
    """先 claim 再加载（M1.6）：加载语料时 attempt 已经是 running，有租约保着，
    dispatcher 不会把“正在加载”当成“消息没人收到”去重发；加载出错（例如语料路径不对）时
    这次执行判失败、页面能看到原因，而不是一直停在 pending。"""
    run_id = submit(db)
    status_while_loading = []

    def broken_load():
        status_while_loading.append(runs.get_run(db, OWNER, run_id)["attempts"][0]["status"])
        raise FileNotFoundError("/data/blocks/blocks.jsonl")

    execute(db, broken_load, lambda model: FakeLLM([]), live_redis, 1, "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    assert status_while_loading == ["running"]
    assert (detail["status"], detail["attempts"][0]["error"]) == ("failed", "FileNotFoundError")


def test_duplicate_delivery_does_not_call_the_model_again(db, load, live_redis):
    """同一个 attempt 的第二条消息：领取失败，直接跳过，不会再调用模型。"""
    submit(db)
    execute(db, load, lambda model: FakeLLM([call("finalize", answers=["1"])]),
            live_redis, 1, "worker-a")
    second = FakeLLM([])

    execute(db, load, lambda model: second, live_redis, 1, "worker-b")
    assert second.requests == []


def test_dispatcher_publishes_each_pending_attempt_once(db):
    submit(db, "k1")
    submit(db, "k2")
    published = []

    assert dispatch_once(db, published.append, CAPACITY) == 2
    assert dispatch_once(db, published.append, CAPACITY) == 0
    assert published == [1, 2]


def test_broker_down_keeps_outbox_pending_and_backs_off(db):
    """RabbitMQ 连不上：记录保持 pending、记下失败次数并推迟重试，不会每秒疯狂重发。

    用真实的 make_publisher 连一个没人监听的端口，确认真正抛出的异常能被 dispatch_once 接住
    （拒收、等确认超时抛的是同一个异常，实测记录在 make_publisher 的注释里）。
    """
    submit(db)

    assert dispatch_once(db, make_publisher("amqp://margin:x@127.0.0.1:1//"), CAPACITY) == 0
    with db.connect() as conn:
        row = conn.execute(select(Outbox)).one()
    assert (row.status, row.tries, row.sent_at) == ("pending", 1, None)
    assert row.next_attempt_at > datetime.now(UTC)
    assert dispatch_once(db, lambda attempt_id: None, CAPACITY) == 0  # 还没到重试时间


# ---- LISTEN / NOTIFY 唤醒 ----

@pytest.fixture
def listener(db, database_url):
    """dispatcher 的专用 LISTEN 连接，连测试库。"""
    conn = listen(database_url)
    yield conn
    conn.close()


def test_new_submission_wakes_dispatcher_within_one_second(db, listener):
    """提交后 dispatcher 立刻被通知叫醒并投递，不用等 10 秒一次的兜底扫描。"""
    threading.Timer(0.2, submit, args=[db]).start()  # 0.2 秒后另一个线程提交
    start = time.monotonic()

    assert wait_for_notify(listener, timeout=TICK_SECONDS)
    assert time.monotonic() - start < 1
    published = []
    assert dispatch_once(db, published.append, CAPACITY) == 1


def test_rolled_back_submission_does_not_wake_dispatcher(db, listener):
    """建任务的事务中途出错回滚：通知随事务一起取消，dispatcher 不会醒，也没有东西可投递。"""
    with pytest.raises(RuntimeError), Session(db) as session, session.begin():
        run = Run(owner_id=OWNER, idempotency_key="k1", question="甲公司营业收入？",
                  answer_format="num", model="DeepSeek")
        session.add(run)
        session.flush()
        runs._enqueue_attempt(session, run.id, 1, "submit", "DeepSeek")
        raise RuntimeError("写完 outbox 之后出错")

    assert not wait_for_notify(listener, timeout=1)
    assert dispatch_once(db, lambda attempt_id: None, CAPACITY) == 0


def test_backlog_waits_in_outbox_until_a_slot_frees_up(db, listener):
    """有空位才发（M1.6）：位子满了不发，排队的题留在 outbox（pending），不进 RabbitMQ；
    一道题结束时同一事务里 NOTIFY，dispatcher 1 秒内被叫醒、发出下一条，不用等 10 秒的兜底扫描。"""
    submit(db, "k1")
    submit(db, "k2")
    published = []
    assert dispatch_once(db, published.append, capacity=1) == 1
    assert dispatch_once(db, published.append, capacity=1) == 0  # 1 号已发出、还没 claim，也算在途
    with db.connect() as conn:
        assert conn.scalar(select(Outbox.status).where(Outbox.attempt_id == 2)) == "pending"
    held = lease.claim(db, 1, "worker-a")
    while wait_for_notify(listener, timeout=0.1):
        pass  # 清掉前面两次提交发的通知
    threading.Timer(0.2, lease.finish, args=[db, held, {"submitted": ["120.50"]}, None]).start()
    start = time.monotonic()

    assert wait_for_notify(listener, timeout=TICK_SECONDS)
    assert time.monotonic() - start < 1
    assert dispatch_once(db, published.append, capacity=1) == 1
    assert published == [1, 2]


# ---- 实时片段（Redis pub/sub）----

def test_worker_publishes_thinking_tagged_with_attempt_and_epoch(db, load,
                                                                live_redis):
    """思考片段和回答正文带着 attempt_id、epoch、轮次发到这个 run 的频道：
    前端靠前两个丢弃旧执行残留的片段；回答正文排在最后一步之后。"""
    run_id = submit(db)
    pubsub = live_redis.pubsub()
    pubsub.subscribe(live.channel(run_id))
    pubsub.get_message(timeout=1)  # 第一条是“订阅成功”的确认
    llm = FakeLLM([call("search_docs", reasoning="先找年报", query="甲公司 营业收入"),
                   call("finalize", reasoning="可以提交了", answers=["120.5"])],
                  compose="营业收入为120.5亿元。")

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a")

    messages = []
    while message := pubsub.get_message(timeout=1):
        messages.append(json.loads(message["data"]))
    pubsub.close()
    assert [(m["turn"], m["kind"], m["text"]) for m in messages] == [
        (0, "reasoning", "先找年报"), (1, "reasoning", "可以提交了"),
        (2, "answer", "营业收入为120.5亿元。")]
    assert {(m["attempt_id"], m["epoch"]) for m in messages} == {(1, 1)}


def test_redis_down_does_not_fail_the_attempt(db, load):
    """Redis 挂了：实时片段发不出去，但这道题照常执行完、每一步照常落库（持久事件不依赖 Redis）。"""
    run_id = submit(db)
    llm = FakeLLM([call("search_docs", reasoning="先找年报", query="甲公司 营业收入"),
                   call("finalize", reasoning="可以提交了", answers=["120.5"])])

    execute(db, load, lambda model: llm, make_redis("redis://127.0.0.1:1/0"), 1,
            "worker-a")

    detail = runs.get_run(db, OWNER, run_id)
    assert (detail["status"], len(detail["attempts"][0]["steps"])) == ("completed", 2)


# ---- 模型并发治理与“排队等模型…”（M3b-2）----

class CountingLLM:
    """包在 FakeLLM 外面统计同一时刻有几个线程真正进了底层模型调用。"""

    def __init__(self, inner: FakeLLM, hold_seconds: float = 0.04) -> None:
        self.inner = inner
        self.hold_seconds = hold_seconds
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def _enter(self) -> None:
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)

    def _exit(self) -> None:
        with self._lock:
            self.active -= 1

    def chat(self, messages, tools, max_tokens, tool_choice, on_delta=None):
        self._enter()
        try:
            time.sleep(self.hold_seconds)
            return self.inner.chat(messages, tools, max_tokens, tool_choice, on_delta=on_delta)
        finally:
            self._exit()

    def complete(self, messages, max_tokens, on_delta=None):
        self._enter()
        try:
            time.sleep(self.hold_seconds)
            return self.inner.complete(messages, max_tokens, on_delta=on_delta)
        finally:
            self._exit()


def test_all_three_llm_paths_share_semaphore_and_publish_waiting(db, load, live_redis, monkeypatch):
    """主循环、并行理解题目、撰写回答三处共用同一个模型信号量：
    上限设为 1 时，即使理解题目在后台线程并行跑，底层同时在飞的调用峰值也严格为 1；
    排队超阈值时通过 Redis pub/sub 发出 waiting='1'，离开队列后发出 waiting='' 清除。"""
    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 0.04)
    monkeypatch.setattr(semaphore_mod, "WAIT_NOTICE_SECONDS", 0.12)

    prefix = f"test:worker_sem:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    blocker = sem.try_acquire("DeepSeek")
    assert blocker is not None

    run_id = submit(db, answer_format=None)
    pubsub = live_redis.pubsub()
    pubsub.subscribe(live.channel(run_id))
    pubsub.get_message(timeout=1)

    inner = FakeLLM(
        [call("search_docs", reasoning="查年报", query="甲公司 营业收入"),
         call("finalize", reasoning="提交", answers=["120.5"])],
        understand=UNDERSTOOD,
        compose="营业收入为120.5亿元。",
    )
    counted = CountingLLM(inner)

    t = threading.Thread(
        target=execute,
        args=(db, load, lambda model: counted, live_redis, 1, "worker-a"),
        kwargs={"semaphore": sem},
        daemon=True,
    )
    try:
        t.start()
        time.sleep(0.22)  # 超过 0.12s 排队提示阈值，且此时名额仍被 blocker 占着
        assert counted.peak == 0
        sem.release("DeepSeek", blocker)
        t.join(timeout=5.0)
        assert not t.is_alive()

        messages = []
        while msg := pubsub.get_message(timeout=0.5):
            messages.append(json.loads(msg["data"]))
        waiting_msgs = [m["text"] for m in messages if m["kind"] == "waiting"]
        assert "1" in waiting_msgs
        assert waiting_msgs[-1] == ""

        assert counted.peak == 1
        assert sorted(inner.completions) == ["compose", "understand"]
        detail = runs.get_run(db, OWNER, run_id)
        assert (detail["status"], detail["title"]) == ("completed", "甲公司 2023 年营业收入")
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0
    finally:
        pubsub.close()
        live_redis.delete(f"{prefix}DeepSeek")


def test_main_thread_failure_wakes_queued_understand_immediately(db, live_redis, monkeypatch):
    """主线程出错退出时，后台正在长睡眠排队等名额的理解线程会被立即拍醒退出，不会卡住线程池退出。"""
    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 5.0)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 5.0)

    prefix = f"test:worker_sem:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    blocker = sem.try_acquire("DeepSeek")
    assert blocker is not None

    run_id = submit(db, answer_format=None)
    llm = FakeLLM([], understand=UNDERSTOOD)

    def broken_load():
        time.sleep(0.08)  # 让后台理解线程先进去睡在 5 秒的 stop_event.wait 上
        raise FileNotFoundError("/data/blocks/blocks.jsonl")

    try:
        t0 = time.monotonic()
        execute(db, broken_load, lambda model: llm, live_redis, 1, "worker-a", semaphore=sem)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0  # 远小于 5 秒轮询睡眠：证明是被 stop_waiting 立刻拍醒的
        assert llm.completions == []
        detail = runs.get_run(db, OWNER, run_id)
        assert (detail["status"], detail["attempts"][0]["error"]) == ("failed", "FileNotFoundError")
    finally:
        sem.release("DeepSeek", blocker)
        live_redis.delete(f"{prefix}DeepSeek")


def test_lost_lease_while_waiting_for_slot_aborts_before_calling_llm(
    db, load, live_redis, monkeypatch
):
    """排队期间租约已过期：等拿到名额后发 HTTP 前再验一次租约，发现已失效立刻退还名额并退出，
    绝不白花一次大模型调用，且 understand 不会把 LeaseLost 吞掉。"""
    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 0.04)

    prefix = f"test:worker_sem:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    blocker = sem.try_acquire("DeepSeek")
    assert blocker is not None

    run_id = submit(db, answer_format=None)
    llm = FakeLLM([call("finalize", answers=["120.5"])], understand=UNDERSTOOD)

    t = threading.Thread(
        target=execute,
        args=(db, load, lambda model: llm, live_redis, 1, "worker-a"),
        kwargs={"semaphore": sem},
        daemon=True,
    )
    try:
        t.start()
        # 等 attempt 进入 running 并卡在等名额
        deadline = time.monotonic() + 3.0
        while runs.get_run(db, OWNER, run_id)["status"] != "running":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        time.sleep(0.06)

        # 模拟失联超时并被 worker-b 抢先接管（epoch 升至 2）
        with Session(db) as session, session.begin():
            session.execute(
                update(Attempt)
                .where(Attempt.id == 1)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
            )
        replaced = lease.claim(db, 1, "worker-b")
        assert replaced is not None and replaced.epoch == 2

        # 释放名额：旧 worker-a 抢到名额后 verify_lease 发现租约已丢，立刻归还名额且一次模型都不调
        sem.release("DeepSeek", blocker)
        t.join(timeout=3.0)
        assert not t.is_alive()

        assert llm.requests == []
        assert llm.completions == []
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0
        detail = runs.get_run(db, OWNER, run_id)
        assert detail["status"] == "running"
    finally:
        live_redis.delete(f"{prefix}DeepSeek")


def test_semaphore_redis_down_fails_attempt_without_calling_llm(db, load, live_redis):
    """治理用的 Redis 连不上时：拒绝裸奔调模型（后台 understand 也不吞 RedisError），直接判失败。"""
    run_id = submit(db, answer_format=None)
    llm = FakeLLM([call("finalize", answers=["120.5"])], understand=UNDERSTOOD)
    broken_sem = ModelSemaphore(make_redis("redis://127.0.0.1:1/0"), default_limit=3)

    execute(db, load, lambda model: llm, live_redis, 1, "worker-a", semaphore=broken_sem)

    assert llm.requests == []
    assert llm.completions == []
    detail = runs.get_run(db, OWNER, run_id)
    assert detail["status"] == "failed"


# ---- M4-2：崩溃断点接管、compose 阶段接管与规则 3a 恢复 ----


def test_worker_killed_after_step_3_is_taken_over_with_continuous_steps_and_citations(
    db, load, live_redis
):
    """故障注入 #1：worker A 跑完前 3 步（含第 1 处 cite）后崩溃失联 ->
    巡检补投 + dispatcher 派发 -> worker B 以 epoch=2 从断点接管第 4 步续跑：
    step_no 连续不重跑、重复引用不重编号、新引用编为 [2]、compose 拿到接管前后全部证据，
    完成后断点删除。"""
    run_id = submit(db, require_citation=True)
    published: list[int] = []
    assert dispatch_once(db, published.append, CAPACITY) == 1

    class SimulatedKill(BaseException):
        """继承 BaseException 模拟 SIGKILL 强杀子进程（不走普通 Exception -> fail 分支）。"""

    llm_a = FakeLLM([
        call("search_docs", reasoning="找甲公司年报", query="甲公司 2023 营业收入"),  # step 0
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),  # step 1
        call(
            "cite",
            doc_id="jia_2023",
            block_id="jia_2023_b0001",
            quote="甲公司实现营业收入120.5亿元",
        ),  # step 2：citation_no = 1
        lambda _on_delta: (_ for _ in ()).throw(SimulatedKill()),  # 第 3 步调模型时进程被杀
    ])
    with pytest.raises(SimulatedKill):
        execute(db, load, lambda _m: llm_a, live_redis, 1, "worker-a")

    # 模拟 90 秒租约到期，巡检把 outbox 置回 pending，dispatcher 重新派单给 worker-b
    with Session(db) as session, session.begin():
        session.execute(
            update(Attempt)
            .where(Attempt.id == 1)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
        )
    assert lease.requeue_expired_leases(db) == ([1], [])
    assert dispatch_once(db, published.append, CAPACITY) == 1
    assert published == [1, 1]

    llm_b = FakeLLM(
        [
            call("write_note", note="营业收入120.5亿，继续核对增速"),  # step 3（压缩上下文）
            call(
                "cite",
                doc_id="jia_2023",
                block_id="jia_2023_b0001",
                quote="甲公司实现营业收入120.5亿元",
            ),  # step 4：与接管前同一处原文，citation_no 应为 None
            call(
                "cite",
                doc_id="jia_2023",
                block_id="jia_2023_b0001",
                quote="同比增长12.4%",
            ),  # step 5：新引用，citation_no 应顺延为 2
            call("finalize", answers=["120.5"]),  # step 6
        ],
        compose="甲公司2023年营业收入为120.50亿元[1]，同比增长12.4%[2]。",
    )
    execute(db, load, lambda _m: llm_b, live_redis, 1, "worker-b")

    detail = runs.get_run(db, OWNER, run_id)
    attempt = detail["attempts"][0]
    assert (detail["status"], attempt["status"]) == ("completed", "completed")
    assert [s["step_no"] for s in attempt["steps"]] == [0, 1, 2, 3, 4, 5, 6]
    assert attempt["final"]["written"]["citations"] == [1, 2]
    assert all(no in llm_b.last_messages[1]["content"] for no in ("[1]", "[2]"))

    events, _ = runs.events_after(db, OWNER, run_id, 0)
    started_epochs = [e.payload["epoch"] for e in events if e.type == "attempt_started"]
    step_cites = [
        (e.payload["step_no"], e.payload["citation_no"]) for e in events if e.type == "step"
    ]
    assert started_epochs == [1, 2]
    assert step_cites == [(0, None), (1, None), (2, 1), (3, None), (4, None), (5, 2), (6, None)]

    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM langgraph.checkpoints")) == 0


def test_worker_killed_during_compose_resumes_directly_into_compose(
    db, load, live_redis
):
    """有一轮没调用工具，之后在写回答中途被强杀：接管的 worker B 不再调用主循环的模型，
    直接写回答；回答片段的轮次接在最后一轮（第 2 轮）后面，是 3。"""
    run_id = submit(db, answer_format=None)

    class KillInCompose(BaseException):
        pass

    class CrashOnComposeLLM(FakeLLM):
        def complete(self, messages, max_tokens, on_delta=None):
            if messages[0]["content"] == compose.PROMPT:
                raise KillInCompose
            return super().complete(messages, max_tokens, on_delta=on_delta)

    llm_a = CrashOnComposeLLM(
        [
            say("先空想一轮触发协议修复"),  # turn 0：没有步骤
            call("search_docs", query="甲公司"),  # turn 1
            call("finalize", answers=["120.5"]),  # turn 2
        ],
        understand=UNDERSTOOD,
    )
    with pytest.raises(KillInCompose):
        execute(db, load, lambda _m: llm_a, live_redis, 1, "worker-a")

    with Session(db) as session, session.begin():
        session.execute(
            update(Attempt)
            .where(Attempt.id == 1)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
        )
    assert lease.requeue_expired_leases(db) == ([1], [])

    pubsub = live_redis.pubsub()
    pubsub.subscribe(live.channel(run_id))
    pubsub.get_message(timeout=1)

    llm_b = FakeLLM([], compose="营业收入为120.50亿元。")
    execute(db, load, lambda _m: llm_b, live_redis, 1, "worker-b")

    deltas = []
    while msg := pubsub.get_message(timeout=0.5):
        deltas.append(json.loads(msg["data"]))
    pubsub.close()

    assert llm_b.requests == []  # 主循环零次调模型
    assert llm_b.completions == ["compose"]
    assert [(d["epoch"], d["turn"], d["kind"]) for d in deltas] == [(2, 3, "answer")]
    assert runs.get_run(db, OWNER, run_id)["status"] == "completed"


def test_expired_worker_recovers_before_takeover_and_late_wakeup_is_skipped(
    db, load, live_redis
):
    """故障注入 #5（规则 3a）：worker A 卡顿超 90 秒致租约过期，巡检已补投且 dispatcher 已发消息；
    但在 worker B 真正领取前 A 恢复并完成任务，随后收到迟到消息的 worker B 直接跳过、零模型调用。"""
    run_id = submit(db)
    published: list[int] = []
    assert dispatch_once(db, published.append, CAPACITY) == 1

    def pause_past_lease(_on_delta):
        # 模拟这一轮模型思考期间租约过期，且后台巡检与 dispatcher 已把接管消息发进队列
        with Session(db) as session, session.begin():
            session.execute(
                update(Attempt)
                .where(Attempt.id == 1)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=10))
            )
        assert lease.requeue_expired_leases(db) == ([1], [])
        assert dispatch_once(db, published.append, CAPACITY) == 1
        return call("finalize", answers=["120.5"])

    llm_a = FakeLLM(
        [call("search_docs", query="甲公司"), pause_past_lease],
        compose="营业收入为120.50亿元。",
    )
    execute(db, load, lambda _m: llm_a, live_redis, 1, "worker-a")
    assert published == [1, 1]

    # 迟到的接管消息到达 worker-b：此时 attempt 已由 worker-a 以 epoch=1 完成，worker-b 直接跳过
    llm_b = FakeLLM([call("search_docs", query="绝不该执行")])
    execute(db, load, lambda _m: llm_b, live_redis, 1, "worker-b")
    assert llm_b.requests == []

    detail = runs.get_run(db, OWNER, run_id)
    assert detail["status"] == "completed"
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    assert [e.payload["epoch"] for e in events if e.type == "attempt_started"] == [1]


# ---- M4-3：监督者心跳（操作预算 / 20m 上限 / 60s 自杀）与 0.5s 可中断流退牌 ----


def test_hung_main_thread_stops_lease_renewal_fires_stuck_kill_and_allows_takeover(
    db, load, live_redis, monkeypatch
):
    """故障注入 #3：worker A 完成第 0 步后，主线程卡死在无响应调用里、心跳线程仍然正常 ->
    1. 监督者检测到阶段超时，在数据库里交出执行权（主线程仍卡着，租约就已经到期、epoch 已经作废），
       且 stopped_renewing 同步封死在途 running 租约上的 verify_lease 旁路续租；
    2. 卡死满宽限期后触发 on_stuck_kill 自杀钩子（若在宽限期内恢复退出则绝不误杀）；
    3. worker B 从第 0 步断点接管，完成第 1 步。"""
    monkeypatch.setattr(lease, "LEASE", timedelta(seconds=0.35))
    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.03)
    monkeypatch.setattr(lease, "RENEW_EVERY_SECONDS", 0.05)
    monkeypatch.setattr(lease, "LLM_BUDGET_SECONDS", 0.12)
    monkeypatch.setattr(lease, "STUCK_GRACE_SECONDS", 0.65)

    run_id = submit(db)
    entered_hang = threading.Event()
    unblock_hang = threading.Event()
    kill_called = threading.Event()

    def fake_stuck_kill() -> None:
        kill_called.set()
        unblock_hang.set()  # 测试进程里不真的调 os._exit，记录自杀触发并放行测试线程收尾

    def hang_forever(_on_delta):
        entered_hang.set()
        unblock_hang.wait(timeout=4.0)
        # 即使被卡死的调用恢复后抛出普通 RuntimeError，监督者既已判定 phase_timeout 停租，
        # worker 也绝不能误调 lease.fail 判失败，必须直接退出，把断点留给 worker-b 接管！
        raise RuntimeError("hung call finally crashed")

    llm_a = FakeLLM([call("search_docs", query="甲公司"), hang_forever])
    t_a = threading.Thread(
        target=execute,
        args=(db, load, lambda _m: llm_a, live_redis, 1, "worker-a"),
        kwargs={"on_stuck_kill": fake_stuck_kill},
        daemon=True,
    )
    t_a.start()
    assert entered_hang.wait(timeout=2.0)

    # 主线程仍阻塞、on_stuck_kill 还没触发时，数据库里的租约就应该已经到期
    expire_deadline = time.monotonic() + 1.5
    expired = False
    while time.monotonic() < expire_deadline:
        with Session(db) as session:
            expired_now = session.scalar(
                select(Attempt.lease_until < func.clock_timestamp()).where(Attempt.id == 1)
            )
        if expired_now:
            expired = True
            break
        time.sleep(0.03)
    assert expired is True
    assert t_a.is_alive()  # 主线程还卡在 hang_forever 里，说明是监督者交出的执行权

    # 等宽限期满触发 on_stuck_kill
    assert kill_called.wait(timeout=2.0)
    t_a.join(timeout=2.0)
    assert not t_a.is_alive()

    # 不用人工改 lease_until：巡检发现到期，交给 worker B 从断点接着做
    assert runs.get_run(db, OWNER, run_id)["status"] == "running"
    assert lease.requeue_expired_leases(db) == ([1], [])

    llm_b = FakeLLM([call("finalize", answers=["120.5"])], compose="营业收入为120.50亿元。")
    execute(db, load, lambda _m: llm_b, live_redis, 1, "worker-b")

    detail = runs.get_run(db, OWNER, run_id)
    assert detail["status"] == "completed"
    assert [s["step_no"] for s in detail["attempts"][0]["steps"]] == [0, 1]

    # 补充核验（在真实仍处于 running 且 epoch 匹配的在途租约上）：
    # 触发 phase_timeout 后，verify_lease() 必须被停租标志当场拦下（否则数据库 renew 会返回 True）；
    # 且阻塞调用在 0.30s 自杀宽限期内恢复离开该阶段时，绝不误触发 on_stuck_kill
    submit(db, "k-live-bypass")
    held_live = lease.claim(db, 2, "worker-live")
    assert held_live is not None
    false_kills: list[bool] = []
    keeper = lease.LeaseKeeper(
        db,
        held_live,
        on_stuck_kill=lambda: false_kills.append(True),
        supervisor_interval=0.02,
        renew_interval=10.0,
        stuck_grace_seconds=0.30,
    )
    with keeper:
        with pytest.raises(lease.LeaseLost):
            with keeper.phase("tool:compute", 0.05):
                time.sleep(0.10)  # 触发 phase_timeout，但在 0.30s 自杀宽限期前离开该 phase
            keeper.check_stop()
        assert keeper.verify_lease() is False  # attempt 2 仍是 running/epoch=1，全靠停租标志拦住
        time.sleep(0.25)  # 即使在收尾阶段再停一会儿，因原卡死阶段已退出，不会误杀
    assert false_kills == []


def test_replaced_worker_aborts_live_stream_and_releases_redis_slot_immediately(
    db, load, live_redis, monkeypatch
):
    """故障注入 #6：worker A 正拿着唯一的 Redis 模型并发名额接收流式 SSE（吐出首块后静默思考）->
    租约过期被 worker B 接管 -> A 的心跳发现失权后，通过 0.5s 分片轮询在 1 秒内主动断开本地 TCP 流、
    立即归还 Redis 模型名额（不等 210s TTL），同伴可当场借走名额。"""
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.04)
    monkeypatch.setattr(lease, "RENEW_EVERY_SECONDS", 0.06)

    prefix = f"test:stream_abort:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    run_id = submit(db)
    # 预置标题使本次执行只跑主循环流式 chat()，不让后台理解线程抢首条请求混淆测试路径
    with Session(db) as session, session.begin():
        session.execute(update(Run).where(Run.id == run_id).values(title="甲公司营收"))

    first_chunk_sent = threading.Event()
    client_disconnected = threading.Event()
    stop_server = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def sse_server() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    piece = conn.recv(4096)
                    if not piece:
                        break
                    buf += piece
                chunk = json.dumps(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"reasoning": "正在思考一半…"},
                                "finish_reason": None,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                    + b"data: "
                    + chunk
                    + b"\n\n"
                )
                first_chunk_sent.set()
                conn.settimeout(0.1)
                while not stop_server.is_set():
                    try:
                        if conn.recv(256) == b"":
                            client_disconnected.set()
                            break
                    except TimeoutError:
                        continue
                    except OSError:
                        client_disconnected.set()
                        break
        finally:
            srv.close()

    srv_thread = threading.Thread(target=sse_server, daemon=True)
    srv_thread.start()
    real_client = OpenAICompatibleClient(
        f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=60.0
    )

    t_a = threading.Thread(
        target=execute,
        args=(db, load, lambda _m: real_client, live_redis, 1, "worker-a"),
        kwargs={"semaphore": sem},
        daemon=True,
    )
    try:
        t_a.start()
        assert first_chunk_sent.wait(timeout=2.0)
        assert live_redis.zcard(f"{prefix}DeepSeek") == 1  # 唯一模型名额正被 worker-a 拿着

        # 单事务原子将租约划归 worker-b（epoch=2），避免两个事务之间被 0.06s 高频测试心跳穿插续回去
        with Session(db) as session, session.begin():
            session.execute(
                update(Attempt)
                .where(Attempt.id == 1)
                .values(
                    lease_owner="worker-b",
                    lease_epoch=2,
                    lease_until=datetime.now(UTC) + timedelta(seconds=90),
                )
            )

        t0 = time.monotonic()
        t_a.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert not t_a.is_alive()
        assert elapsed < 0.9  # 0.06s 续租检测 + 0.5s 读片轮询，亚秒级断流退牌
        assert client_disconnected.wait(timeout=0.5)  # 确认客户端真的在退出时关闭了底层 TCP 连接
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0

        # 同伴立刻可以借走这张刚退回来的名额
        peer_token = sem.try_acquire("DeepSeek")
        assert peer_token is not None
        sem.release("DeepSeek", peer_token)
    finally:
        stop_server.set()
        real_client.close()
        srv_thread.join(timeout=2.0)
        live_redis.delete(f"{prefix}DeepSeek")


def test_attempt_reaching_twenty_minute_cap_aborts_immediately_as_deadline_exceeded(
    db, load, live_redis, monkeypatch
):
    """整题 20 分钟总上限：运行途中到达整题截止时刻后，监督者立刻打断静默 HTTP 流、归还 Redis 名额，
    并由当前 worker 当场落定 failed(deadline_exceeded)，不用再干等 90 秒租约自然过期。"""
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.04)
    monkeypatch.setattr(lease, "ATTEMPT_DEADLINE", timedelta(seconds=0.35))

    prefix = f"test:deadline_cap:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    run_id = submit(db)
    with Session(db) as session, session.begin():
        session.execute(update(Run).where(Run.id == run_id).values(title="甲公司营收"))

    request_received = threading.Event()
    stop_server = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def silent_gateway() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.recv(4096)
                request_received.set()
                stop_server.wait(5.0)
        finally:
            srv.close()

    srv_thread = threading.Thread(target=silent_gateway, daemon=True)
    srv_thread.start()
    real_client = OpenAICompatibleClient(
        f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=60.0
    )

    try:
        t0 = time.monotonic()
        execute(db, load, lambda _m: real_client, live_redis, 1, "worker-a", semaphore=sem)
        assert request_received.is_set()  # 确认真的已进入静默流读取再被整题期限打断
        assert time.monotonic() - t0 < 1.8
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0
        detail = runs.get_run(db, OWNER, run_id)
        assert (detail["status"], detail["attempts"][0]["error"]) == ("failed", "deadline_exceeded")
    finally:
        stop_server.set()
        real_client.close()
        srv_thread.join(timeout=2.0)
        live_redis.delete(f"{prefix}DeepSeek")


# ---- M4-4：第 2 层整次执行自动重试（同一个模型，不扣配额）----


def test_turn_timeout_retries_the_whole_attempt_once_with_the_same_model_free_of_charge(
    db, load, live_redis
):
    """故障注入 #4：DeepSeek 完成第 0 步后，第 1 轮连续两次 180s 超时（单轮重做 1 次仍超时）->
    Attempt 1 判 failed(will_retry=True) 并在同事务新建 Attempt 2（trigger='retry'），
    系统自动兜底不额外扣减每小时配额（已用配额始终保持 1）；Attempt 2 用同一个模型从头跑通完成作答。
    不换模型：一个对话的上下文要由同一个模型从头写到尾。"""
    run_id = submit(db)
    published: list[int] = []
    assert dispatch_once(db, published.append, CAPACITY) == 1
    assert runs.count_recent_attempts(db, OWNER) == 1

    models_requested: list[str] = []
    first = FakeLLM([
        call("search_docs", query="甲公司 营业收入"),  # turn 0 成功落库
        LLMTimeout("180s total timeout (first try)"),  # turn 1 首次超时 -> 触发单轮重做 retry=1
        LLMTimeout("180s total timeout (turn retry)"),  # turn 1 重做仍超时 -> 升级为第 2 层整次重试
    ])
    second = FakeLLM(
        [
            call("search_docs", query="甲公司 2023 营业收入"),
            call("finalize", answers=["120.5"]),
        ],
        compose="核实营业收入为120.50亿元。",
    )

    def make_llm(model: str):
        models_requested.append(model)
        return first if len(models_requested) == 1 else second

    execute(
        db,
        load,
        make_llm,
        live_redis,
        1,
        "worker-a",
    )

    # Attempt 1 完成了 1 步后失败，同一事务已新建 Attempt 2，且每小时已用配额保持为 1
    mid = runs.get_run(db, OWNER, run_id)
    assert mid["status"] == "queued"
    assert [(a["attempt_no"], a["trigger"], a["model"], a["status"]) for a in mid["attempts"]] == [
        (1, "submit", "DeepSeek", "failed"),
        (2, "retry", "DeepSeek", "pending"),
    ]
    assert len(first.requests) == 3  # turn 0 一次 + turn 1 首次与单轮重做共两次
    assert runs.count_recent_attempts(db, OWNER) == 1

    # dispatcher 派发新入队的 Attempt 2，worker 从头顺利跑完
    assert dispatch_once(db, published.append, CAPACITY) == 1
    assert published == [1, 2]
    execute(
        db,
        load,
        make_llm,
        live_redis,
        2,
        "worker-b",
    )

    final_detail = runs.get_run(db, OWNER, run_id)
    assert final_detail["status"] == "completed"
    assert models_requested == ["DeepSeek", "DeepSeek"]
    assert final_detail["attempts"][1]["final"]["submitted"] == ["120.50"]
    assert runs.count_recent_attempts(db, OWNER) == 1

    events, _ = runs.events_after(db, OWNER, run_id, 0)
    failed_ev = next(e for e in events if e.type == "attempt_failed")
    queued_evs = [e.payload for e in events if e.type == "attempt_queued"]
    assert failed_ev.payload == {"attempt_id": 1, "error": "LLMTimeout", "will_retry": True}
    assert queued_evs == [
        {"attempt_id": 1, "attempt_no": 1, "trigger": "submit", "model": "DeepSeek"},
        {"attempt_id": 2, "attempt_no": 2, "trigger": "retry", "model": "DeepSeek"},
    ]


def test_auto_retry_is_free_at_full_quota_never_refunds_first_attempt_and_skips_permanent(
    db, load, live_redis
):
    """系统自动重试免扣配额与非临时错误保护（取舍 57）：
    1. 用户刚交完最后一格配额（如 1/1 满额）时若遇网关 502，系统仍免费触发 1 次自动重试；
       若它也失败，不再套娃第 3 次，且首次提交已扣的那 1 次配额不退回（仍为 1/1，新交题拦 429）；
    2. 遇到 401 鉴权错、600s 等牌超时（SlotWaitTimeout）或未确认退牌异常绝不触发自动重试。"""
    # 1) 用户刚用满 1/1 配额，这第 1 道题遇持续 502 -> 仍免费重试；再败后配额仍为 1
    capped_run, _ = runs.create_run(
        db, OWNER, "k-cap", "Q", None, "num", "DeepSeek", hourly_limit=1
    )
    assert runs.count_recent_attempts(db, OWNER) == 1
    execute(
        db,
        load,
        lambda _m: BrokenGateway(),
        live_redis,
        1,
        "worker-a",
    )
    mid_detail = runs.get_run(db, OWNER, capped_run)
    assert (mid_detail["status"], len(mid_detail["attempts"])) == ("queued", 2)
    assert runs.count_recent_attempts(db, OWNER) == 1  # 自动重试免扣，不涨成 2

    # 重试也遇 502 失败：落定 failed（不套娃），首次提交那 1 次也不退回 0（新交题仍 429）
    execute(
        db,
        load,
        lambda _m: BrokenGateway(),
        live_redis,
        2,
        "worker-b",
    )
    settled_detail = runs.get_run(db, OWNER, capped_run)
    assert (settled_detail["status"], len(settled_detail["attempts"])) == ("failed", 2)
    assert runs.count_recent_attempts(db, OWNER) == 1
    with pytest.raises(runs.QuotaExceeded):
        runs.create_run(db, OWNER, "k-over", "Q2", None, "num", "DeepSeek", hourly_limit=1)

    # 2) 错误属于 401 / 等牌超时 / 未确认退牌：一律不触发自动重试
    unreleased_timeout = LLMTimeout("180s cap with unknown slot state")
    unreleased_timeout._slot_not_released = True  # type: ignore[attr-defined]
    for attempt_id, permanent_exc in enumerate(
        [gateway_error(401), SlotWaitTimeout("queued 600s"), unreleased_timeout],
        start=3,
    ):
        rid = submit(db, f"k-perm-{attempt_id}")
        llm = FakeLLM([permanent_exc])
        execute(
            db,
            load,
            lambda _m, cur=llm: cur,
            live_redis,
            attempt_id,
            "worker-a",
        )
        detail = runs.get_run(db, OWNER, rid)
        assert (detail["status"], len(detail["attempts"])) == ("failed", 1)
        evs, _ = runs.events_after(db, OWNER, rid, 0)
        fail_ev = next(e for e in evs if e.type == "attempt_failed")
        assert fail_ev.payload["will_retry"] is False


# ---- M4-5：用户点击“停止”取消（8 种时机零后续模型调用、0.5s 断流退牌与取消后重新生成）----


@pytest.mark.parametrize(
    "timing",
    [
        "pending",
        "sent",
        "loading",
        "waiting_slot",
        "streaming",
        "silent_first_byte",
        "composing",
        "already_finished",
    ],
)
def test_cancel_run_across_all_eight_timings_stops_cleanly_and_releases_slot(
    db, load, live_redis, monkeypatch, timing
):
    """M4-5 全时机取消验证：覆盖待发、已发未领、加载资料、排队等名额、流式思考、静默等首包、
    撰写回答、已结束 8 种时机——取消后零后续模型调用、<= 1s 内断流并归还 Redis 名额、
    不触发接管或自动重试、配额不退还，且取消后可立即重新生成跑完。"""
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 0.04)

    prefix = f"test:cancel_{timing}:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    run_id = submit(db, f"k-cancel-{timing}")
    # 预置标题使流式/静默套接字测试专注于当前阶段连接，不被并行理解抢占唯一测试名额
    with Session(db) as session, session.begin():
        session.execute(update(Run).where(Run.id == run_id).values(title="甲公司营收"))
    assert runs.count_recent_attempts(db, OWNER) == 1

    try:
        if timing == "pending":
            assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == ("cancelled", True)
            published: list[int] = []
            assert dispatch_once(db, published.append, CAPACITY) == 0
            llm = FakeLLM([call("finalize", answers=["120.5"])])
            execute(db, load, lambda _m: llm, live_redis, 1, "worker-a", semaphore=sem)
            assert llm.requests == []

        elif timing == "sent":
            published = []
            assert dispatch_once(db, published.append, CAPACITY) == 1
            assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == ("cancelled", True)
            llm = FakeLLM([call("finalize", answers=["120.5"])])
            execute(db, load, lambda _m: llm, live_redis, 1, "worker-a", semaphore=sem)
            assert llm.requests == []

        elif timing == "loading":
            in_load = threading.Event()
            release_load = threading.Event()

            def slow_load():
                in_load.set()
                release_load.wait(timeout=3.0)
                return load()

            llm = FakeLLM([call("finalize", answers=["120.5"])])
            t = threading.Thread(
                target=execute,
                args=(db, slow_load, lambda _m: llm, live_redis, 1, "worker-a"),
                kwargs={"semaphore": sem},
                daemon=True,
            )
            t.start()
            assert in_load.wait(timeout=2.0)
            assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == ("cancelled", True)
            release_load.set()
            t.join(timeout=2.0)
            assert not t.is_alive()
            assert llm.requests == []

        elif timing == "waiting_slot":
            blocker = sem.try_acquire("DeepSeek")
            assert blocker is not None
            llm = FakeLLM([call("finalize", answers=["120.5"])])
            t = threading.Thread(
                target=execute,
                args=(db, load, lambda _m: llm, live_redis, 1, "worker-a"),
                kwargs={"semaphore": sem},
                daemon=True,
            )
            try:
                t.start()
                deadline = time.monotonic() + 2.0
                while runs.get_run(db, OWNER, run_id)["status"] != "running":
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
                time.sleep(0.05)
                t0 = time.monotonic()
                assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == (
                    "cancelled",
                    True,
                )
                t.join(timeout=1.5)
                assert not t.is_alive()
                assert time.monotonic() - t0 < 1.0
                assert llm.requests == []
            finally:
                sem.release("DeepSeek", blocker)

        elif timing in ("streaming", "silent_first_byte"):
            ready = threading.Event()
            client_closed = threading.Event()
            stop_srv = threading.Event()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]

            def gateway() -> None:
                try:
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(4096)
                        if timing == "streaming":
                            chunk = json.dumps(
                                {
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {"reasoning": "思考一半…"},
                                            "finish_reason": None,
                                        }
                                    ]
                                },
                                ensure_ascii=False,
                            ).encode("utf-8")
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                                + b"data: "
                                + chunk
                                + b"\n\n"
                            )
                        ready.set()
                        conn.settimeout(0.1)
                        while not stop_srv.is_set():
                            try:
                                if conn.recv(256) == b"":
                                    client_closed.set()
                                    break
                            except TimeoutError:
                                continue
                            except OSError:
                                client_closed.set()
                                break
                finally:
                    srv.close()

            srv_t = threading.Thread(target=gateway, daemon=True)
            srv_t.start()
            client = OpenAICompatibleClient(
                f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=60.0
            )
            t = threading.Thread(
                target=execute,
                args=(db, load, lambda _m: client, live_redis, 1, "worker-a"),
                kwargs={"semaphore": sem},
                daemon=True,
            )
            try:
                t.start()
                assert ready.wait(timeout=2.0)
                assert live_redis.zcard(f"{prefix}DeepSeek") == 1
                t0 = time.monotonic()
                assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == (
                    "cancelled",
                    True,
                )
                t.join(timeout=2.0)
                assert not t.is_alive()
                assert time.monotonic() - t0 < 0.9  # Redis 广播 + 0.5s 分片轮询亚秒级断流
                assert client_closed.wait(timeout=0.5)
                assert live_redis.zcard(f"{prefix}DeepSeek") == 0
            finally:
                stop_srv.set()
                client.close()
                srv_t.join(timeout=2.0)

        elif timing == "composing":
            ready = threading.Event()
            client_closed = threading.Event()
            stop_srv = threading.Event()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]

            def compose_gateway() -> None:
                try:
                    conn, _ = srv.accept()
                    with conn:
                        conn.recv(4096)
                        chunk = json.dumps(
                            {
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": "半截回答…"},
                                        "finish_reason": None,
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                            + b"data: "
                            + chunk
                            + b"\n\n"
                        )
                        ready.set()
                        conn.settimeout(0.1)
                        while not stop_srv.is_set():
                            try:
                                if conn.recv(256) == b"":
                                    client_closed.set()
                                    break
                            except TimeoutError:
                                continue
                            except OSError:
                                client_closed.set()
                                break
                finally:
                    srv.close()

            srv_t = threading.Thread(target=compose_gateway, daemon=True)
            srv_t.start()
            real_compose = OpenAICompatibleClient(
                f"http://127.0.0.1:{port}/v1", "DeepSeek", total_timeout=60.0
            )

            class RealStreamComposeLLM(FakeLLM):
                """主循环走 FakeLLM 快速交卷，compose() 走真实 TCP 流验证取消广播真能断流退牌。"""

                def complete(self, messages, max_tokens, on_delta=None):
                    return real_compose.complete(messages, max_tokens, on_delta=on_delta)

            llm = RealStreamComposeLLM([
                call("search_docs", query="甲公司"),
                call("finalize", answers=["120.5"]),
            ])
            t = threading.Thread(
                target=execute,
                args=(db, load, lambda _m: llm, live_redis, 1, "worker-a"),
                kwargs={"semaphore": sem},
                daemon=True,
            )
            try:
                t.start()
                assert ready.wait(timeout=2.0)
                assert live_redis.zcard(f"{prefix}DeepSeek") == 1
                t0 = time.monotonic()
                assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == (
                    "cancelled",
                    True,
                )
                t.join(timeout=2.0)
                assert not t.is_alive()
                assert time.monotonic() - t0 < 0.9
                assert client_closed.wait(timeout=0.5)
                assert live_redis.zcard(f"{prefix}DeepSeek") == 0
            finally:
                stop_srv.set()
                real_compose.close()
                srv_t.join(timeout=2.0)

        elif timing == "already_finished":
            llm = FakeLLM(
                [call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])],
                compose="已完成回答。",
            )
            execute(db, load, lambda _m: llm, live_redis, 1, "worker-a", semaphore=sem)
            assert runs.cancel_run(db, OWNER, run_id, live_redis=live_redis) == (
                "completed",
                False,
            )
            assert runs.get_run(db, OWNER, run_id)["status"] == "completed"
            return

        # 对前 7 种活动期取消统一核验：落定 cancelled、无自动重试、不补投、配额不退、可重新生成
        detail = runs.get_run(db, OWNER, run_id)
        assert detail["status"] == "cancelled"
        assert len(detail["attempts"]) == 1
        assert detail["attempts"][0]["status"] == "cancelled"
        assert lease.requeue_expired_leases(db) == ([], [])
        assert runs.count_recent_attempts(db, OWNER) == 1
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0

        new_no = runs.regenerate(db, OWNER, run_id)
        assert new_no == 2
        regen_llm = FakeLLM(
            [call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])],
            compose="重新生成完成。",
        )
        execute(db, load, lambda _m: regen_llm, live_redis, 2, "worker-b", semaphore=sem)
        after_regen = runs.get_run(db, OWNER, run_id)
        assert after_regen["status"] == "completed"
        assert [a["status"] for a in after_regen["attempts"]] == ["cancelled", "completed"]
    finally:
        live_redis.delete(f"{prefix}DeepSeek")


# ---- M4-6：7 大故障注入全链路总检补强（毒任务 4 代全链路封顶 + 取消等锁穿插自动重试）----


def test_poison_worker_crashing_across_four_epochs_settles_as_worker_lost_without_auto_retry(
    db, load, live_redis
):
    """故障注入 #7 全链路版：一跑第 1 步就崩溃的毒任务经 dispatcher 派发、经历首次 + 3 次接管
    （epoch 1 -> 2 -> 3 -> 4）全部过期后，巡检判 failed(worker_lost)，不再派单也不自动重试。"""
    run_id = submit(db, "k-poison-e2e")
    published: list[int] = []

    class ProcessCrash(BaseException):
        pass

    def crash(_on_delta):
        raise ProcessCrash

    for gen in range(1, 5):
        assert dispatch_once(db, published.append, CAPACITY) == 1
        # 第 1 代跑完第 0 步存下断点后在第 1 步崩溃；第 2~4 代从断点接管第 1 步，一跑就再次崩溃
        poison_llm = FakeLLM(
            [call("search_docs", query="甲公司"), crash] if gen == 1 else [crash]
        )
        with pytest.raises(ProcessCrash):
            execute(
                db,
                load,
                lambda _m, cur=poison_llm: cur,
                live_redis,
                1,
                f"worker-{gen}",
            )
        if gen >= 2:
            # 确认第 2~4 代确实从第 0 步断点续跑（最后一条消息是第 0 步工具结果）
            assert poison_llm.requests[0]["messages"][-1]["role"] == "tool"
        with Session(db) as session, session.begin():
            session.execute(
                update(Attempt)
                .where(Attempt.id == 1)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=5))
            )
        requeued, failed = lease.requeue_expired_leases(db)
        if gen < 4:
            assert (requeued, failed) == ([1], [])
        else:
            assert (requeued, failed) == ([], [1])

    assert published == [1, 1, 1, 1]
    assert dispatch_once(db, published.append, CAPACITY) == 0
    detail = runs.get_run(db, OWNER, run_id)
    assert (detail["status"], len(detail["attempts"])) == ("failed", 1)
    assert detail["attempts"][0]["error"] == "worker_lost"
    assert [s["step_no"] for s in detail["attempts"][0]["steps"]] == [0]


def test_cancel_waiting_on_attempt_lock_during_auto_retry_loops_and_cancels_new_retry(
    db, monkeypatch
):
    """跨阶段交错（M4-4 × M4-5）：cancel_run(attempt_no=1) 等 Attempt 1 的 FOR UPDATE 锁期间，
    持锁的 lease.fail 同事务将 Attempt 1 标为 failed 并新建了 Attempt 2(trigger='retry') ->
    cancel_run 拿锁后循环重查发现更新的 Attempt 2，顺移锁住并一并取消，绝不留下后台孤儿重试。"""
    run_id = submit(db, "k-cancel-lock-race")
    held = lease.claim(db, 1, "worker-a")
    assert held is not None

    fail_locked_attempt1 = threading.Event()
    allow_fail_commit = threading.Event()
    fail_backend_pid: list[int] = []
    orig_enqueue = lease._enqueue_attempt

    def paused_enqueue(session, *args, **kwargs):
        res = orig_enqueue(session, *args, **kwargs)
        # 记下当前持有 Attempt 1 行锁的 PG 会话 PID，确保等 cancel_run 真的阻塞在该锁上再放行提交
        pid = session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        fail_backend_pid.append(pid)
        fail_locked_attempt1.set()
        allow_fail_commit.wait(timeout=3.0)
        return res

    monkeypatch.setattr(lease, "_enqueue_attempt", paused_enqueue)

    t_fail = threading.Thread(
        target=lambda: lease.fail(db, held, "llm_http_502", retry_model="GLM"),
        daemon=True,
    )
    t_fail.start()
    assert fail_locked_attempt1.wait(timeout=2.0)

    cancel_out: list[tuple[str, bool]] = []
    t_cancel = threading.Thread(
        target=lambda: cancel_out.append(runs.cancel_run(db, OWNER, run_id, attempt_no=1)),
        daemon=True,
    )
    t_cancel.start()
    wait_deadline = time.monotonic() + 2.0
    blocked_on_attempt1 = False
    while time.monotonic() < wait_deadline:
        with db.connect() as conn:
            waiters = conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": fail_backend_pid[0]},
            )
        if waiters and waiters > 0:
            blocked_on_attempt1 = True
            break
        time.sleep(0.01)
    assert blocked_on_attempt1 is True
    allow_fail_commit.set()

    t_fail.join(timeout=2.0)
    t_cancel.join(timeout=2.0)
    assert not t_fail.is_alive() and not t_cancel.is_alive()
    assert cancel_out == [("cancelled", True)]

    detail = runs.get_run(db, OWNER, run_id)
    assert detail["status"] == "cancelled"
    assert [(a["attempt_no"], a["trigger"], a["status"]) for a in detail["attempts"]] == [
        (1, "submit", "failed"),
        (2, "retry", "cancelled"),
    ]


def test_cancel_while_waiting_on_understanding_exits_fast_or_fires_stuck_kill_when_wedged(
    db, load, live_redis, monkeypatch
):
    """M4 审查 P1 回归：主线程在 finalize -> suspend_phase() 等待后台理解题目期间用户点击取消：
    1. 常规排队：后台理解在等 Redis 模型名额时，取消后主线程与后台线程 <1s 内退出，不触发强退；
    2. 极端死锁：后台理解僵死在不可中断的 save_understanding 里（此时主线程已清掉 _phase_name），
       取消后主线程立即放弃撰写，且监督者在满 STUCK_GRACE_SECONDS 后触发 on_stuck_kill 回收槽位。"""
    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.025)
    monkeypatch.setattr(lease, "RENEW_EVERY_SECONDS", 0.075)
    monkeypatch.setattr(lease, "STUCK_GRACE_SECONDS", 0.15)
    monkeypatch.setattr(semaphore_mod, "POLL_MIN_SECONDS", 0.02)
    monkeypatch.setattr(semaphore_mod, "POLL_MAX_SECONDS", 0.04)

    # 1) 常规排队：后台理解等唯一模型名额，主线程进 suspend_phase 等结果 -> 取消后快退且零强杀
    prefix = f"test:cancel_und:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=1, prefix=prefix)
    run_normal = submit(db, "k-cancel-und-queued", answer_format=None)
    normal_kills: list[bool] = []
    blocker_held: list[str] = []
    und_gate = threading.Event()
    orig_suspend = lease.LeaseKeeper.suspend_phase
    orig_understand_fn = worker_mod.understand

    def delayed_understand(llm_arg, question_arg):
        # 等主循环跑完两步借还名额并把外部名额锁住后，后台理解再去抢这张唯一名额
        und_gate.wait(timeout=3.0)
        return orig_understand_fn(llm_arg, question_arg)

    try:
        entered_wait_1 = threading.Event()

        @contextlib.contextmanager
        def observe_suspend_1(self):
            with orig_suspend(self):
                # 主线程已跨过两次 chat() 借牌，此时占住唯一名额并放行后台理解去排队等名额
                tok = sem.try_acquire("DeepSeek")
                assert tok is not None
                blocker_held.append(tok)
                und_gate.set()
                entered_wait_1.set()
                yield

        monkeypatch.setattr(lease.LeaseKeeper, "suspend_phase", observe_suspend_1)
        monkeypatch.setattr(worker_mod, "understand", delayed_understand)

        llm_1 = FakeLLM(
            [call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])],
            understand=UNDERSTOOD,
            compose="绝不该执行撰写",
        )
        t1 = threading.Thread(
            target=execute,
            args=(db, load, lambda _m: llm_1, live_redis, 1, "worker-normal"),
            kwargs={"semaphore": sem, "on_stuck_kill": lambda: normal_kills.append(True)},
            daemon=True,
        )
        t1.start()
        assert entered_wait_1.wait(timeout=2.0)
        time.sleep(0.05)  # 让后台理解进入信号量排队等待
        t0 = time.monotonic()
        assert runs.cancel_run(db, OWNER, run_normal, attempt_no=1, live_redis=live_redis) == (
            "cancelled",
            True,
        )
        t1.join(timeout=1.5)
        assert not t1.is_alive()
        assert time.monotonic() - t0 < 0.5
        assert normal_kills == []
        assert llm_1.completions == []  # 既未调理解模型，也未进 compose
    finally:
        for tok in blocker_held:
            sem.release("DeepSeek", tok)
        live_redis.delete(f"{prefix}DeepSeek")

    # 2) 极端死锁：后台理解调完模型后卡死在 save_understanding 里；主线程处于 suspend_phase
    monkeypatch.setattr(worker_mod, "understand", orig_understand_fn)
    run_wedged = submit(db, "k-cancel-und-wedged", answer_format=None)
    save_blocked = threading.Event()
    entered_wait_2 = threading.Event()
    release_save = threading.Event()
    stuck_killed = threading.Event()
    orig_save = lease.save_understanding

    @contextlib.contextmanager
    def observe_suspend_2(self):
        with orig_suspend(self):
            entered_wait_2.set()
            yield

    def wedged_save(*args, **kwargs):
        save_blocked.set()
        release_save.wait(timeout=4.0)
        return orig_save(*args, **kwargs)

    def fake_kill_wedged() -> None:
        stuck_killed.set()
        release_save.set()  # 测试进程不真调 os._exit，记录强杀触发后放行阻塞线程收尾

    monkeypatch.setattr(lease.LeaseKeeper, "suspend_phase", observe_suspend_2)
    monkeypatch.setattr(lease, "save_understanding", wedged_save)

    llm_2 = FakeLLM(
        [call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])],
        understand=UNDERSTOOD,
        compose="绝不该执行撰写",
    )
    t2 = threading.Thread(
        target=execute,
        args=(db, load, lambda _m: llm_2, live_redis, 2, "worker-wedged"),
        kwargs={"on_stuck_kill": fake_kill_wedged},
        daemon=True,
    )
    try:
        t2.start()
        assert save_blocked.wait(timeout=2.0)
        assert entered_wait_2.wait(timeout=2.0)
        assert runs.cancel_run(db, OWNER, run_wedged, attempt_no=1, live_redis=live_redis) == (
            "cancelled",
            True,
        )
        # 在缩短后的 0.15s 强退宽限期内准时触发 on_stuck_kill（不再因 suspend 清空阶段而漏杀）
        assert stuck_killed.wait(timeout=0.8)
        t2.join(timeout=2.0)
        assert not t2.is_alive()
        assert llm_2.completions == ["understand"]  # 主线程在 finalize 即中断，未进入 compose
        assert runs.get_run(db, OWNER, run_wedged)["status"] == "cancelled"
    finally:
        release_save.set()
        t2.join(timeout=2.0)


def test_worker_persists_llm_calls_across_understand_protocol_repair_retries_and_compose(
    db, load, live_redis, monkeypatch
):
    """M5-2 全链路调用账本集成测试：
    一道题同时经历后台理解（非流式）、无工具协议修复轮（不在 steps 里）、正常工具步、
    同一步先遇 429（http_retry 0->1）再遇缺 [DONE] 断流触发单轮重做（turn_retry 0->1）、
    以及撰写回答。核验全部 7 次真实 HTTP 请求的阶段、轮次、双层重试序号、TTFT 与 Token。"""
    from margin import understand as understand_mod

    monkeypatch.setattr(semaphore_mod, "RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr(semaphore_mod, "RETRY_JITTER_SECONDS", 0.0)
    prefix = f"test:m5_ledger:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=2, prefix=prefix)
    run_id = submit(db, "k-m5-full-ledger", answer_format=None)

    def sse_body(delta_obj: dict, usage: dict | None = None, *, done: bool = True) -> bytes:
        choice_chunk = {"choices": [{"index": 0, "delta": delta_obj, "finish_reason": None}]}
        lines = [f"data: {json.dumps(choice_chunk, ensure_ascii=False)}\n\n"]
        if usage is not None:
            lines.append(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n")
        if done:
            lines.append("data: [DONE]\n\n")
        return "".join(lines).encode()

    def tool_delta(call_id: str, name: str, args: dict) -> dict:
        return {
            "reasoning": f"准备调用{name}",
            "tool_calls": [
                {
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        }

    chat_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chat_calls
        payload = json.loads(request.content)
        sys_prompt = payload["messages"][0]["content"]
        if sys_prompt == understand_mod.PROMPT:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": UNDERSTOOD}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 42, "completion_tokens": 18},
                },
            )
        if sys_prompt == compose.PROMPT:
            return httpx.Response(
                200,
                content=sse_body(
                    {"content": "甲公司2023年营业收入为120.50亿元。"},
                    {"prompt_tokens": 95, "completion_tokens": 14},
                ),
                headers={"content-type": "text/event-stream"},
            )

        chat_calls += 1
        if chat_calls == 1:
            # turn=0：没调工具，触发协议修复空轮（不会写入 steps，但必须记入 llm_calls）
            return httpx.Response(
                200,
                content=sse_body(
                    {"content": "我先看一下"}, {"prompt_tokens": 200, "completion_tokens": 6}
                ),
                headers={"content-type": "text/event-stream"},
            )
        if chat_calls == 2:
            # turn=1：正常调用 search_docs
            return httpx.Response(
                200,
                content=sse_body(
                    tool_delta("c1", "search_docs", {"query": "甲公司 2023 营业收入"}),
                    {"prompt_tokens": 240, "completion_tokens": 22},
                ),
                headers={"content-type": "text/event-stream"},
            )
        if chat_calls == 3:
            # turn=2, turn_retry=0, http_retry=0：网关 429
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        if chat_calls == 4:
            # turn=2, turn_retry=0, http_retry=1：吐出首字后未发 usage 与 [DONE] 断流
            return httpx.Response(
                200,
                content=sse_body({"reasoning": "半截断流"}, usage=None, done=False),
                headers={"content-type": "text/event-stream"},
            )
        # turn=2, turn_retry=1, http_retry=0：单轮原地重做成功 finalize
        return httpx.Response(
            200,
            content=sse_body(
                tool_delta("c2", "finalize", {"answers": ["120.5"]}),
                {"prompt_tokens": 310, "completion_tokens": 20},
            ),
            headers={"content-type": "text/event-stream"},
        )

    def make_mock_client(model_name: str) -> OpenAICompatibleClient:
        client = OpenAICompatibleClient("http://gateway/v1", model_name)
        client.http = httpx.Client(
            base_url="http://gateway/v1", transport=httpx.MockTransport(handler)
        )
        return client

    try:
        execute(db, load, make_mock_client, live_redis, 1, "worker-ledger", semaphore=sem)

        detail = runs.get_run(db, OWNER, run_id)
        assert detail["status"] == "completed"
        assert [s["turn"] for s in detail["attempts"][0]["steps"]] == [1, 2]

        with Session(db) as session:
            rows = session.scalars(
                select(LLMCall)
                .where(LLMCall.attempt_id == 1)
                .order_by(LLMCall.started_at.asc(), LLMCall.id.asc())
            ).all()

        assert len(rows) == 7
        assert all(r.lease_epoch == 1 and r.model == "DeepSeek" for r in rows)
        by_purpose = [r for r in rows if r.purpose != "understand"]
        und = [r for r in rows if r.purpose == "understand"]
        assert len(und) == 1
        assert (und[0].step_no, und[0].first_token_ms, und[0].prompt_tokens, und[0].status) == (
            None, None, 42, "ok",
        )
        summary = [
            (r.purpose, r.step_no, r.turn_retry, r.http_retry, r.status, r.prompt_tokens)
            for r in by_purpose
        ]
        assert summary == [
            ("harness", 0, 0, 0, "ok", 200),
            ("harness", 1, 0, 0, "ok", 240),
            ("harness", 2, 0, 0, "llm_http_429", None),
            ("harness", 2, 0, 1, "LLMIncompleteStream", None),
            ("harness", 2, 1, 0, "ok", 310),
            ("compose", None, 0, 0, "ok", 95),
        ]
        # 断流的那次调用（http_retry=1）虽缺 usage，但已吐出首字，必须保留实测 TTFT
        dropped = [r for r in by_purpose if r.status == "LLMIncompleteStream"][0]
        assert dropped.first_token_ms is not None
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0
    finally:
        live_redis.delete(f"{prefix}DeepSeek")


def test_late_llm_calls_still_append_after_cancel_takeover_and_parallel_understand_abort(
    db, load, live_redis, monkeypatch
):
    """M5-2 失权后迟到记账（P1-1）：
    1. 流式已出首字后用户点击停止（epoch 升到 2）：原 worker 断流退牌后仍能追加 epoch=1 失败调用；
    2. 旧 worker 被新 worker 接管后迟到退出：旧 worker 不能改步骤，但能追加已发生的 epoch=1 调用；
    3. 主线程报错快速退出、唤醒尚在读流的后台理解线程：主线程与后台理解两条调用均落库。"""
    from margin import understand as understand_mod

    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.03)
    monkeypatch.setattr(lease, "RENEW_EVERY_SECONDS", 0.06)
    prefix = f"test:m5_late:{secrets.token_hex(4)}:"
    sem = ModelSemaphore(live_redis, default_limit=3, prefix=prefix)

    # ---- 场景 1：已吐首字后用户点“停止” ----
    # 预填标题关闭后台理解线程，确保 first_token_sent 100% 来自主循环的流式输出
    run_cancel = submit(db, "k-m5-cancel-stream")
    with Session(db) as session, session.begin():
        session.execute(update(Run).where(Run.id == run_cancel).values(title="甲公司营收"))
    first_token_sent = threading.Event()
    release_cancel_stream = threading.Event()

    class HoldAfterFirstToken(httpx.SyncByteStream):
        def __iter__(self):
            first = {
                "choices": [{"index": 0, "delta": {"reasoning": "正在思考"}, "finish_reason": None}]
            }
            yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n".encode()
            first_token_sent.set()
            release_cancel_stream.wait(timeout=3.0)

    def cancel_client(model_name: str) -> OpenAICompatibleClient:
        c = OpenAICompatibleClient("http://gateway/v1", model_name)
        c.http = httpx.Client(
            base_url="http://gateway/v1",
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    stream=HoldAfterFirstToken(),
                    headers={"content-type": "text/event-stream"},
                )
            ),
        )
        return c

    t_cancel = threading.Thread(
        target=execute,
        args=(db, load, cancel_client, live_redis, 1, "worker-cancel"),
        kwargs={"semaphore": sem},
        daemon=True,
    )
    try:
        t_cancel.start()
        assert first_token_sent.wait(timeout=2.0)
        assert runs.cancel_run(db, OWNER, run_cancel, attempt_no=1, live_redis=live_redis) == (
            "cancelled", True,
        )
        release_cancel_stream.set()
        t_cancel.join(timeout=2.0)
        assert not t_cancel.is_alive()

        with Session(db) as session:
            att1 = session.get(Attempt, 1)
            assert att1 is not None and att1.status == "cancelled" and att1.lease_epoch == 2
            calls1 = session.scalars(
                select(LLMCall).where(LLMCall.attempt_id == 1, LLMCall.purpose == "harness")
            ).all()
        assert len(calls1) == 1
        assert calls1[0].lease_epoch == 1
        assert calls1[0].status in ("LeaseLost", "LLMIncompleteStream")
        assert calls1[0].first_token_ms is not None
    finally:
        release_cancel_stream.set()
        t_cancel.join(timeout=2.0)

    # ---- 场景 2：旧 worker 被新 worker 接管后迟到返回 ----
    # 预填标题避免后台 save_understanding 并发续租干扰这里的接管时序（并行理解在场景 3 单独测）
    monkeypatch.setattr(lease, "RENEW_EVERY_SECONDS", 2.0)
    run_takeover = submit(db, "k-m5-takeover-ledger")
    with Session(db) as session, session.begin():
        session.execute(update(Run).where(Run.id == run_takeover).values(title="甲公司营收"))
    old_in_llm = threading.Event()
    unblock_old = threading.Event()

    class SlowOldWorkerLLM:
        def chat(self, messages, tools, max_tokens, tool_choice, on_delta=None):
            old_in_llm.set()
            unblock_old.wait(timeout=4.0)
            return call("search_docs", query="旧worker不应写入步骤")

        def complete(self, messages, max_tokens, on_delta=None):
            return say(UNDERSTOOD)

    t_old = threading.Thread(
        target=execute,
        args=(db, load, lambda _m: SlowOldWorkerLLM(), live_redis, 2, "worker-old"),
        kwargs={"semaphore": sem},
        daemon=True,
    )
    try:
        t_old.start()
        assert old_in_llm.wait(timeout=2.0)
        # 模拟旧 worker 租约过期，新 worker 抢先接管（epoch=2）并完成全题
        with Session(db) as session, session.begin():
            session.execute(
                update(Attempt)
                .where(Attempt.id == 2)
                .values(lease_until=func.now() - timedelta(seconds=10))
            )
        new_llm = FakeLLM(
            [call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])],
            understand=UNDERSTOOD,
            compose="接管完成回答",
        )
        execute(db, load, lambda _m: new_llm, live_redis, 2, "worker-new", semaphore=sem)
        unblock_old.set()
        t_old.join(timeout=2.0)
        assert not t_old.is_alive()

        detail_tk = runs.get_run(db, OWNER, run_takeover)
        assert detail_tk["status"] == "completed"
        first_arg = detail_tk["attempts"][0]["steps"][0]["arguments"]
        assert first_arg == '{"query": "甲公司"}'
        with Session(db) as session:
            non_und_epochs = session.scalars(
                select(LLMCall.lease_epoch)
                .where(LLMCall.attempt_id == 2, LLMCall.purpose != "understand")
                .order_by(LLMCall.id.asc())
            ).all()
        # 旧 worker 的 1 次主循环 + 新 worker 的 2 步主循环 + 1 次 compose
        assert non_und_epochs.count(1) == 1 and non_und_epochs.count(2) == 3
    finally:
        unblock_old.set()
        t_old.join(timeout=2.0)

    # ---- 场景 3：主线程 401 秒败，后台理解线程正在响应途中迟到退出 ----
    submit(db, "k-m5-parallel-fail", answer_format=None)
    und_started = threading.Event()

    def parallel_fail_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["messages"][0]["content"] == understand_mod.PROMPT:
            und_started.set()
            time.sleep(0.08)
            und_body = {"choices": [{"message": {"content": UNDERSTOOD}, "finish_reason": "stop"}]}
            return httpx.Response(200, json=und_body)
        und_started.wait(timeout=1.0)
        return httpx.Response(401)

    def fail_client(model_name: str) -> OpenAICompatibleClient:
        c = OpenAICompatibleClient("http://gateway/v1", model_name)
        c.http = httpx.Client(
            base_url="http://gateway/v1", transport=httpx.MockTransport(parallel_fail_handler)
        )
        return c

    try:
        execute(db, load, fail_client, live_redis, 3, "worker-pfail", semaphore=sem)
        with Session(db) as session:
            calls3 = session.scalars(
                select(LLMCall).where(LLMCall.attempt_id == 3).order_by(LLMCall.purpose.asc())
            ).all()
        assert [c.purpose for c in calls3] == ["harness", "understand"]
        assert calls3[0].status == "llm_http_401"
        assert calls3[1].status in ("LLMCallAborted", "ok")
        assert live_redis.zcard(f"{prefix}DeepSeek") == 0
    finally:
        live_redis.delete(f"{prefix}DeepSeek")


def test_one_stuck_thread_stops_all_threads_and_nobody_can_renew_again(db, monkeypatch):
    """深度调研有几个线程：一个卡住，整次执行都要停下交给别人。
    这时另一个线程刚好提交一步，不能把已经交出去的租约又续上，否则别人要多等 90 秒。"""
    monkeypatch.setattr(lease, "SUPERVISOR_EVERY_SECONDS", 0.02)
    submit(db)
    held = lease.claim(db, 1, "worker-a")
    keeper = lease.LeaseKeeper(db, held)
    release = threading.Event()

    def stuck() -> None:
        with keeper.phase("llm", 0.05):
            release.wait(timeout=5)

    with keeper:
        thread = threading.Thread(target=stuck)
        thread.start()
        with keeper.phase("tool", 60):  # 主线程一切正常
            assert keeper.lost.wait(timeout=2)
        with pytest.raises(lease.LeaseLost):
            keeper.check_stop()
        release.set()
        thread.join()
    with pytest.raises(lease.LeaseLost):
        lease.commit_step(db, held, Step(0, 0, None, "compute", "{}", {"ok": True}, 0.0, {}))

    assert lease.requeue_expired_leases(db) == ([1], [])  # 不用等 90 秒，马上就能换人
    taken = lease.claim(db, 1, "worker-b")
    with Session(db) as session:
        assert (taken.epoch, session.get(Attempt, 1).takeovers) == (held.epoch + 2, 1)
