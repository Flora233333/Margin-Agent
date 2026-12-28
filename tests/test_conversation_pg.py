"""多轮问答的集成测试（真实 PostgreSQL、假模型）：带上前面的上下文、能不能追问的规则。"""

import dataclasses
import threading

import pytest
from fakes import FakeLLM, call
from sqlalchemy import select
from sqlalchemy.orm import Session

from margin import conversation, runs
from margin.models import Attempt, Step
from margin.worker import execute

pytestmark = pytest.mark.integration

OWNER = 1
BLOCK = {"doc_id": "jia_2023", "block_id": "jia_2023_b0001"}
ANSWERED = [
    call("search_docs", query="甲公司 2023 营业收入"),
    call("read_section", **BLOCK),
    call("cite", quote="实现营业收入120.5亿元", **BLOCK),
    call("finalize", answers=["120.5"]),
]


@pytest.fixture
def ask(db, corpus, retriever, live_redis):
    """执行第 n 个 attempt，返回这次用的假模型。"""
    def run(attempt_id, script, compose="营业收入为120.50亿元[1]。", model="multi_tool"):
        llm = FakeLLM(script, compose=compose, understand=(
            '{"title": "甲公司 2023 年营业收入", "label": null, "answer_format": "num"}'))
        execute(db, lambda: (corpus, retriever), lambda _m: llm, live_redis, attempt_id, "w",
                harness_version_of=lambda _m: model)
        return llm
    return run


def first_round(db, ask, **options):
    run_id, _ = runs.create_run(db, OWNER, "k1", "甲公司2023年营业收入是多少？", None, None,
                                "DeepSeek")
    ask(1, ANSWERED, **options)
    return run_id


def test_follow_up_carries_the_whole_context_and_can_cite_what_was_read_before(db, ask):
    """追问“净利润呢”：前一轮的问题、工具结果、回答都在前面；读过的段落不用再读就能引用；
    引用重新从 [1] 编号；标题沿用第一轮的，不再理解一次题目。"""
    first = first_round(db, ask)
    second, _ = runs.follow_up(db, OWNER, "k2", first, "净利润呢？")
    llm = ask(2, [
        call("cite", quote="归属于母公司股东的净利润8.2亿元", **BLOCK),
        call("finalize", answers=["8.2亿元"]),
    ], compose="净利润为8.2亿元[1]。")

    messages = llm.requests[0]["messages"]
    assert [m["role"] for m in messages] == [
        "system", "user", *["assistant", "tool"] * 4, "assistant", "user"]
    assert messages[1]["content"] == "甲公司2023年营业收入是多少？"
    assert (messages[-2]["content"], messages[-1]["content"]) == (
        "营业收入为120.50亿元[1]。", "净利润呢？")
    # 写回答接在同一个对话后面：查资料时看过的都在，只多了交卷的结果和最后的写作要求
    writing = llm.last_messages
    assert writing[:len(messages)] == messages
    assert [m["role"] for m in writing[len(messages):]] == ["assistant", "tool"] * 2 + ["user"]
    assert "[1] jia_2023 · jia_2023_b0001" in writing[-1]["content"]

    detail = runs.get_run(db, OWNER, second)
    assert detail["title"] == "甲公司 2023 年营业收入"
    assert llm.completions == ["compose"]
    assert detail["attempts"][0]["final"]["written"]["citations"] == [1]
    assert [r["run_id"] for r in detail["rounds"]] == [first, second]
    # 左栏一个对话一行
    assert [(r["id"], r["status"]) for r in runs.list_runs(db, OWNER, 50)] == [(first, "completed")]


def test_note_in_a_follow_up_keeps_earlier_rounds(db, ask):
    """追问时写笔记压缩：只丢这一轮的搜索结果，前面几轮要留着，否则模型又不知道在问什么了。"""
    first = first_round(db, ask)
    runs.follow_up(db, OWNER, "k2", first, "2022年呢？")
    llm = ask(2, [
        call("search_docs", query="甲公司 2022"),
        call("write_note", note="107.2亿元"),
        call("cite", quote="实现营业收入120.5亿元", **BLOCK),
        call("finalize", answers=["107.2"]),
    ])
    messages = llm.requests[2]["messages"]
    assert messages[1]["content"] == "甲公司2023年营业收入是多少？"
    note = "工作笔记 revision=1：\n107.2亿元"
    assert [m["content"] for m in messages[-2:]] == ["2022年呢？", note]

    # 第三轮带着前两轮
    runs.follow_up(db, OWNER, "k3", first, "差多少？")
    llm = ask(3, [call("cite", quote="实现营业收入120.5亿元", **BLOCK),
                  call("finalize", answers=["13.3"])])
    questions = [m["content"] for m in llm.requests[0]["messages"] if m["role"] == "user"]
    assert questions == ["甲公司2023年营业收入是多少？", "2022年呢？", note, "差多少？"]


def test_after_documents_are_updated_a_follow_up_must_read_again(db, corpus, retriever, live_redis,
                                                                 ask):
    """第一轮之后文档换了新版，同一个段落编号可能是别的内容：不能凭以前读过就引用。"""
    first = first_round(db, ask)
    runs.follow_up(db, OWNER, "k2", first, "净利润呢？")
    llm = FakeLLM([
        call("cite", quote="归属于母公司股东的净利润8.2亿元", **BLOCK),
        call("finalize", answers=["8.2亿元"]),
        call("finalize", answers=["8.2亿元"]),
    ], compose="8.2亿元。")
    updated = dataclasses.replace(corpus, fingerprint="new")
    execute(db, lambda: (updated, retriever), lambda _m: llm, live_redis, 2, "w",
            harness_version_of=lambda _m: "multi_tool")
    with Session(db) as session:
        step = session.scalars(select(Step).where(Step.attempt_id == 2)).first()
    assert (step.tool_name, step.result["ok"]) == ("cite", False)


def test_when_follow_up_or_regenerate_is_refused(db, ask):
    """上一轮没结束、没跑完不能追问；后面有追问了，前面的不能重新生成，否则上下文对不上。"""
    first, _ = runs.create_run(db, OWNER, "k1", "甲公司2023年营业收入是多少？", None, None,
                               "DeepSeek")
    with pytest.raises(runs.ConversationBusy):
        runs.follow_up(db, OWNER, "k2", first, "净利润呢？")
    runs.cancel_run(db, OWNER, first)
    with pytest.raises(runs.ConversationBusy):
        runs.follow_up(db, OWNER, "k2", first, "净利润呢？")

    runs.regenerate(db, OWNER, first)
    ask(2, ANSWERED)
    second, _ = runs.follow_up(db, OWNER, "k2", first, "净利润呢？")
    assert runs.follow_up(db, OWNER, "k2", first, "净利润呢？") == (second, False)
    with pytest.raises(runs.ConversationBusy):
        runs.regenerate(db, OWNER, first)
    with pytest.raises(runs.RunNotFound):  # 对话用第一轮的编号认；别人的对话也一样查不到
        runs.follow_up(db, OWNER, "k3", second, "再问一个")


def test_self_trained_model_does_not_support_follow_up(db, ask):
    """自训模型只训练过单个完整的问题，接着追问会答非所问。"""
    first = first_round(db, ask, model="rc6c")
    assert runs.get_run(db, OWNER, first)["can_follow_up"] is False
    with pytest.raises(runs.ConversationBusy):
        runs.follow_up(db, OWNER, "k2", first, "净利润呢？")


def test_two_tabs_asking_at_the_same_time_only_one_gets_in(db, ask):
    """两个标签页同时追问：只有一个成功，不会出现两个第 2 轮。"""
    first = first_round(db, ask)
    results = []

    def follow(key):
        try:
            results.append(runs.follow_up(db, OWNER, key, first, f"追问 {key}")[1])
        except runs.ConversationBusy:
            results.append("refused")

    threads = [threading.Thread(target=follow, args=(key,)) for key in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(map(str, results)) == ["True", "refused"]


def test_long_history_drops_tool_results_from_the_oldest_round(db):
    """太长时先丢最早一轮的工具调用和结果，两样一起丢；问题和回答留着，最近一轮不动。"""
    def round_(name):
        return [{"role": "user", "content": name},
                {"role": "assistant", "tool_calls": [{"id": name}]},
                {"role": "tool", "tool_call_id": name, "content": "原文" * 100},
                {"role": "assistant", "content": f"{name}的回答"}]

    rounds = [round_("一"), round_("二")]
    trimmed = conversation.trim(rounds, limit=conversation.estimate_tokens(rounds) - 10)
    assert [m["content"] for m in trimmed[0]] == ["一", "一的回答"]
    assert trimmed[1] == rounds[1]


def test_context_is_saved_even_without_an_answer(db, ask):
    """轮数用完没得出结论，也能接着追问：历史最后有一条回答，不会出现两个连着的用户问题。"""
    runs.create_run(db, OWNER, "k1", "甲公司2023年营业收入是多少？", None, None, "DeepSeek")
    ask(1, [call("search_docs", query="甲公司")] * 3)
    with Session(db) as session:
        context = session.get(Attempt, 1).context
    assert context["rounds"][0][-1]["content"] == "（这一轮没有得出结论）"
