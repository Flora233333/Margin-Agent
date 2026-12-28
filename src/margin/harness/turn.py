"""主循环里的“一轮”：调一次模型、检查回复、判断要不要停下。执行顺序和断点见 graph/。

RC6-C 相比普通 ReAct 循环的两个关键设计：

1. 写笔记即压缩（note compaction）
   模型成功调用 write_note 后，丢掉此前所有的工具调用和结果，上下文重置为
   [system, 题目, 最新笔记]，之后的调用接在后面。长任务的上下文因此不会无限膨胀，
   代价是模型必须把后续还需要的信息写进笔记。

2. 思考回灌（reasoning replay）
   每轮 assistant 消息带上 reasoning_content，下一轮请求时模型能看到自己之前的思考。

一轮能调用几个工具，看提示词版本：自训模型（rc6c、rc6c_v2）按“一轮一个”训练，多了就停；
通用大模型（multi_tool、research）可以一轮调用多个，按顺序逐个执行，结果一起交回。

停止条件（violation 的取值）：
    max_turns                       调用了工具的轮数用完（只写笔记的轮不算）
    provider_call_limit             模型调用总次数用完（含写笔记）
    provider_protocol_retry_exhausted  模型两次不调用工具
    multiple_tool_calls             一轮调用了多个工具（只限一轮一个的版本）
    answer_format_retry_exhausted   finalize 答案格式连续错误 6 次
    duplicate_no_progress           连续 3 次相同调用得到相同结果（原地打转）
    repeated_tool_error             同一个调用以同一个错误失败 3 次
正常结束时 violation 为 None，final 是提交的答案。
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..llm import ChatModel, LLMIncompleteStream, LLMResponse, LLMTimeout, llm_call_scope
from .prompt import format_read_block_label, note_message
from .state import EpisodeState
from .tools.base import error_result

MAX_FORMAT_RETRIES = 6
MAX_CALLS_PER_TURN = 10  # 一轮最多执行几个工具，多出来的当作没调用（实测最多一轮 10 个）
FINAL_TOOLS = {"finalize", "escalate", "finish"}  # finish 是深度调研的子 Agent 用的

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

OnTurnDelta = Callable[[int, str, str, int], None]  # (轮次, 类型, 片段, 单轮重试序号)
ShouldStop = Callable[[], Any]


class EpisodeStopped(Exception):
    """外部通过 should_stop 要求立即中止本次运行（例如租约丢失、超时或用户点击停止）。"""


@dataclass
class Step:
    """一次工具调用的完整记录。上下文会被压缩，这里保留全部历史，供前端展示和训练导出。"""

    step_no: int  # 第几次工具调用
    turn: int  # 来自第几轮模型调用；没调用工具的那一轮没有步骤，所以两个编号会错开
    reasoning: str | None
    tool_name: str
    arguments: str  # 模型给出的原始 JSON 字符串
    result: dict[str, Any]
    llm_seconds: float = 0.0  # 这一轮模型调用的耗时（不含工具执行），用来比较模型速度
    usage: dict[str, Any] = field(default_factory=dict)  # 这一轮模型调用的 token 用量
    item_no: int = 0  # 深度调研的第几项；0 = 主流程


def check_stop(should_stop: ShouldStop | None) -> None:
    """检查外部停止标志：回调既可以直接抛自定义异常（如 LeaseLost），也可以返回 True。"""
    if should_stop is not None and should_stop():
        raise EpisodeStopped("收到外部停止信号，中止主循环")


def call_turn(
    llm: ChatModel,
    messages: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    max_tokens: int,
    tool_choice: str,
    turn: int,
    on_delta: OnTurnDelta | None,
    should_stop: ShouldStop | None,
) -> tuple[LLMResponse, float]:
    """执行单轮模型调用；若遇超时或半截断流，在同轮起点原地重做 1 次。

    为什么单轮重做不用回滚任何状态：llm.chat 成功返回之前，这一轮还没有写消息，也没有执行工具。
    实时思考片段通过 retry 序号（0 -> 1）通知前端丢弃半截文字。
    """
    for retry in range(2):
        check_stop(should_stop)
        if retry > 0 and on_delta is not None:
            # 通知前端立刻清空上一轮失败留下的半截思考，重做等并发名额时能正常显示“排队等模型…”
            on_delta(turn, "reasoning", "", retry)
        started = time.monotonic()

        def stream_delta(kind: str, text: str, r: int = retry) -> None:
            check_stop(should_stop)
            assert on_delta is not None
            on_delta(turn, kind, text, r)

        # 只有调用方传了 on_delta 才开启流式回调，避免无意改变非流式调用的行为
        stream = stream_delta if on_delta is not None else None
        try:
            with llm_call_scope("harness", step_no=turn, turn_retry=retry):
                response = llm.chat(messages, schemas, max_tokens, tool_choice, stream)
            # 非流式或流末尾拼 tool_calls 参数期间不走 on_delta，返回后先核对停止标志再执行工具
            check_stop(should_stop)
            return response, time.monotonic() - started
        except TURN_RETRYABLE_ERRORS as exc:
            # 1. 已经重做过 1 次，或上一轮 Redis 并发令牌没确认退掉（防一人占两坑），不再重做；
            # 2. 如果这轮卡住期间租约已丢或用户点了取消，由 check_stop 直接抛停止异常退出。
            if retry >= 1 or getattr(exc, "_slot_not_released", False):
                raise
            check_stop(should_stop)
    raise AssertionError("unreachable")


def standard_calls(response: LLMResponse, turn: int) -> list[dict[str, Any]]:
    """只保留 id / type / function 三个标准字段，去掉各家接口附带的额外字段（如 index）。

    有的接口不给 id：按轮次和序号编一个，同一轮的几个调用不能重名，否则结果对不上是哪个调用的。
    """
    return [
        {"id": c.get("id") or (f"call_{turn}_{i}" if i else f"call_{turn}"), "type": "function",
         "function": {"name": c["function"]["name"],
                      "arguments": c["function"].get("arguments") or "{}"}}
        for i, c in enumerate(response.tool_calls[:MAX_CALLS_PER_TURN])
    ]


def tool_message(call: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call["id"], "name": call["function"]["name"],
            "content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}


def not_executed(call: dict[str, Any], stopped: str | None) -> dict[str, Any]:
    """同一轮里排在后面、没有执行的工具。每个调用都要有结果，否则接口会报错（追问时还会再发一次）。

    stopped：触发了停止条件；为空时是因为前面已经有 finalize 或 escalate。
    """
    if stopped is not None:
        return tool_message(call, error_result("not_executed", f"stopped: {stopped}", "stop"))
    return tool_message(call, error_result(
        "not_executed", "a finalize, escalate or finish call came earlier in the same turn",
        "call it alone; issue other tools in a separate turn"))


def compacted_messages(
    initial: list[dict[str, Any]], state: EpisodeState, harness_version: str
) -> list[dict[str, Any]]:
    """写完笔记后的上下文：历史全部丢弃，只留题目和最新笔记。

    rc6c_v2 额外附已读段落和引用条数；深度调研附上已经存下的证据，免得忘了又找一遍。
    """
    assert state.note is not None
    if harness_version == "research":
        saved = "\n".join(f"{e['id']} {e['metric']}｜{e['period']}｜{e['value']} {e['unit'] or ''}"
                          for e in state.evidence) or "（还没有）"
        return [*initial, note_message(state.note_revision,
                                       f"{state.note}\n\n已经存下的证据：\n{saved}")]
    if harness_version != "rc6c_v2":
        return [*initial, note_message(state.note_revision, state.note)]
    read_blocks = [format_read_block_label(*pair) for pair in state.visible_texts]
    return [*initial, note_message(state.note_revision, state.note, read_blocks=read_blocks,
                                   cited_count=len(state.citations))]


def new_counters() -> dict[str, Any]:
    """停止条件用的计数，存在断点里：换 Worker 接着跑时，次数不会从头算。"""
    return {
        "non_note_turns": 0,  # 调用过工具的轮数（只写笔记的轮不算）
        "no_tool_rounds": 0,  # 模型没有调用工具的次数
        "format_errors": 0,
        "last_key": None,  # 上一次“调用 + 结果”的指纹，用来发现原地打转
        "same_key_count": 0,
        "error_counts": {},
    }


def count_result(
    counters: dict[str, Any], name: str, raw_args: str, result: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """执行完一个工具后更新计数。返回（新的计数，触发了哪个停止条件；没触发是 None）。"""
    new = copy.deepcopy(counters)
    if name == "finalize" and result.get("error") in {"answer_format_invalid", "bad_args"}:
        # 答案格式错误是正常的修正过程，单独计数，不算“原地打转”
        new["format_errors"] += 1
        new["last_key"], new["same_key_count"] = None, 0
        limit = new["format_errors"] >= MAX_FORMAT_RETRIES
        return new, "answer_format_retry_exhausted" if limit else None

    call_key = name + _canonical_args(raw_args)
    result_key = call_key + json.dumps(result, ensure_ascii=False, sort_keys=True)
    new["same_key_count"] = new["same_key_count"] + 1 if result_key == new["last_key"] else 1
    new["last_key"] = result_key
    if new["same_key_count"] >= 3:
        return new, "duplicate_no_progress"
    if not result["ok"]:
        error_key = result["error"] + call_key
        new["error_counts"][error_key] = new["error_counts"].get(error_key, 0) + 1
        if new["error_counts"][error_key] >= 3:
            return new, "repeated_tool_error"
    return new, None


def _canonical_args(raw_args: str) -> str:
    """参数 JSON 规范化（键排序），让 {"a":1,"b":2} 和 {"b":2,"a":1} 视为同一个调用。"""
    try:
        return json.dumps(json.loads(raw_args), ensure_ascii=False, sort_keys=True)
    except json.JSONDecodeError:
        return raw_args
