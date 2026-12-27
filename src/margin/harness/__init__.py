"""Agent Harness（移植自 RC6-C）：提示词、十个工具、每一轮的规则。

把它们按顺序执行起来的是 graph/（LangGraph）：
    registry = build_registry(task, corpus, retriever)
    trace = margin.graph.run_episode(task, llm, registry)
    trace.final      # 提交的答案
    trace.steps      # 每一次工具调用的思考、参数和结果
"""

from .tools import TOOLS, build_registry
from .turn import EpisodeStopped, Step

__all__ = ["TOOLS", "EpisodeStopped", "Step", "build_registry"]
