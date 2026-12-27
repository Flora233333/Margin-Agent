"""主循环测试：RC6-C 的笔记压缩、思考回灌、各种停止条件，以及崩溃后从断点接着跑。"""

import httpx
import pytest
from fakes import FakeLLM, call, say
from langgraph.checkpoint.memory import InMemorySaver

from margin.graph import run_episode
from margin.graph.build import run_qa
from margin.graph.nodes import EpisodeNodes
from margin.harness import EpisodeStopped
from margin.harness.prompt import (
    PROTOCOL_REPAIR_MESSAGE,
    SYSTEM_PROMPTS,
    format_compacted_status_line,
)
from margin.llm import LLMIncompleteStream, LLMResponse, LLMTimeout
from margin.semaphore import SlotWaitTimeout

TASK = {"question": "甲公司2023年营业收入是多少亿元？", "answer_format": "num"}


def test_happy_path_search_read_note_finalize(make_registry):
    llm = FakeLLM([
        call("search_docs", reasoning="先找甲公司2023年报", query="甲公司 2023 营业收入"),
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
        call("write_note", note="营业收入120.5亿元，来源 jia_2023_b0001"),
        call("finalize", answers=["120.5"]),
    ])
    trace = run_episode(TASK, llm, make_registry(TASK))

    assert trace.violation is None
    assert trace.final["submitted"] == ["120.50"]
    assert [s.tool_name for s in trace.steps] == [
        "search_docs", "read_section", "write_note", "finalize"]


def test_write_note_compacts_context(make_registry):
    """写笔记成功后，下一次请求只剩 [system, 题目, 笔记]，之前的检索和原文都被丢掉。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司 营业收入"),
        call("write_note", note="已找到 jia_2023"),
        call("finalize", answers=["120.5"]),
    ])
    run_episode(TASK, llm, make_registry(TASK))

    after_note = llm.requests[2]["messages"]
    assert [m["role"] for m in after_note] == ["system", "user", "user"]
    assert after_note[2]["content"] == "工作笔记 revision=1：\n已找到 jia_2023"


def test_reasoning_is_replayed_in_history(make_registry):
    """上一轮的思考作为 reasoning_content 出现在下一轮请求里。"""
    llm = FakeLLM([
        call("search_docs", reasoning="我先检索", query="甲公司"),
        call("finalize", answers=["1"]),
    ])
    run_episode(TASK, llm, make_registry(TASK))

    assistant = llm.requests[1]["messages"][2]
    assert assistant["role"] == "assistant"
    assert assistant["reasoning_content"] == "我先检索"


def test_no_tool_call_gets_one_repair_then_stops(make_registry):
    llm = FakeLLM([say("答案是120.5"), say("还是120.5")])
    trace = run_episode(TASK, llm, make_registry(TASK))

    # 第一次没调工具：追加提醒，并强制下一轮调用工具
    assert llm.requests[1]["messages"][-1]["content"] == PROTOCOL_REPAIR_MESSAGE
    assert llm.requests[1]["tool_choice"] == "required"
    # DeepSeek 官方接口收到空的 tool_calls 会返回 400，整道题就失败了
    assert "tool_calls" not in llm.requests[1]["messages"][-2]
    assert trace.violation == "provider_protocol_retry_exhausted"


def test_same_call_same_result_three_times_stops(make_registry):
    llm = FakeLLM([call("search_docs", query="甲公司")] * 3)
    trace = run_episode(TASK, llm, make_registry(TASK))
    assert trace.violation == "duplicate_no_progress"


def test_same_error_three_times_stops(make_registry):
    """同一个错误调用穿插在其他调用之间反复出现，累计 3 次也会停。
    （连续 3 次完全相同的调用会先被 duplicate_no_progress 拦下，见上一个测试。）"""
    bad = call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001")  # 未搜索就读
    llm = FakeLLM([bad, call("compute", expression="1+1"), bad,
                   call("compute", expression="2+2"), bad])
    trace = run_episode(TASK, llm, make_registry(TASK))
    assert trace.violation == "repeated_tool_error"


def test_finalize_format_error_is_retryable(make_registry):
    """答案格式不对时模型可以重交，不会被当成原地打转。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司"),
        call("finalize", answers=["约120亿"]),
        call("finalize", answers=["约120亿"]),
        call("finalize", answers=["约120亿"]),
        call("finalize", answers=["120.5"]),
    ])
    trace = run_episode(TASK, llm, make_registry(TASK))
    assert trace.violation is None
    assert trace.final["submitted"] == ["120.50"]


def test_turn_budget_excludes_write_note(make_registry):
    """max_turns 只计非 write_note 的调用。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司"),
        call("write_note", note="笔记"),
        call("search_docs", query="甲公司 2022"),
    ])
    trace = run_episode(TASK, llm, make_registry(TASK), max_turns=2)
    assert len(trace.steps) == 3
    assert trace.violation == "max_turns"


def test_stream_deltas_are_tagged_with_turn(make_registry):
    """流式模式下，每个思考片段带上轮次，前端据此把它放进对应的步骤卡片。"""
    llm = FakeLLM([
        call("search_docs", reasoning="先检索", query="甲公司"),
        call("finalize", reasoning="可以提交了", answers=["120.5"]),
    ])
    deltas = []
    run_episode(TASK, llm, make_registry(TASK), on_delta=lambda *d: deltas.append(d))

    assert deltas == [(0, "reasoning", "先检索", 0), (1, "reasoning", "可以提交了", 0)]


def test_on_step_receives_each_step_as_it_completes(make_registry):
    """worker 靠 on_step 逐步落库：每一步工具执行完立刻回调，且带上这一轮的 token 用量。"""
    script = [
        call("search_docs", query="甲公司 营业收入"),
        call("finalize", answers=["120.5"]),
    ]
    script[0].usage = {"prompt_tokens": 900, "completion_tokens": 40}
    llm = FakeLLM(script)
    seen = []
    run_episode(TASK, llm, make_registry(TASK), on_step=lambda step: seen.append(
        (step.turn, step.tool_name, len(llm.requests), step.usage)))

    # 第 0 步回调时模型只被调用了 1 次：说明是“做完一步就回调”，不是全部结束后才补
    assert seen == [
        (0, "search_docs", 1, {"prompt_tokens": 900, "completion_tokens": 40}),
        (1, "finalize", 2, {}),
    ]


def test_on_step_error_stops_episode_without_more_model_calls(make_registry):
    """执行权被别人取代时，落库回调会抛异常：本题必须立刻中断，不能继续调用模型（花钱、写脏数据）。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司"),
        call("finalize", answers=["120.5"]),
    ])

    def lose_lease(step):
        raise RuntimeError("lease lost")

    with pytest.raises(RuntimeError):
        run_episode(TASK, llm, make_registry(TASK), on_step=lose_lease)
    assert len(llm.requests) == 1


# ---- 崩溃后从断点接着跑，以及单轮超时重做 1 次 ----


class WorkerKilled(Exception):
    """步骤写完、断点还没存时进程死了。"""


def kill_at(turn):
    def on_step(step):
        if step.turn == turn:
            raise WorkerKilled
    return on_step


def resume(saver, task, llm, registry, prior_steps, **options):
    """换一个 Worker 接着跑：全新的工具集，只有断点和已经写下的步骤是上一个 Worker 留下的。"""
    nodes = EpisodeNodes(task, llm, registry, steps=dict(prior_steps), **options)
    return run_qa(nodes, saver, write_answer=False), nodes


def run_until_killed(saver, task, script, registry, turn, **options):
    llm = FakeLLM(script)
    nodes = EpisodeNodes(task, llm, registry, on_step=kill_at(turn), **options)
    with pytest.raises(WorkerKilled):
        run_qa(nodes, saver, write_answer=False)
    return llm, nodes


def test_resume_matches_uninterrupted_run_across_compaction_and_gates(make_registry):
    """经历协议修复轮、检索、读块、写笔记压缩、未引用提醒后崩溃：换 Worker 接着跑，
    发给模型的每轮上下文、工具的前置条件（已读原文可 cite、笔记修订号）和一口气跑完逐字一致。"""
    cited_task = {**TASK, "require_citation": True}
    script = [
        say("我先想想不调工具"),  # turn 0：协议修复，没有步骤，但累计 no_tool_rounds=1
        call("search_docs", reasoning="检索甲公司", query="甲公司 2023 营业收入"),  # turn 1
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),  # turn 2
        call("write_note", note="甲公司2023营业收入120.5亿元"),  # turn 3：压缩
        call("finalize", answers=["120.5"]),  # turn 4：没有引用，提醒一次（只提醒一次）
        # ---- worker A 写完 turn 4 的步骤后死了，worker B 接管：重做这一个工具，不重新调模型 ----
        call("write_note", note="连写两次笔记应被拦下"),  # turn 5
        call("cite", doc_id="jia_2023", block_id="jia_2023_b0001",
             quote="甲公司实现营业收入120.5亿元"),  # turn 6：要求这段原文以前读过
        call("write_note", note="已引用原文，准备交卷"),  # turn 7：revision 应是 2
        call("finalize", answers=["约120亿"]),  # turn 8：格式不对
        call("finalize", answers=["120.5"]),  # turn 9
    ]
    baseline_llm = FakeLLM(script)
    baseline = run_episode(cited_task, baseline_llm, make_registry(cited_task))

    saver = InMemorySaver()
    first_llm, first = run_until_killed(saver, cited_task, script[:5], make_registry(cited_task), 4)
    resumed_llm = FakeLLM(script[5:])
    state, nodes = resume(saver, cited_task, resumed_llm, make_registry(cited_task), first.steps)

    assert first_llm.requests + resumed_llm.requests == baseline_llm.requests
    assert [(s.step_no, s.turn, s.tool_name, s.result) for s in nodes.ordered_steps()] == [
        (s.step_no, s.turn, s.tool_name, s.result) for s in baseline.steps]
    assert (state["final"], state["violation"]) == (baseline.final, None)


@pytest.mark.parametrize(("mistake", "violation"), [
    (say("接管后又忘调工具"), "provider_protocol_retry_exhausted"),
    (call("read_section", doc_id="jia_2023", block_id="jia_2023_b9999"), "repeated_tool_error"),
    (call("finalize", answers=["约120亿"]), "answer_format_retry_exhausted"),
])
def test_resume_keeps_counting_mistakes_made_before_the_crash(make_registry, mistake, violation):
    """崩溃前已经犯过的错要接着数：不能换一个 Worker 就从头给机会。"""
    unlocated = call("read_section", doc_id="jia_2023", block_id="jia_2023_b9999")
    script = [
        say("第一次忘调工具"),  # turn 0：再忘一次就停
        call("search_docs", query="甲公司"),
        unlocated,
        call("compute", expression="1+1"),
        unlocated,  # turn 4：同一个错误第 2 次，再来一次就停
        *[call("finalize", answers=["约120亿"]) for _ in range(5)],  # turn 5..9：再错一次就停
    ]
    saver = InMemorySaver()
    _, first = run_until_killed(saver, TASK, script, make_registry(TASK), 9)
    state, _ = resume(saver, TASK, FakeLLM([mistake]), make_registry(TASK), first.steps)
    assert state["violation"] == violation


def test_killed_right_after_the_question_was_saved_starts_over(make_registry):
    """只存下“收到题目”这一个断点就死了：断点存在，但里面还没有任何进度，接管后要能从头跑。"""
    class DiesAfterFirstPut(InMemorySaver):
        dead = False

        def put(self, *args):
            if self.dead:
                raise WorkerKilled
            self.dead = True
            return super().put(*args)

        def put_writes(self, *_args, **_kwargs):
            raise WorkerKilled

    saver = DiesAfterFirstPut()
    with pytest.raises(WorkerKilled):
        resume(saver, TASK, FakeLLM([]), make_registry(TASK), {})

    saver.__class__ = InMemorySaver
    llm = FakeLLM([call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])])
    state, _ = resume(saver, TASK, llm, make_registry(TASK), {})
    assert state["final"]["submitted"] == ["120.50"]
    assert [m["role"] for m in llm.requests[0]["messages"]] == ["system", "user"]


def test_resume_after_the_graph_finished_returns_the_result_without_model_calls(make_registry):
    """图已经跑完、最终结果还没写进库时崩溃：接管后直接拿到结果，不重新调模型。"""
    saver = InMemorySaver()
    llm = FakeLLM([call("search_docs", query="甲公司"), call("finalize", answers=["120.5"])])
    first, nodes = resume(saver, TASK, llm, make_registry(TASK), {})

    llm_b = FakeLLM([])  # 多调一次模型会直接 IndexError
    again, _ = resume(saver, TASK, llm_b, make_registry(TASK), nodes.steps)
    assert again["final"] == first["final"]


@pytest.mark.parametrize(
    "transient_exc",
    [
        LLMTimeout("单轮超过 180 秒"),
        httpx.ReadTimeout("流式静默超过 60 秒"),
        LLMIncompleteStream("未收到 [DONE] 断流"),
        httpx.RemoteProtocolError("已收 200 头后 chunked 传输中途断开"),
        httpx.ReadError("流式读取途中底层连接被重置"),
    ],
)
def test_single_turn_timeout_or_broken_stream_retries_once_with_clean_context(
    make_registry, transient_exc
):
    """单轮流式输出到一半遇到 180s 总超时、60s 静默超时或半截断流：
    本轮从干净上下文原地重做 1 次，实时片段 retry 序号从 0 升到 1，成功后上下文不残留废消息。"""
    def half_stream_then_fail(on_delta):
        if on_delta:
            on_delta("reasoning", "半截卡住的思考…")
        raise transient_exc

    llm = FakeLLM([
        half_stream_then_fail,
        call("search_docs", reasoning="重做后的完整思考", query="甲公司"),
        call("finalize", reasoning="提交答案", answers=["120.5"]),
    ])
    deltas = []
    trace = run_episode(TASK, llm, make_registry(TASK), on_delta=lambda *d: deltas.append(d))

    assert trace.final["submitted"] == ["120.50"]
    assert deltas == [
        (0, "reasoning", "半截卡住的思考…", 0),
        (0, "reasoning", "", 1),
        (0, "reasoning", "重做后的完整思考", 1),
        (1, "reasoning", "提交答案", 0),
    ]
    # 第 0 轮重做时发给模型的上下文仍然是干净的 [system, user]，没有把失败那次拼进去
    assert llm.requests[0]["messages"] == llm.requests[1]["messages"]


def test_single_turn_second_timeout_or_unreleased_slot_is_not_retried(make_registry):
    """同一轮连续 2 次超时则向上抛出（交给第 2 层整次重试）；
    等并发名额 600s 超时（SlotWaitTimeout）或名额未确认归还（_slot_not_released）绝不原地重试。"""
    llm_twice = FakeLLM([LLMTimeout("第 1 次 180s"), LLMTimeout("第 2 次 180s")])
    with pytest.raises(LLMTimeout):
        run_episode(TASK, llm_twice, make_registry(TASK))
    assert len(llm_twice.requests) == 2

    unreleased = LLMTimeout("Redis 退牌失败")
    unreleased._slot_not_released = True
    llm_unreleased = FakeLLM([unreleased, call("search_docs", query="不该调到")])
    with pytest.raises(LLMTimeout):
        run_episode(TASK, llm_unreleased, make_registry(TASK))
    assert len(llm_unreleased.requests) == 1

    llm_slot_wait = FakeLLM(
        [SlotWaitTimeout("等名额满 600s"), call("search_docs", query="不该调到")]
    )
    with pytest.raises(SlotWaitTimeout):
        run_episode(TASK, llm_slot_wait, make_registry(TASK))
    assert len(llm_slot_wait.requests) == 1


def test_should_stop_aborts_stream_and_prevents_turn_retry(make_registry):
    """流式输出途中或单轮超时瞬间一旦收到外部停止信号，立即中止且不再发起单轮重做。"""
    stopping = False

    def stop_mid_stream(on_delta):
        nonlocal stopping
        stopping = True
        if on_delta:
            on_delta("reasoning", "刚吐出几个字就被取代")
        return call("search_docs", query="不该执行工具")

    llm_stream = FakeLLM([stop_mid_stream])
    committed = []
    with pytest.raises(EpisodeStopped):
        run_episode(
            TASK,
            llm_stream,
            make_registry(TASK),
            on_delta=lambda *_: None,
            on_step=committed.append,
            should_stop=lambda: stopping,
        )
    assert committed == []

    # 超时期间外部已举起停止标志：不能再浪费一次单轮重试调用
    stopped_on_timeout = False

    def timeout_after_lease_lost(on_delta):
        nonlocal stopped_on_timeout
        stopped_on_timeout = True
        raise LLMTimeout("卡满 180s 期间租约已过期被别人接管")

    llm_timeout = FakeLLM([timeout_after_lease_lost, call("search_docs", query="绝不能重做")])
    with pytest.raises(EpisodeStopped):
        run_episode(
            TASK,
            llm_timeout,
            make_registry(TASK),
            should_stop=lambda: stopped_on_timeout,
        )
    assert len(llm_timeout.requests) == 1

    # 非流式（或流末尾拼接 tool_calls 参数期间）停止信号置位：返回后立即拦截，绝不执行工具
    stopped_during_call = False

    def finish_call_after_stop(_on_delta):
        nonlocal stopped_during_call
        stopped_during_call = True
        return call("compute", expression="1+1")

    reg = make_registry(TASK)
    with pytest.raises(EpisodeStopped):
        run_episode(
            TASK,
            FakeLLM([finish_call_after_stop]),
            reg,
            should_stop=lambda: stopped_during_call,
        )
    assert reg.state.note_allowed is False


def test_rc6c_v2_prompt_and_status_line_survive_takeover(make_registry):
    """rc6c_v2 换用自己的提示词，压缩后附一行已读段落和引用条数。
    执行到一半换 Worker 时，即使新 Worker 配置成 rc6c，也沿用开始时的版本。"""
    many_blocks = [f"doc_b{i:04d}" for i in range(32)]
    trunc_line = format_compacted_status_line(many_blocks, 2)
    assert "doc_b0029, ...]" in trunc_line
    assert "（共 32 个）, 已成功 cite=2 条" in trunc_line

    saver = InMemorySaver()
    llm_first, first = run_until_killed(saver, TASK, [
        call("search_docs", query="甲公司 2023 营业收入"),
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
        call("cite", doc_id="jia_2023", block_id="jia_2023_b0001",
             quote="甲公司实现营业收入120.5亿元"),
        call("write_note", note="① 已核实结论：jia_2023_b0001 营收 120.5 亿元"),
    ], make_registry(TASK), 3, harness_version="rc6c_v2")
    assert llm_first.requests[0]["messages"][0]["content"] == SYSTEM_PROMPTS["rc6c_v2"]

    llm = FakeLLM([
        call("compute", expression="120.5 + 0"),
        call("write_note", note="① 已核实结论：计算核对无误 120.5 亿元"),
        call("finalize", answers=["120.5"]),
    ])
    resume(saver, TASK, llm, make_registry(TASK), first.steps, harness_version="rc6c")

    expected_status = (
        "系统状态：已读 block=[jia_2023_b0001]（共 1 个）, "
        "已成功 cite=1 条（压缩不会清除已读与引用记录，无需为保留引用而重读）"
    )
    assert llm.requests[0]["messages"][-1]["content"].endswith("\n" + expected_status)
    assert llm.requests[2]["messages"][-1]["content"].endswith("\n" + expected_status)
    assert llm.requests[2]["messages"][0]["content"] == SYSTEM_PROMPTS["rc6c_v2"]


# ---- 一轮多个工具（multi_tool：给 DeepSeek 等通用大模型用） ----


def calls(*replies, reasoning=None):
    """把几条单工具回复合成一轮：模型一次给出好几个工具调用。编号按顺序重新起，和真实接口一样不重名。"""
    merged = [{**r.tool_calls[0], "id": f"c{i}"} for i, r in enumerate(replies)]
    return LLMResponse(content=None, reasoning=reasoning, tool_calls=merged)


def check_every_call_has_a_result(messages):
    """OpenAI 接口的规矩：历史里每个工具调用后面都要有它的结果，缺一个就返回 400，这道题就断了。"""
    asked = [c["id"] for m in messages if m["role"] == "assistant" for c in m["tool_calls"]]
    answered = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert asked == answered


def test_several_tools_in_one_turn_run_in_order_and_go_back_together(make_registry):
    """一轮三个工具：依次执行，后一个能用前一个的结果；思考和 token 只记在第一步上。"""
    first = calls(call("search_docs", query="甲公司 2023 营业收入"),
                  call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
                  call("cite", doc_id="jia_2023", block_id="jia_2023_b0001",
                       quote="实现营业收入120.5亿元"), reasoning="一起查")
    first.usage = {"prompt_tokens": 900}
    llm = FakeLLM([first, call("finalize", answers=["120.5"])])
    trace = run_episode(TASK, llm, make_registry(TASK), harness_version="multi_tool", max_turns=2)

    assert trace.final["submitted"] == ["120.50"]
    assert [(s.step_no, s.turn, s.result["ok"]) for s in trace.steps] == [
        (0, 0, True), (1, 0, True), (2, 0, True), (3, 1, True)]
    assert [(s.reasoning, s.usage) for s in trace.steps[:2]] == [
        ("一起查", {"prompt_tokens": 900}), (None, {})]
    assert len(llm.requests) == 2
    check_every_call_has_a_result(llm.requests[1]["messages"])


def test_note_in_the_middle_of_a_turn_keeps_results_of_the_other_tools(make_registry):
    """一轮里同时阅读、写笔记、搜索：写笔记时模型还没看到另外两个的结果，压缩后要留下它们。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司"),
        calls(call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
              call("write_note", note="营业收入120.5亿元"),
              call("search_docs", query="乙公司 票面利率")),
        call("finalize", answers=["120.5"]),
    ])
    run_episode(TASK, llm, make_registry(TASK), harness_version="multi_tool")

    after = llm.requests[2]["messages"]
    assert [m["role"] for m in after] == ["system", "user", "user", "assistant", "tool", "tool"]
    assert "120.5亿元" in after[-2]["content"] and "yi_bond" in after[-1]["content"]
    check_every_call_has_a_result(after)


def test_tools_after_finalize_in_the_same_turn_are_not_executed(make_registry):
    """finalize 被退回时，同一轮排在它后面的工具不执行，但要告诉模型，否则下次请求会报错。"""
    llm = FakeLLM([
        call("search_docs", query="甲公司"),
        calls(call("finalize", answers=["约120亿"]), call("compute", expression="1+1")),
        call("finalize", answers=["120.5"]),
    ])
    trace = run_episode(TASK, llm, make_registry(TASK), harness_version="multi_tool")

    assert [s.tool_name for s in trace.steps] == ["search_docs", "finalize", "finalize"]
    assert "not_executed" in llm.requests[2]["messages"][-1]["content"]
    check_every_call_has_a_result(llm.requests[2]["messages"])


def test_every_call_has_a_result_when_a_turn_is_stopped_halfway(make_registry):
    """一轮的中途触发停止条件：没执行的工具也要有结果，这些消息下一轮追问还会发给模型。"""
    bad = call("read_section", doc_id="没有这份", block_id="x")
    llm = FakeLLM([call("search_docs", query="甲公司"), bad, bad,
                   calls(bad, call("compute", expression="1+1"))])
    trace = run_episode(TASK, llm, make_registry(TASK), harness_version="multi_tool")
    assert trace.violation is not None
    check_every_call_has_a_result(trace.messages)


def test_self_trained_model_still_stops_on_two_tools(make_registry):
    """自训模型按一轮一个工具训练：给出两个说明它跑偏了，照旧停下。"""
    llm = FakeLLM([calls(call("search_docs", query="甲公司"), call("compute", expression="1+1"))])
    trace = run_episode(TASK, llm, make_registry(TASK))
    assert (trace.violation, trace.steps) == ("multiple_tool_calls", [])
