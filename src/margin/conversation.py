"""多轮问答：追问时，把这个对话前面的整个上下文接在新问题前面，一起发给模型。

不改写问题，也不为此多调用一次模型：“那母公司口径呢？”前面就是上一轮的问题、搜索、原文和回答，
模型自己看得懂在问什么。读过哪些段落也一起带过来，前面读过的可以直接引用。

每轮跑完时把上下文存进 attempts.context：
    rounds   每一轮的消息：[用户的问题, 工具调用和结果……, 最后的回答]。系统提示词不存
    episode  读过的段落等进度（EpisodeState.to_dict()）
    corpus   当时加载的是哪批文档；换过版本后，episode 里的段落编号就对不上了
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from .models import Attempt, Run

Message = dict[str, Any]

MAX_HISTORY_TOKENS = 200_000  # 前面的上下文最多这么长，超过时从最早的一轮开始去掉工具结果


@dataclass
class History:
    """追问时带上的前几轮。第一轮是空的。"""

    rounds: list[list[Message]] = field(default_factory=list)
    episode: dict[str, Any] | None = None

    def messages(self) -> list[Message]:
        return [message for messages in self.rounds for message in messages]

    def new_episode(self) -> dict[str, Any] | None:
        """新一轮开始时的工具进度：搜到过、读过什么沿用；引用、笔记和提交的答案从头来。"""
        if self.episode is None:
            return None
        return {**self.episode, "citations": [], "citation_reminded": False, "note": None,
                "note_revision": 0, "note_allowed": False, "terminal": None, "final_answers": []}

    def question_in_context(self, question: str) -> str:
        """写回答的模型看不到前几轮，把前面的问题也告诉它，否则不知道“那母公司呢”在问什么。"""
        if not self.rounds:
            return question
        earlier = "\n".join(f"- {messages[0]['content']}" for messages in self.rounds)
        return f"{question}\n\n这是追问。同一个对话里前面问过：\n{earlier}"


def estimate_tokens(value: Any) -> int:
    """粗算有多少 token，宁多勿少：实测 786 次请求，每个字符最多 0.495 个 token。"""
    return len(json.dumps(value, ensure_ascii=False)) // 2 + 1


def trim(rounds: list[list[Message]], limit: int = MAX_HISTORY_TOKENS) -> list[list[Message]]:
    """太长时，从最早的一轮开始只留问题和回答。工具调用和它的结果要一起去掉，留一半接口会报错。"""
    rounds = list(rounds)
    for i, messages in enumerate(rounds):
        if estimate_tokens(rounds) <= limit:
            break
        rounds[i] = [messages[0], messages[-1]]
    return rounds


def finished_context(
    history: History, state: dict[str, Any], prefix_length: int
) -> dict[str, Any]:
    """这一轮跑完后要存的上下文。prefix_length：系统提示词加前几轮一共多少条消息。"""
    written = state["written"]
    if written and written.get("text"):
        answer = written["text"]
    elif state["final"] and state["final"]["name"] == "finalize":
        answer = "、".join(state["final"]["submitted"])
    else:
        answer = "（这一轮没有得出结论）"
    this_round = [*state["messages"][prefix_length:], {"role": "assistant", "content": answer}]
    return {"rounds": [*history.rounds, this_round], "episode": state["episode"],
            "corpus": state["corpus"]}


def load_history(engine: Engine, run_id: int, corpus: str) -> History:
    """这一轮之前的上下文：上一轮最新一次跑完的执行里存着，它已经包含更早的各轮。

    文档换过版本时只带对话内容，读过的段落不沿用：要引用就重新搜、重新读。
    """
    with Session(engine) as session:
        run = session.get_one(Run, run_id)
        if run.conversation_id is None:
            return History()
        previous = select(Run.id).where(
            (Run.id == run.conversation_id) | (Run.conversation_id == run.conversation_id),
            Run.turn_no == run.turn_no - 1)
        context = session.scalars(
            select(Attempt.context)
            .where(Attempt.run_id == previous.scalar_subquery(), Attempt.context.is_not(None))
            .order_by(Attempt.attempt_no.desc()).limit(1)).one()
    episode = context["episode"] if context["corpus"] == corpus else None
    return History(trim(context["rounds"]), episode)
