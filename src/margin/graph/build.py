"""把节点连成图，并从头或从断点运行。

普通问答：

    START → call_model ⇄ run_one_tool → write_answer → END

深度调研的图在 research/graph.py，里面每一项用这里的 build_item_graph。

离线脚本和测试用 run_episode：不写回答，默认也不存断点。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from ..harness.prompt import HarnessVersion
from ..harness.tools import ToolRegistry
from ..harness.turn import OnTurnDelta, ShouldStop, Step
from ..llm import ChatModel
from .nodes import EpisodeNodes
from .state import EpisodeGraphState


class CorpusChanged(Exception):
    """文档换了新版：断点里的段落编号可能已经指向别的内容，或者选中的文档已经停用，不能接着跑。"""

    error_code = "documents_updated"


def _episode_graph(nodes: EpisodeNodes, *, answered: str, stopped: str) -> StateGraph:
    """调模型 ⇄ 执行工具。answered / stopped：交出答案以后、触发停止条件以后，分别去哪个节点。"""
    def after_model(state: EpisodeGraphState) -> str:
        if state["violation"]:
            return stopped
        return "run_one_tool" if state["calls"] else "call_model"

    def after_tool(state: EpisodeGraphState) -> str:
        if state["violation"]:
            return stopped
        if state["final"]:
            return answered
        return "run_one_tool" if state["next_call"] < len(state["calls"]) else "call_model"

    graph = StateGraph(EpisodeGraphState)
    graph.add_node("call_model", nodes.call_model)
    graph.add_node("run_one_tool", nodes.run_one_tool)
    graph.add_edge(START, "call_model")
    graph.add_conditional_edges("call_model", after_model,
                                ["call_model", "run_one_tool", stopped])
    graph.add_conditional_edges("run_one_tool", after_tool,
                                list({"call_model", "run_one_tool", answered, stopped}))
    return graph


def build_qa_graph(
    nodes: EpisodeNodes, saver: BaseCheckpointSaver | None, *, write_answer: bool = True
) -> CompiledStateGraph:
    if not write_answer:
        return _episode_graph(nodes, answered=END, stopped=END).compile(checkpointer=saver)
    graph = _episode_graph(nodes, answered="write_answer", stopped=END)
    graph.add_node("write_answer", nodes.write_answer)
    graph.add_edge("write_answer", END)
    return graph.compile(checkpointer=saver)


def build_item_graph(
    nodes: EpisodeNodes, collect: Callable[[EpisodeGraphState], EpisodeGraphState]
) -> CompiledStateGraph:
    """深度调研的一项：子 Agent 查资料，不管怎么停下的，最后都收下它存的证据。

    不传 saver：在别的图的节点里运行时，LangGraph 会用外面那张图的，断点按每一项分开存。
    """
    graph = _episode_graph(nodes, answered="collect", stopped="collect")
    graph.add_node("collect", collect)
    graph.add_edge("collect", END)
    return graph.compile()


def run_qa(
    nodes: EpisodeNodes,
    saver: BaseCheckpointSaver | None = None,
    thread_id: str = "offline",
    *,
    write_answer: bool = True,
) -> EpisodeGraphState:
    """运行到结束，返回最后的状态。saver 里有这个 thread_id 的断点就接着跑，没有就从头开始。"""
    graph = build_qa_graph(nodes, saver, write_answer=write_answer)
    config: dict[str, Any] = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": nodes.recursion_limit,
    }
    saved = graph.get_state(config).values if saver is not None else {}
    if "corpus" not in saved:
        saved = {}  # 没有断点；或者只存了“收到题目”就崩溃了，这时一步都没走，从头开始
    elif saved["corpus"] != nodes.registry.ctx.corpus.fingerprint:
        raise CorpusChanged
    # 有断点时必须传 None，意思是“接着跑”；传题目会从头再来。
    # 图已经跑完时传 None，直接返回最后的状态。
    # durability="sync"：断点存完才执行下一步。默认是边存边往下走，这时崩溃会重新调用一次模型，
    # 新的回复和已经写进库的步骤就对不上了
    return graph.invoke(None if saved else nodes.first_state(), config,
                        durability="sync" if saver is not None else None)


@dataclass
class Trace:
    """离线跑完一道题的记录。"""

    task: dict[str, Any]
    messages: list[dict[str, Any]]  # 最后发给模型的上下文（会被压缩）
    steps: list[Step] = field(default_factory=list)
    usage: list[dict[str, Any]] = field(default_factory=list)  # 每次模型调用的 token 用量
    final: dict[str, Any] | None = None
    violation: str | None = None


def run_episode(
    task: dict[str, Any],
    llm: ChatModel,
    registry: ToolRegistry,
    *,
    max_turns: int = 30,
    max_note_updates: int = 20,
    max_tokens: int = 8192,
    harness_version: HarnessVersion = "rc6c",
    on_delta: OnTurnDelta | None = None,
    on_step: Callable[[Step], None] | None = None,
    should_stop: ShouldStop | None = None,
) -> Trace:
    """离线解一道题：不写回答、不存断点。线上由 worker 直接用 run_qa。"""
    nodes = EpisodeNodes(task, llm, registry, harness_version, max_turns=max_turns,
                         max_note_updates=max_note_updates, max_tokens=max_tokens,
                         on_delta=on_delta, on_step=on_step, should_stop=should_stop)
    state = run_qa(nodes, write_answer=False)
    return Trace(task, state["messages"], nodes.ordered_steps(), nodes.usage,
                 state["final"], state["violation"])
