"""图的节点：调一次模型、执行一个工具、写回答。

一个节点执行完，LangGraph 存一次断点，再执行下一个。所以“调模型”和“执行工具”要分成两个节点：
模型的回复先存进断点，执行工具时进程死了，接管的 Worker 只重做这一个工具，不用再调一次模型。

重做一个节点必须得到同样的结果：每个节点开头都从状态里还原工具的进度，
不用内存里可能已经改了一半的那一份。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..budget import OutOfBudget
from ..compose import compose
from ..conversation import History
from ..harness.prompt import (
    ONE_TOOL_PER_TURN,
    PROTOCOL_REPAIR_MESSAGE,
    RESEARCH_REPAIR_MESSAGE,
    initial_messages,
)
from ..harness.state import EpisodeState
from ..harness.tools import ToolRegistry
from ..harness.turn import (
    FINAL_TOOLS,
    MAX_CALLS_PER_TURN,
    OnTurnDelta,
    ShouldStop,
    Step,
    call_turn,
    check_stop,
    compacted_messages,
    count_result,
    new_counters,
    not_executed,
    standard_calls,
    tool_message,
)
from ..llm import ChatModel, llm_call_scope
from .state import EpisodeGraphState, Message, replace_messages

WARN_AT = 5  # 深度调研的子 Agent 还剩几轮时提醒它收尾


@dataclass
class EpisodeNodes:
    """一道题的节点。属性是执行时要用的东西（模型、工具、回调）；进度全部在图的状态里。"""

    task: dict[str, Any]
    llm: ChatModel
    registry: ToolRegistry
    harness_version: str = "rc6c"
    history: History = field(default_factory=History)  # 追问时，这个对话前面几轮的上下文
    max_turns: int = 30
    max_note_updates: int = 20
    max_tokens: int = 8192
    on_delta: OnTurnDelta | None = None  # 传了就走流式，思考片段一到就回调（给前端逐字显示）
    on_step: Callable[[Step], None] | None = None  # 每执行完一个工具回调一次（worker 在里面写库）
    should_stop: ShouldStop | None = None
    # 已经执行过的步骤，按编号存：重做同一步时覆盖，不会多出一条。接管时先放进库里已有的
    steps: dict[int, Step] = field(default_factory=dict)
    item_no: int = 0  # 深度调研的第几项，记账用；普通问答是 0
    usage: list[dict[str, Any]] = field(default_factory=list)  # 每次模型调用的 token 用量

    @property
    def max_model_calls(self) -> int:
        return self.max_turns + self.max_note_updates

    @property
    def recursion_limit(self) -> int:
        """图最多走多少步，只用来防死循环：每次模型调用后面最多跟着这么多次工具，再加开头和结尾。"""
        return (1 + MAX_CALLS_PER_TURN) * self.max_model_calls + 5

    def ordered_steps(self) -> list[Step]:
        return [self.steps[no] for no in sorted(self.steps)]

    def initial(self, harness_version: str) -> list[Message]:
        """每一轮请求都带着的开头：系统提示词、前几轮、这一轮的问题。写笔记压缩时也保留。"""
        system, question = initial_messages(self.task, harness_version=harness_version)
        return [system, *self.history.messages(), question]

    def first_state(self) -> EpisodeGraphState:
        return {
            "harness_version": self.harness_version,
            "corpus": self.registry.ctx.corpus.fingerprint,
            "messages": self.initial(self.harness_version),
            "tool_choice": "auto",
            "episode": self.history.new_episode() or self.registry.state.to_dict(),
            "turn": -1,
            "calls": [],
            "next_call": 0,
            "step_no": 0,
            "counters": new_counters(),
            "final": None,
            "violation": None,
            "written": None,
        }

    # -------------------------------------------------------------- 节点

    def call_model(self, state: EpisodeGraphState) -> EpisodeGraphState:
        """调一次模型，检查“每轮恰好调用一个工具”。"""
        turn = state["turn"] + 1
        counters = state["counters"]
        if turn >= self.max_model_calls:
            return {"violation": "provider_call_limit"}
        if counters["non_note_turns"] >= self.max_turns:
            return {"violation": "max_turns"}

        # 单轮超时/断流由 call_turn 重做 1 次；其余错误或第 2 次超时往上抛给 worker
        try:
            with llm_call_scope("harness", item_no=self.item_no):
                response, seconds = call_turn(
                    self.llm, state["messages"], self.registry.schemas, self.max_tokens,
                    state["tool_choice"], turn, self.on_delta, self.should_stop,
                )
        except OutOfBudget as exc:  # 只有深度调研会：停止查找，用已经读到的
            return {"violation": exc.error_code}
        self.usage.append(response.usage)
        calls = standard_calls(response, turn)
        too_many = len(calls) > 1 and state["harness_version"] in ONE_TOOL_PER_TURN
        assistant: Message = {"role": "assistant", "content": response.content}
        if calls:  # 没有工具调用时不带这个字段：DeepSeek 官方接口收到空列表会返回 400
            assistant["tool_calls"] = calls[:1] if too_many else calls
        if response.reasoning:
            assistant["reasoning_content"] = response.reasoning  # 思考回灌
        update: EpisodeGraphState = {
            "turn": turn,
            "messages": [assistant],
            "calls": calls,
            "next_call": 0,
            "noted": False,
            "tool_choice": "auto",
            "reply": {"reasoning": response.reasoning, "seconds": seconds,
                      "usage": response.usage},
        }
        if not calls:
            no_tool_rounds = counters["no_tool_rounds"] + 1
            update["counters"] = {**counters, "no_tool_rounds": no_tool_rounds}
            if no_tool_rounds >= 2:
                update["violation"] = "provider_protocol_retry_exhausted"
            else:
                repair = (RESEARCH_REPAIR_MESSAGE if state["harness_version"] == "research"
                          else PROTOCOL_REPAIR_MESSAGE)
                update["messages"] += [{"role": "user", "content": repair}]
                update["tool_choice"] = "required"  # 下一轮强制调用工具
        elif too_many:
            update["violation"] = "multiple_tool_calls"
        return update

    def run_one_tool(self, state: EpisodeGraphState) -> EpisodeGraphState:
        """执行这一轮的下一个工具，写一行步骤，更新上下文和停止条件。"""
        calls, index = state["calls"], state["next_call"]
        call = calls[index]
        name = call["function"]["name"]
        raw_args = call["function"]["arguments"]
        self.registry.ctx.state = EpisodeState.from_dict(self.task, state["episode"])
        result = self.registry.execute(name, raw_args)
        check_stop(self.should_stop)

        counters, violation = count_result(state["counters"], name, raw_args, result)
        next_call = index + 1
        left = self.max_turns - counters["non_note_turns"] - 1
        if state["harness_version"] == "research" and next_call == len(calls) \
                and left in (WARN_AT, 1):
            # 只写进发给模型的结果，步骤表里不记。不另发一条 user 消息：Qwen 会因此丢掉前面的思考
            told = {**result, "notice": f"还能再调用 {left} 轮工具。把找到的存下，调用 finish 收尾"}
        else:
            told = result
        messages = [tool_message(call, told)]
        if name in FINAL_TOOLS or violation is not None:
            messages += [not_executed(skipped, violation) for skipped in calls[next_call:]]
            next_call = len(calls)
        noted = state["noted"] or (name == "write_note" and result["ok"])
        turn_done = next_call == len(calls)
        if turn_done and any(c["function"]["name"] != "write_note" for c in calls):
            counters["non_note_turns"] += 1
        update: EpisodeGraphState = {
            "episode": self.registry.state.to_dict(),
            "next_call": next_call,
            "noted": noted,
            "step_no": state["step_no"] + 1,
            "counters": counters,
            "violation": violation,
            "messages": messages,
        }
        if turn_done and noted:
            update["messages"] = replace_messages(
                self._compact(state["messages"] + messages, state["harness_version"]))
        if name in FINAL_TOOLS and result["ok"] and violation is None:
            update["final"] = {"name": name, **result["data"]}

        # 思考、耗时和 token 属于整轮，只记在这一轮的第一步上，汇总时才不会重复算
        reply = state["reply"] if index == 0 else {"reasoning": None, "seconds": 0.0, "usage": {}}
        step = Step(state["step_no"], state["turn"], reply["reasoning"], name, raw_args, result,
                    reply["seconds"], reply["usage"])
        self.steps[step.step_no] = step
        if self.on_step is not None:
            self.on_step(step)
        return update

    def _compact(self, messages: list[Message], version: str) -> list[Message]:
        """写完笔记后丢掉历史，但同一轮的其他工具要留下：写笔记时模型还没看到它们的结果。"""
        compacted = compacted_messages(self.initial(version), self.registry.state, version)
        start = max(i for i, m in enumerate(messages) if m["role"] == "assistant")
        assistant, results = messages[start], messages[start + 1:]
        others = [(call, result)
                  for call, result in zip(assistant["tool_calls"], results, strict=True)
                  if call["function"]["name"] != "write_note"]
        if not others:
            return compacted
        kept = {**assistant, "tool_calls": [call for call, _ in others]}
        return [*compacted, kept, *(result for _, result in others)]

    def write_answer(self, state: EpisodeGraphState) -> EpisodeGraphState:
        """把结论和引用写成给用户看的回答（compose.py）。"""
        def on_text(text: str) -> None:
            if self.on_delta is not None:
                self.on_delta(state["turn"] + 1, "answer", text, 0)

        # 自训模型只训练过查资料，不能接着同一个对话写成段的回答
        own_dialogue = state["harness_version"] in ONE_TOOL_PER_TURN
        with llm_call_scope("compose"):
            written = compose(self.llm, self.task["question"],
                              state["final"], self.ordered_steps(), self.registry.ctx.corpus,
                              on_text=on_text, dialogue=None if own_dialogue else (
                                  state["messages"], self.registry.schemas))
        return {"written": written}
