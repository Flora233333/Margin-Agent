"""深度调研的图，以及从头或从断点运行它。

    START → plan → confirm → prepare → search_item × N → collect → write → review → finish → END
                      └ 停下等用户                                           ↑  ↓ 有意见
                                                                        reply（要补查的先查再改）

第一次没查到的不自动再查一遍，初稿里写“未找到”。

每个 search_item 里面又是一张小图（graph/build.py 的 build_item_graph）。
"""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Send

from ..graph.build import CorpusChanged
from .nodes import ResearchNodes, ResearchState
from .review import MAX_SEND_BACK

SEARCH_AT_ONCE = 3  # 同时最多几个子 Agent


def build_research_graph(
    nodes: ResearchNodes, saver: BaseCheckpointSaver, *, confirmed: bool
) -> CompiledStateGraph:
    """confirmed：清单已经确认过（重新生成时沿用），不用再列一次。"""
    def search(jobs: list[Any]) -> list[Send]:
        return [Send("search_item", job) for job in jobs]

    def after_search(state: ResearchState) -> str:
        # 初稿已经写好了，说明这是处理审核意见时要求的补查
        return "reply" if "draft" in state else "write"

    def after_review(state: ResearchState) -> str:
        if state["reviews"] > MAX_SEND_BACK:  # 打回过两次，再审还有意见的，不再改了，交给用户确认
            return "finish"
        if state["issues"]:
            return "reply"
        # 这一轮没审成，主模型的反驳还没人判断。不能退给主模型：两个模型常是同一个服务，
        # 审核连不上时它多半也连不上，写好的初稿就交付不了了
        return "review" if nodes.waiting(state) else "finish"

    graph = StateGraph(ResearchState)
    graph.add_node("plan", nodes.plan)
    graph.add_node("confirm", nodes.confirm)
    graph.add_node("prepare", nodes.prepare)
    graph.add_node("search_item", nodes.search_item)
    # 几个 search_item 都做完才会走到这里一次，再决定去哪
    graph.add_node("collect", lambda _state: {})
    graph.add_node("write", nodes.write)
    graph.add_node("review", nodes.review)
    graph.add_node("reply", nodes.reply)
    graph.add_node("finish", nodes.finish)
    graph.add_edge(START, "confirm" if confirmed else "plan")
    graph.add_edge("plan", "confirm")
    graph.add_edge("confirm", "prepare")
    graph.add_conditional_edges("prepare", lambda state: search(nodes.first_jobs(state)),
                                ["search_item"])
    graph.add_edge("search_item", "collect")
    graph.add_conditional_edges("collect", after_search, ["write", "reply"])
    graph.add_conditional_edges("write", lambda state: "finish" if state["error"] else "review",
                                ["review", "finish"])
    graph.add_conditional_edges("review", after_review, ["reply", "review", "finish"])
    graph.add_conditional_edges("reply", lambda state: search(nodes.requested_jobs(state))
                                or "review", ["search_item", "review"])
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=saver)


def run_research(
    nodes: ResearchNodes, saver: BaseCheckpointSaver, thread_id: str, *, confirmed: bool
) -> ResearchState | None:
    """运行到结束，返回最后的状态；停下来等用户确认清单时返回 None。"""
    graph = build_research_graph(nodes, saver, confirmed=confirmed)
    config = {"configurable": {"thread_id": thread_id}, "max_concurrency": SEARCH_AT_ONCE}
    saved = graph.get_state(config)
    if "corpus" not in saved.values:
        start: Any = {"corpus": nodes.corpus.fingerprint}
    elif saved.values["corpus"] != nodes.corpus.fingerprint:
        raise CorpusChanged
    else:
        # 停在“等确认”的要用 Command 唤醒。传的值没有用：确认了什么，节点自己去表里读
        start = Command(resume=True) if saved.interrupts else None
    state = graph.invoke(start, config, durability="sync")
    return None if "__interrupt__" in state else state
