"""图的状态：LangGraph 每走一步就把它存成断点，换 Worker 后从最新的断点接着跑。

原则：接着跑需要的东西全部放在这里，节点里不留“只在内存里”的进度。
节点返回一个字典，里面有哪个字段就更新哪个字段，没有的保持不变。
"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

Message = dict[str, Any]


def replace_messages(messages: list[Message]) -> dict[str, list[Message]]:
    """节点返回它，表示整份消息换成新的（写笔记后压缩上下文）。"""
    return {"replace": messages}


def merge_messages(
    old: list[Message], new: list[Message] | dict[str, list[Message]]
) -> list[Message]:
    """messages 的合并规则：平时把新消息接在后面，压缩时整体替换。

    节点只返回新增的消息，不返回整份：LangGraph 会把每次返回的内容也存一遍，整份返回要多占一倍空间。
    """
    if isinstance(new, dict):
        return new["replace"]
    return old + new


class EpisodeGraphState(TypedDict, total=False):
    """一道题的进度。"""

    # ---- 开始时定下，之后不变 ----
    harness_version: str  # 接管时沿用开始时的提示词版本，中途改配置也不影响
    corpus: str  # 语料的标识；接管时语料已经换过，就不能接着跑（见 worker.py）
    # ---- 发给模型的上下文 ----
    messages: Annotated[list[Message], merge_messages]
    tool_choice: str
    # ---- 工具之间共享的进度（EpisodeState.to_dict()）：读过哪些段落、引用、笔记 ----
    episode: dict[str, Any]
    # ---- 这一轮模型给出的工具调用，执行到第几个 ----
    turn: int  # 最近一轮模型调用是第几轮（从 0 开始）；还没调用过是 -1
    reply: dict[str, Any]  # 这一轮的思考、耗时、token 用量，写步骤时要用
    calls: list[dict[str, Any]]
    next_call: int
    noted: bool  # 这一轮写成了笔记；整轮执行完再压缩上下文
    step_no: int  # 下一次工具调用的编号
    counters: dict[str, Any]  # 停止条件用的计数（harness/turn.py）
    # ---- 结果 ----
    final: dict[str, Any] | None  # 提交的答案，或者放弃作答的原因
    violation: str | None  # 没有正常结束时，触发了哪个停止条件
    written: dict[str, Any] | None  # 撰写好的回答
    result: dict[str, Any]  # 深度调研的一项：存下的证据和缺项（research/nodes.py）
