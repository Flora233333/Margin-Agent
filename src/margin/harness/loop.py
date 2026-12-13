"""RC6-C 主循环：模型思考 -> 调一个工具 -> 拿到结果 -> 再思考……直到 finalize 或触发停止条件。

RC6-C 相比普通 ReAct 循环的两个关键设计：

1. 写笔记即压缩（note compaction）
   模型成功调用 write_note 后，丢掉此前所有的工具调用和结果，上下文重置为
   [system, 题目, 最新笔记]，之后的调用接在后面。长任务的上下文因此不会无限膨胀，
   代价是模型必须把后续还需要的信息写进笔记。

2. 思考回灌（reasoning replay）
   每轮 assistant 消息带上 reasoning_content，下一轮请求时模型能看到自己之前的思考。

停止条件（trace.violation 的取值）：
    max_turns                       非 write_note 的工具调用次数用完
    provider_call_limit             模型调用总次数用完（含写笔记）
    provider_protocol_retry_exhausted  模型两次不调用工具
    multiple_tool_calls             一轮调用了多个工具（约定每轮只能一个）
    answer_format_retry_exhausted   finalize 答案格式连续错误 6 次
    duplicate_no_progress           连续 3 次相同调用得到相同结果（原地打转）
    repeated_tool_error             同一个调用以同一个错误失败 3 次
正常结束时 violation 为 None，trace.final 是提交的答案。
"""

from __future__ import annotations

import copy
import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..llm import ChatModel, LLMIncompleteStream, LLMResponse, LLMTimeout, llm_call_scope
from .prompt import (
    PROTOCOL_REPAIR_MESSAGE,
    HarnessVersion,
    format_read_block_label,
    initial_messages,
    note_message,
)
from .state import EpisodeState
from .tools import ToolRegistry

MAX_FORMAT_RETRIES = 6

# 单轮模型调用超时或流式半截断开时，允许从本轮开头原地重做 1 次（PLAN §5.2，M4-1 / M5-8）。
# 注意：M3b 的第 1 层重试只管“还没收到 200 响应头”的建连/429/502/503；一旦跨过 200 响应头进入流式
# 生成后卡满 60 秒（ReadTimeout）、拖满 180 秒（LLMTimeout）、缺 [DONE]（LLMIncompleteStream），
# 或底层 TCP / chunked 传输中途闪断（RemoteProtocolError / ReadError），由这里原地重做 1 次。
TURN_RETRYABLE_ERRORS = (
    LLMTimeout,
    LLMIncompleteStream,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
)


class EpisodeStopped(Exception):
    """外部通过 should_stop 要求立即中止本次运行（例如租约丢失、超时或用户点击停止）。"""


@dataclass
class Step:
    """一轮的完整记录。即使上下文被压缩，这里也保留全部历史，供前端展示和训练导出。"""

    turn: int
    reasoning: str | None
    tool_name: str
    arguments: str  # 模型给出的原始 JSON 字符串
    result: dict[str, Any]
    llm_seconds: float = 0.0  # 这一轮模型调用的耗时（不含工具执行），用来比较模型速度
    usage: dict[str, Any] = field(default_factory=dict)  # 这一轮模型调用的 token 用量
    # 这一步更新完上下文、工具状态和循环计数器后的完整断点快照（M4-1）：
    # worker 在 on_step 里把它和 Step 记录放进同一个 PG 事务写入 attempts.checkpoint
    checkpoint: dict[str, Any] | None = None


@dataclass
class Trace:
    task: dict[str, Any]
    messages: list[dict[str, Any]]  # 当前发给模型的上下文（会被压缩）
    steps: list[Step] = field(default_factory=list)
    usage: list[dict[str, Any]] = field(default_factory=list)  # 每次模型调用的 token 用量
    final: dict[str, Any] | None = None
    violation: str | None = None


def _check_stop(should_stop: Callable[[], Any] | None) -> None:
    """检查外部停止标志：回调既可以直接抛自定义异常（如 LeaseLost），也可以返回 True。"""
    if should_stop is not None and should_stop():
        raise EpisodeStopped("收到外部停止信号，中止主循环")


def _call_turn_with_retry(
    llm: ChatModel,
    messages: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    max_tokens: int,
    tool_choice: str,
    turn: int,
    on_delta: Callable[[int, str, str, int], None] | None,
    should_stop: Callable[[], Any] | None,
) -> tuple[LLMResponse, float]:
    """执行单轮模型调用；若遇超时或半截断流，在同轮起点原地重做 1 次。

    为什么单轮重做不用回滚内存状态：
    在 llm.chat 成功返回之前，本轮还没有往 messages 追加任何消息，也没有调工具改 EpisodeState，
    上下文天然停在本轮开始前的干净断点。实时思考片段通过 retry 序号（0 -> 1）通知前端丢弃半截文字。
    """
    for retry in range(2):
        _check_stop(should_stop)
        if retry > 0 and on_delta is not None:
            # 通知前端立刻清空上一轮失败留下的半截思考，重做等并发名额时能正常显示“排队等模型…”
            on_delta(turn, "reasoning", "", retry)
        started = time.monotonic()

        def stream_delta(kind: str, text: str, r: int = retry) -> None:
            _check_stop(should_stop)
            assert on_delta is not None
            on_delta(turn, kind, text, r)

        # 只有调用方传了 on_delta 才开启流式回调，避免无意改变非流式调用的行为
        stream = stream_delta if on_delta is not None else None
        try:
            with llm_call_scope("harness", step_no=turn, turn_retry=retry):
                response = llm.chat(messages, schemas, max_tokens, tool_choice, stream)
            # 非流式或流末尾拼 tool_calls 参数期间不走 on_delta，返回后先核对停止标志再执行工具
            _check_stop(should_stop)
            return response, time.monotonic() - started
        except TURN_RETRYABLE_ERRORS as exc:
            # 1. 已经重做过 1 次，或上一轮 Redis 并发令牌没确认退掉（防一人占两坑），不再重做；
            # 2. 如果这轮卡住期间租约已丢或用户点了取消，由 _check_stop 直接抛停止异常退出。
            if retry >= 1 or getattr(exc, "_slot_not_released", False):
                raise
            _check_stop(should_stop)
    raise AssertionError("unreachable")


def run_episode(
    task: dict[str, Any],
    llm: ChatModel,
    registry: ToolRegistry,
    *,
    max_turns: int = 30,
    max_note_updates: int = 20,
    max_tokens: int = 8192,
    harness_version: HarnessVersion = "rc6c",
    checkpoint: dict[str, Any] | None = None,
    prior_steps: list[Step] | None = None,
    on_delta: Callable[[int, str, str, int], None] | None = None,
    on_step: Callable[[Step], None] | None = None,
    should_stop: Callable[[], Any] | None = None,
) -> Trace:
    """解一道题（支持从 checkpoint 断点无缝续跑，并可选 rc6c / rc6c_v2 协议）。

    checkpoint / prior_steps：worker 接管中断任务时传入库里存的最新断点和已完成步骤；
        为空时从第 0 轮全新开始。若断点里已经完成了 finalize（崩溃发生在随后的撰写回答阶段），
        主循环零次调用模型，直接把还原出的 Trace 返回给上层继续写回答。
    on_delta(轮次, 类型, 片段, 单轮重试序号)：传了就走流式，思考片段一到就回调（给前端逐字显示）。
    on_step(step)：每完成一步（工具执行完且断点构造好）回调一次；回调抛异常会直接中断本题。
    should_stop()：在每次调模型前、每个流式片段到达时、每个工具执行完后检查一次。
    """
    # 断点续跑时沿用该次执行启动时的协议版本；升级前未记录该字段的历史断点均来自原版 rc6c
    effective_version: HarnessVersion = (
        checkpoint.get("harness_version") or "rc6c"
        if checkpoint is not None
        else harness_version
    )
    initial = initial_messages(task, harness_version=effective_version)
    total_limit = max_turns + max_note_updates

    if checkpoint is None:
        trace = Trace(task=task, messages=copy.deepcopy(initial))
        start_turn = 0
        tool_choice = "auto"
        non_note_turns = 0
        no_tool_rounds = 0
        format_errors = 0
        last_key: str | None = None  # 上一次“调用 + 结果”的指纹，用于发现原地打转
        same_key_count = 0
        error_counts: Counter[str] = Counter()
    else:
        counters = checkpoint["loop_counters"]
        registry.ctx.state = EpisodeState.from_dict(task, checkpoint["episode_state"])
        trace = Trace(
            task=task,
            messages=copy.deepcopy(checkpoint["messages"]),
            steps=list(prior_steps or []),
            usage=copy.deepcopy(checkpoint.get("usage") or []),
            final=copy.deepcopy(checkpoint.get("final")),
            violation=checkpoint.get("violation"),
        )
        # 崩溃发生在最后一步落库之后（例如 finalize 已提交、在 compose 阶段崩溃）：
        # 提前返回已完成的 Trace，既不再多调一次模型，也防止空 range 误进 for-else 覆盖 violation。
        if trace.final is not None or trace.violation is not None:
            return trace
        start_turn = int(counters["next_turn"])
        tool_choice = str(counters["tool_choice"])
        non_note_turns = int(counters["non_note_turns"])
        no_tool_rounds = int(counters["no_tool_rounds"])
        format_errors = int(counters["format_errors"])
        last_key = counters["last_key"]
        same_key_count = int(counters["same_key_count"])
        error_counts = Counter(counters["error_counts"])

    # 总调用上限 = 普通工具轮数 + 写笔记次数
    for turn in range(start_turn, total_limit):
        if non_note_turns >= max_turns:
            trace.violation = "max_turns"
            break

        # 单轮超时/断流由 _call_turn_with_retry 重做 1 次；其余错误或第 2 次超时往上抛给 worker。
        response, llm_seconds = _call_turn_with_retry(
            llm,
            trace.messages,
            registry.schemas,
            max_tokens,
            tool_choice,
            turn,
            on_delta,
            should_stop,
        )
        trace.usage.append(response.usage)

        # 只保留 id / type / function 三个标准字段，去掉各家接口附带的额外字段（如 index）
        calls = [
            {"id": c.get("id") or f"call_{turn}", "type": "function",
             "function": {"name": c["function"]["name"],
                          "arguments": c["function"].get("arguments") or "{}"}}
            for c in response.tool_calls
        ]
        assistant = {"role": "assistant", "content": response.content, "tool_calls": calls[:1]}
        if response.reasoning:
            assistant["reasoning_content"] = response.reasoning  # 思考回灌
        trace.messages.append(assistant)

        # ---- 协议检查：每轮必须恰好调用一个工具 ----
        if not calls:
            no_tool_rounds += 1
            if no_tool_rounds >= 2:
                trace.violation = "provider_protocol_retry_exhausted"
                break
            trace.messages.append({"role": "user", "content": PROTOCOL_REPAIR_MESSAGE})
            tool_choice = "required"  # 下一轮强制调用工具
            continue
        if len(calls) > 1:
            trace.violation = "multiple_tool_calls"
            break
        tool_choice = "auto"

        # ---- 执行工具 ----
        call = calls[0]
        name = call["function"]["name"]
        raw_args = call["function"]["arguments"]
        result = registry.execute(name, raw_args)
        _check_stop(should_stop)

        if name != "write_note":
            non_note_turns += 1

        if name == "write_note" and result["ok"]:
            # 压缩点：历史全部丢弃，只保留题目和最新笔记（rc6c_v2 额外附已读 block 与 cite 状态）
            assert registry.state.note is not None
            if effective_version == "rc6c_v2":
                read_blocks = [
                    format_read_block_label(doc_id, block_id)
                    for doc_id, block_id in registry.state.visible_texts
                ]
                note = note_message(
                    registry.state.note_revision,
                    registry.state.note,
                    read_blocks=read_blocks,
                    cited_count=len(registry.state.citations),
                )
            else:
                note = note_message(registry.state.note_revision, registry.state.note)
            trace.messages = copy.deepcopy(initial) + [note]
        else:
            trace.messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "name": name,
                "content": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            })

        # ---- 停止条件（先算完本步后的完整状态，再打进 step.checkpoint 一并交给 on_step 落库）----
        if name == "finalize" and result.get("error") in {"answer_format_invalid", "bad_args"}:
            # 答案格式错误是正常的修正过程，单独计数，不算“原地打转”
            format_errors += 1
            last_key, same_key_count = None, 0
            if format_errors >= MAX_FORMAT_RETRIES:
                trace.violation = "answer_format_retry_exhausted"
        else:
            call_key = name + _canonical_args(raw_args)
            result_key = call_key + json.dumps(result, ensure_ascii=False, sort_keys=True)
            same_key_count = same_key_count + 1 if result_key == last_key else 1
            last_key = result_key
            if same_key_count >= 3:
                trace.violation = "duplicate_no_progress"
            elif not result["ok"]:
                error_counts[result["error"] + call_key] += 1
                if error_counts[result["error"] + call_key] >= 3:
                    trace.violation = "repeated_tool_error"
            elif name in {"finalize", "escalate"}:
                trace.final = {"name": name, **result["data"]}

        checkpoint_snapshot = {
            "harness_version": effective_version,
            "messages": copy.deepcopy(trace.messages),
            "episode_state": registry.state.to_dict(),
            "loop_counters": {
                "next_turn": turn + 1,
                "tool_choice": tool_choice,
                "non_note_turns": non_note_turns,
                "no_tool_rounds": no_tool_rounds,
                "format_errors": format_errors,
                "last_key": last_key,
                "same_key_count": same_key_count,
                "error_counts": dict(error_counts),
            },
            "usage": copy.deepcopy(trace.usage),
            "final": copy.deepcopy(trace.final),
            "violation": trace.violation,
        }
        step = Step(
            turn,
            response.reasoning,
            name,
            raw_args,
            result,
            llm_seconds,
            response.usage,
            checkpoint_snapshot,
        )
        trace.steps.append(step)
        if on_step is not None:
            on_step(step)

        if trace.final is not None or trace.violation is not None:
            break
    else:
        trace.violation = "provider_call_limit"
    return trace


def _canonical_args(raw_args: str) -> str:
    """参数 JSON 规范化（键排序），让 {"a":1,"b":2} 和 {"b":2,"a":1} 视为同一个调用。"""
    try:
        return json.dumps(json.loads(raw_args), ensure_ascii=False, sort_keys=True)
    except json.JSONDecodeError:
        return raw_args
