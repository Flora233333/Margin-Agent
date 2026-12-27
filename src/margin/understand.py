"""理解题目（PLAN §5.8 ①）：用执行这道题的同一个模型、一份独立的提示词，从问题里得出四样东西：

    title          左栏和标题栏显示的提纲（不再显示问题原句），例如“广晟控股 2022 年营业收入”
    label          结论旁边的一行说明，例如“广晟控股 · 2022 年营业收入（亿元）”
    answer_format  答案格式（num / pct / date / tf / text），finalize 按它规范化短答案；用户不再手选
    research       这个问题是不是更适合做深度调研；是的话页面问一句，用户点了才启动

提示词在 prompts/understand.txt，不放进 harness/prompts/
（那里是自训模型训练时用的接口，不能随便改）。
实验 E4（2026-10-06，DeepSeek）：耗时中位数 5.7 秒，所以 worker 让它和 Harness 并行。
实验 E6（同日，214 道题）：格式判断一致率 98%（换提示词前 94%）。提示词让模型拿不准时选具体格式：
判错了有 worker 的“按文本收下”兜底（D25），把数值题判成 text 则结论不会以大字显示。

失败（网关报错、超时、模型没按格式输出）不能让这道题失败：
退回“问题前 20 个字 + 文本格式”，记一条日志。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Literal

import redis
from pydantic import BaseModel, Field, PrivateAttr
from sqlalchemy.exc import OperationalError

from .lease import AttemptDeadlineExceeded, LeaseLost
from .llm import ChatModel, LLMCallAborted
from .semaphore import SlotWaitCancelled

log = logging.getLogger(__name__)

PROMPT = (Path(__file__).parent / "prompts" / "understand.txt").read_text(encoding="utf-8")
MAX_TOKENS = 2000  # 思考 + 一小段 JSON；E4 里最长的回复远小于这个数


class Understanding(BaseModel):
    title: str = Field(min_length=1, max_length=40)
    label: str | None = Field(default=None, max_length=80)
    answer_format: Literal["num", "pct", "date", "tf", "text"]
    research: bool = False
    # 内部降级标记用 PrivateAttr 保存，不参与模型输出 JSON 的字段校验：
    # 即使模型在 JSON 里误输出了非布尔类型的 "degraded": "unknown"，也会被默认 extra="ignore" 忽略。
    _degraded: bool = PrivateAttr(default=False)

    @property
    def degraded(self) -> bool:
        return self._degraded


def fallback(question: str) -> Understanding:
    title = question.strip()[:20] or question[:20]
    item = Understanding(title=title, answer_format="text")
    item._degraded = True
    return item


def understand(llm: ChatModel, question: str) -> Understanding:
    messages = [{"role": "system", "content": PROMPT}, {"role": "user", "content": question}]
    try:
        reply = llm.complete(messages, MAX_TOKENS).content or ""
        # 模型偶尔会把 JSON 包在 ```json 代码块里，只取第一个 { 到最后一个 } 之间
        match = re.search(r"\{.*\}", reply, re.DOTALL)
        return Understanding.model_validate_json(match.group(0) if match else reply)
    except (
        LeaseLost,
        AttemptDeadlineExceeded,
        LLMCallAborted,
        SlotWaitCancelled,
        redis.RedisError,
        OperationalError,
    ):
        # 租约已丢、取消排队、或治理 Redis / PG 复核故障：交给 worker 收口，不当成模型报错吞掉
        raise
    except Exception as exc:  # 外部模型报错、超时或 JSON 格式不对：退回默认值，不影响答题
        log.warning("理解题目失败，使用默认标题和文本格式：%s", type(exc).__name__)
        return fallback(question)
