"""主循环测试：RC6-C 的笔记压缩、思考回灌和各种停止条件。"""

import json

import httpx
import pytest
from fakes import FakeLLM, call, say

from margin.harness import EpisodeStopped, run_episode
from margin.harness.prompt import (
    PROTOCOL_REPAIR_MESSAGE,
    SYSTEM_PROMPTS,
    format_compacted_status_line,
)
from margin.llm import LLMIncompleteStream, LLMTimeout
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


# ---- M4-1：断点保存 / 恢复与单轮超时重做 1 次 ----


def test_checkpoint_resume_matches_uninterrupted_run_across_compaction_and_gates(make_registry):
    """经历协议修复轮（step_no 空洞）、检索、读块、写笔记压缩、未引用提醒、格式报错后崩溃：
    从 JSONB 往返后的 checkpoint 在全新 registry 上续跑，发给模型的每轮上下文、工具门控
    （已读原文可 cite、笔记修订号递增、累计协议修复计数）与一气呵成跑完逐字一致。"""
    cited_task = {**TASK, "require_citation": True}

    def build_script():
        return [
            say("我先想想不调工具"),  # turn 0：协议修复，不落 step，但累计 no_tool_rounds=1
            call("search_docs", reasoning="检索甲公司", query="甲公司 2023 营业收入"),  # turn 1
            call(
                "read_section",
                reasoning="读利润段",
                doc_id="jia_2023",
                block_id="jia_2023_b0001",
            ),  # turn 2：写入 visible_texts
            # turn 3：笔记压缩 + note_allowed=False
            call("write_note", note="甲公司2023营业收入120.5亿元"),
            # turn 4：触发 citation_required 提醒（只提醒一次）
            call("finalize", answers=["120.5"]),
            # ---- 假设 worker A 在 turn 4 落库后被强杀，worker B 从此处接管 ----
            # turn 5：前一步 finalize 失败，note_allowed 仍为 False，连写笔记应被门控拦下
            call("write_note", note="连写两次笔记应被门控拦下"),
            call(
                "cite",
                doc_id="jia_2023",
                block_id="jia_2023_b0001",
                quote="甲公司实现营业收入120.5亿元",
            ),  # turn 6：依赖断点还原的 visible_texts 才能通过引用校验，并重新打开 note_allowed
            call("write_note", note="已引用原文，准备交卷"),  # turn 7：revision 应升到 2
            call("finalize", answers=["约120亿"]),  # turn 8：格式报错 format_errors=1
            call("finalize", answers=["120.5"]),  # turn 9：正常提交
        ]

    # 对照组：一气呵成跑完
    baseline_llm = FakeLLM(build_script())
    baseline = run_episode(cited_task, baseline_llm, make_registry(cited_task))

    # 实验组：在 turn 4 的 on_step 提交后模拟进程崩溃，断点经 JSON 序列化模拟 PG JSONB 存取
    full_script = build_script()
    first_llm = FakeLLM(full_script[:5])
    saved_steps = []

    class WorkerKilled(Exception):
        pass

    def crash_after_turn_4(step):
        saved_steps.append(step)
        if step.turn == 4:
            raise WorkerKilled

    with pytest.raises(WorkerKilled):
        run_episode(cited_task, first_llm, make_registry(cited_task), on_step=crash_after_turn_4)

    persisted_checkpoint = json.loads(json.dumps(saved_steps[-1].checkpoint, ensure_ascii=False))
    resumed_llm = FakeLLM(full_script[5:])
    resumed = run_episode(
        cited_task,
        resumed_llm,
        make_registry(cited_task),  # 全新进程里的全新空 registry
        checkpoint=persisted_checkpoint,
        prior_steps=saved_steps,
    )

    assert first_llm.requests + resumed_llm.requests == baseline_llm.requests
    assert [(s.turn, s.tool_name, s.result) for s in resumed.steps] == [
        (s.turn, s.tool_name, s.result) for s in baseline.steps
    ]
    assert resumed.final == baseline.final
    assert resumed.violation is None


def test_checkpoint_resume_preserves_cumulative_stop_counters(make_registry):
    """崩溃前的协议违规次数（no_tool_rounds）、累计工具错误次数（error_counts）
    与答案格式错误次数（format_errors）不会因为换 worker 接管而被洗白。"""
    bad_read = call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001")  # 未检索就读
    saved = []
    llm_a = FakeLLM([
        say("第一次忘调工具"),  # no_tool_rounds = 1
        bad_read,  # error_counts[bad_read] = 1
        call("search_docs", query="甲公司"),
        bad_read,  # jia_2023_b0001 已可读；改用一个未定位块继续攒同种错误
    ])
    # 用一个始终不在 located_pairs 里的块测 error_counts，同时连续交 5 次错误格式攒 format_errors=5
    unlocated = call("read_section", doc_id="jia_2023", block_id="jia_2023_b9999")
    saved = []
    llm_a = FakeLLM([
        say("第一次忘调工具"),  # turn 0：no_tool_rounds = 1
        call("search_docs", query="甲公司"),  # turn 1
        unlocated,  # turn 2：error_counts = 1
        call("compute", expression="1+1"),  # turn 3
        unlocated,  # turn 4：error_counts = 2
        *[call("finalize", answers=["约120亿"]) for _ in range(5)],  # turn 5..9：format_errors = 5
    ])

    class WorkerKilled(Exception):
        pass

    def save_and_crash_at_turn_9(step):
        saved.append(step)
        if step.turn == 9:
            raise WorkerKilled

    with pytest.raises(WorkerKilled):
        run_episode(TASK, llm_a, make_registry(TASK), on_step=save_and_crash_at_turn_9)
    cp = json.loads(json.dumps(saved[-1].checkpoint))

    # 场景 A：接管后再忘调工具 1 次，累计满 2 次立即以 provider_protocol_retry_exhausted 停止
    llm_b1 = FakeLLM([say("接管后又忘调工具")])
    t1 = run_episode(TASK, llm_b1, make_registry(TASK), checkpoint=cp, prior_steps=saved)
    assert t1.violation == "provider_protocol_retry_exhausted"

    # 场景 B：接管后再犯同一种错误 1 次，累计满 3 次立即以 repeated_tool_error 停止
    llm_b2 = FakeLLM([unlocated])
    t2 = run_episode(TASK, llm_b2, make_registry(TASK), checkpoint=cp, prior_steps=saved)
    assert t2.violation == "repeated_tool_error"

    # 场景 C：接管后再交第 6 次格式错误答案，累计满 6 次立即以 answer_format_retry_exhausted 停止
    llm_b3 = FakeLLM([call("finalize", answers=["约120亿"])])
    t3 = run_episode(TASK, llm_b3, make_registry(TASK), checkpoint=cp, prior_steps=saved)
    assert t3.violation == "answer_format_retry_exhausted"


def test_checkpoint_resume_after_finalize_makes_zero_llm_calls(make_registry):
    """worker 在 finalize 落库之后、撰写回答（compose）阶段崩溃：
    接管恢复时断点里已带 final，主循环零次调用模型，直接把已完成步骤和答案交回给 worker。"""
    saved = []
    llm_a = FakeLLM([
        call("search_docs", query="甲公司"),
        call("finalize", answers=["120.5"]),
    ])
    first = run_episode(TASK, llm_a, make_registry(TASK), on_step=saved.append)
    cp = json.loads(json.dumps(saved[-1].checkpoint))

    llm_b = FakeLLM([])  # 若多调一次模型会直接 IndexError
    resumed = run_episode(
        TASK,
        llm_b,
        make_registry(TASK),
        checkpoint=cp,
        prior_steps=saved,
        max_turns=2,
        max_note_updates=0,  # 即使恰好在最后一轮交卷，也不能误触发 for-else 的 provider_call_limit
    )
    assert len(llm_b.requests) == 0
    assert resumed.final == first.final
    assert resumed.violation is None
    assert [s.turn for s in resumed.steps] == [0, 1]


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


def test_rc6c_v2_uses_v2_prompt_and_compacted_status_line_across_checkpoint_takeover(make_registry):
    """M5-6a 双协议对照：
    1. 默认 rc6c 完全不变；切到 rc6c_v2 后首条 system 提示词切换为紧凑四段式 v2 版本；
    2. rc6c_v2 在 write_note 压缩成功后附加只读系统状态行（含已读 block 列表与已成功 cite 条数，
       超过 30 个 block 时截断加 `, ...`）；
    3. checkpoint 持久化记录该次执行的 harness_version，崩溃换 worker 接管时不会发生协议漂移。"""
    many_blocks = [f"doc_b{i:04d}" for i in range(32)]
    trunc_line = format_compacted_status_line(many_blocks, 2)
    assert "doc_b0029, ...]" in trunc_line
    assert "（共 32 个）, 已成功 cite=2 条" in trunc_line

    saved_steps = []

    class SimulatedCrash(Exception):
        pass

    def crash_after_first_note(step):
        saved_steps.append(step)
        if step.tool_name == "write_note":
            raise SimulatedCrash

    llm_first = FakeLLM([
        call("search_docs", query="甲公司 2023 营业收入"),
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
        call(
            "cite",
            doc_id="jia_2023",
            block_id="jia_2023_b0001",
            quote="甲公司实现营业收入120.5亿元",
        ),
        call("write_note", note="① 已核实结论：jia_2023_b0001 营收 120.5 亿元"),
    ])
    with pytest.raises(SimulatedCrash):
        run_episode(
            TASK,
            llm_first,
            make_registry(TASK),
            harness_version="rc6c_v2",
            on_step=crash_after_first_note,
        )

    assert llm_first.requests[0]["messages"][0]["content"] == SYSTEM_PROMPTS["rc6c_v2"]
    cp = json.loads(json.dumps(saved_steps[-1].checkpoint, ensure_ascii=False))
    assert cp["harness_version"] == "rc6c_v2"

    # 模拟接管的新 worker 即使默认传 rc6c，也会按 checkpoint 里的 rc6c_v2 继续执行后续压缩
    llm_resumed = FakeLLM([
        call("compute", expression="120.5 + 0"),
        call("write_note", note="① 已核实结论：计算核对无误 120.5 亿元"),
        call("finalize", answers=["120.5"]),
    ])
    resumed = run_episode(
        TASK,
        llm_resumed,
        make_registry(TASK),
        harness_version="rc6c",
        checkpoint=cp,
        prior_steps=saved_steps,
    )
    assert resumed.final["submitted"] == ["120.50"]

    expected_status = (
        "系统状态：已读 block=[jia_2023_b0001]（共 1 个）, "
        "已成功 cite=1 条（压缩不会清除已读与引用记录，无需为保留引用而重读）"
    )
    first_compacted_msg = llm_resumed.requests[0]["messages"][-1]["content"]
    second_compacted_msg = llm_resumed.requests[2]["messages"][-1]["content"]
    assert first_compacted_msg.endswith("\n" + expected_status)
    assert second_compacted_msg.endswith("\n" + expected_status)
    assert llm_resumed.requests[2]["messages"][0]["content"] == SYSTEM_PROMPTS["rc6c_v2"]

    # 升级前的历史旧断点（无 harness_version 键）被新切到 rc6c_v2 的 worker 接管时，仍锁死原版 rc6c
    legacy_cp = {k: v for k, v in cp.items() if k != "harness_version"}
    legacy_cp["messages"][0]["content"] = SYSTEM_PROMPTS["rc6c"]
    llm_legacy = FakeLLM([
        call("compute", expression="1+1"),
        call("write_note", note="旧任务接管后再写一次笔记"),
        call("finalize", answers=["120.5"]),
    ])
    run_episode(
        TASK,
        llm_legacy,
        make_registry(TASK),
        harness_version="rc6c_v2",
        checkpoint=legacy_cp,
        prior_steps=saved_steps,
    )
    assert llm_legacy.requests[2]["messages"][0]["content"] == SYSTEM_PROMPTS["rc6c"]
    assert "系统状态：" not in llm_legacy.requests[2]["messages"][-1]["content"]
