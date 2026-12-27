"""多轮问答：追问时，把这个对话前面的整个上下文接在新问题前面，一起发给模型。

不改写问题，也不为此多调用一次模型：“那母公司口径呢？”前面就是上一轮的问题、搜索、原文和回答，
模型自己看得懂在问什么。读过哪些段落也一起带过来，前面读过的可以直接引用。

每轮跑完时把上下文存进 attempts.context：
    rounds   每一轮的消息：[用户的问题, 工具调用和结果……, 最后的回答]。系统提示词不存
    episode  读过的段落等进度（EpisodeState.to_dict()）
    corpus   当时加载的是哪批文档；换过版本后，episode 里的段落编号就对不上了
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from .budget import estimate_tokens
from .compose import CITE
from .harness.state import EpisodeState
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
        return {**self.episode, "citations": [], "citation_reminded": False,
                "reminded": [], "note": None,
                "note_revision": 0, "note_allowed": False, "terminal": None, "final_answers": []}

    def earlier(self) -> str:
        """写回答的模型看不到前几轮，把前面的问题和结论也告诉它，否则不知道“那母公司呢”在问什么。

        只给每轮回答的第一段（一句话结论）。只给问题不给结论时，它会猜前面答的是多少，
        真跑时写过“和前面的合并数相同”。引用编号去掉：那是上一轮的编号，和这一轮的对不上。
        """
        if not self.rounds:
            return ""
        rounds = "\n".join(
            f"问：{messages[0]['content']}\n答：{CITE.sub('', _first_paragraph(messages[-1]))}"
            for messages in self.rounds)
        return f"这是追问。同一个对话里前面问过（只用来看懂问题，里面的数字不是证据）：\n{rounds}"


def _first_paragraph(message: Message) -> str:
    return message["content"].split("\n\n")[0]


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


def research_context(question: str, state: dict[str, Any]) -> dict[str, Any]:
    """深度调研写完初稿后存的上下文：追问时带上初稿和证据，不带子 Agent 各自的查找过程。

    子 Agent 读过的段落合在一起沿用，追问时可以直接引用。审核时提过的意见和处理也带上：
    用户可能会问“刚才那句为什么删了”。
    """
    evidence = "\n\n".join(
        f"[{source['no']}] {source['doc_id']} · {source['block_id']}：{source['match']}"
        for source in state["final"]["sources"])
    this_round = [
        {"role": "user", "content": question},
        {"role": "user", "content": f"下面是分项查到的原文，编号和初稿里的一致：\n\n{evidence}"},
        {"role": "user", "content": _process(state)},
        {"role": "assistant", "content": state["written"].get("text", "（初稿没有写成）")},
    ]
    episodes = [EpisodeState.from_dict({}, result["episode"]) for result in state["results"]]
    merged = EpisodeState({}, searched=True)
    for episode in episodes:
        merged.searched_doc_ids |= episode.searched_doc_ids
        merged.located_pairs |= episode.located_pairs
        for block, texts in episode.visible_texts.items():
            merged.visible_texts.setdefault(block, []).extend(texts)
    return {"rounds": [this_round], "episode": merged.to_dict(), "corpus": state["corpus"]}


def _process(state: dict[str, Any]) -> str:
    """查了哪几项，审核提过什么意见、各是怎么处理的，还有哪些没定下来。"""
    lines = [f"这次调研查了：{'、'.join(item['name'] for item in state['items'])}。"]
    if state["handled"]:
        lines.append("初稿写好后逐句审核过，提过的意见和处理：")
    for r in state["handled"]:
        done = {"rewrite": f"改成“{r['new_text']}”", "delete": "删掉了这句",
                "rebut": "不同意，保留原句"}[r["action"]]
        lines.append(f"- 原句“{r['text']}”\n  意见：{r['problem']}\n  处理：{done}。{r['reason']}")
    written = state["written"]
    if written.get("to_confirm"):
        lines.append("还没定下来、已经请用户自己核对的：")
    for c in written.get("to_confirm", []):
        lines.append(f"- {c.get('text', '')}{c['problem']}{c.get('answer', '')}")
    if written.get("review", {}).get("failed"):
        lines.append("最后一轮审核没有完成，只核对了数字。")
    return "\n".join(lines)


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
