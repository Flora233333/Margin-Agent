"""初始消息与笔记压缩消息模板（支持 rc6c 与 rc6c_v2 双协议对照）。

system 提示词原样复制自训练侧冻结文件（不要改动措辞，改一个字都可能改变自训模型行为）：
- `prompts/system_rc6c.txt`：线上默认协议（与 C2 / C3 训练完全一致）；
- `prompts/system_rc6c_v2.txt`：G4 笔记专项 RL 协议（紧凑四段式笔记规则 + 压缩后一行只读已读状态）；
- `prompts/system_multi_tool.txt`：给 DeepSeek 等通用模型用，和 rc6c 只差一句：一轮可以调多个工具；
- `skills/research/search.md`：深度调研的子 Agent，工具也是另一套（research/tools.py）。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

HarnessVersion = Literal["rc6c", "rc6c_v2", "multi_tool", "research"]
ONE_TOOL_PER_TURN = ("rc6c", "rc6c_v2")  # 自训模型按“一轮一个工具”训练
COMPACTED_STATUS_MAX_BLOCKS = 30

_PROMPTS_DIR = Path(__file__).parent / "prompts"
SYSTEM_PROMPT = (_PROMPTS_DIR / "system_rc6c.txt").read_text(encoding="utf-8")
SYSTEM_PROMPTS: dict[str, str] = {
    "rc6c": SYSTEM_PROMPT,
    "rc6c_v2": (_PROMPTS_DIR / "system_rc6c_v2.txt").read_text(encoding="utf-8"),
    "multi_tool": (_PROMPTS_DIR / "system_multi_tool.txt").read_text(encoding="utf-8"),
    "research": (Path(__file__).parents[1] / "skills" / "research" / "search.md").read_text(
        encoding="utf-8"),
}


def render_question(task: dict[str, Any]) -> str:
    """题目 + 选项。选项可以是 {"A": "...", ...} 或 ["...", "..."]。"""
    parts = [str(task["question"]).strip()]
    options = task.get("options")
    if isinstance(options, dict) and options:
        parts += ["选项：", "\n".join(f"{k}. {options[k]}" for k in sorted(options))]
    elif isinstance(options, list) and options:
        parts += ["选项：", "\n".join(f"{chr(65 + i)}. {v}" for i, v in enumerate(options))]
    return "\n".join(parts)


def initial_messages(
    task: dict[str, Any], *, harness_version: HarnessVersion = "rc6c"
) -> list[dict[str, Any]]:
    """构造每题开头的 [system, user] 固定前缀；默认走 rc6c，切到 rc6c_v2 时换用 v2 提示词。"""
    if harness_version not in SYSTEM_PROMPTS:
        raise ValueError(f"不支持的 harness_version: {harness_version!r}")
    return [
        {"role": "system", "content": SYSTEM_PROMPTS[harness_version]},
        {"role": "user", "content": render_question(task)},
    ]


def format_read_block_label(doc_id: str, block_id: str) -> str:
    """把已读 (doc_id, block_id) 格式化成训练侧 open_loop 一致的短标签（防前缀重复）。"""
    if block_id == doc_id or block_id.startswith(f"{doc_id}_"):
        return block_id
    return f"{doc_id}/{block_id}"


def format_compacted_status_line(
    read_blocks: Sequence[str],
    cited_count: int,
    *,
    max_blocks: int = COMPACTED_STATUS_MAX_BLOCKS,
) -> str:
    """rc6c_v2 压缩后附在笔记下方的一行只读状态，明确告知模型已读 block 与引用记录仍在。"""
    total = len(read_blocks)
    if total > max_blocks:
        shown = ", ".join(read_blocks[:max_blocks]) + ", ..."
    else:
        shown = ", ".join(read_blocks)
    return (
        f"系统状态：已读 block=[{shown}]（共 {total} 个）, "
        f"已成功 cite={cited_count} 条（压缩不会清除已读与引用记录，无需为保留引用而重读）"
    )


def note_message(
    revision: int,
    note: str,
    *,
    read_blocks: Sequence[str] | None = None,
    cited_count: int | None = None,
) -> dict[str, Any]:
    """压缩后代替全部历史的那条消息：默认只剩最新笔记，rc6c_v2 额外附一行只读系统状态。"""
    content = f"工作笔记 revision={revision}：\n{note}"
    if read_blocks is not None or cited_count is not None:
        status_line = format_compacted_status_line(read_blocks or [], int(cited_count or 0))
        content = f"{content}\n{status_line}"
    return {"role": "user", "content": content}


# 模型这一轮没有调用工具时，追加这条提醒，并要求下一轮必须调用工具。
PROTOCOL_REPAIR_MESSAGE = (
    "本轮未调用工具。每轮都必须使用一个工具执行行动；如需提交答案，请调用 finalize 工具，"
    "不要直接输出答案文本。"
)
RESEARCH_REPAIR_MESSAGE = (
    "这一轮没有调用工具，写在外面的内容不会留下。还要查就接着用工具；查到的用 save_evidence 存下，"
    "都有着落了就调用 finish。"
)
