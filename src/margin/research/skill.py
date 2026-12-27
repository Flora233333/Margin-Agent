"""读 skills/research/：清单模板 checklist.yaml、总规则 SKILL.md 和每一步的提示词。

只有深度调研的主流程读它，普通问答和子 Agent（自训模型）的提示词不变。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from ..llm import ChatModel

log = logging.getLogger(__name__)

SKILL_DIR = Path(__file__).parents[1] / "skills" / "research"

# 总规则去掉开头 --- 之间的名字和介绍，那是给人看的
RULES = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").split("---\n", 2)[2].strip()
CHECKLIST: list[dict[str, Any]] = yaml.safe_load(
    (SKILL_DIR / "checklist.yaml").read_text(encoding="utf-8"))
TEMPLATE = {item["name"]: item for item in CHECKLIST}
DEFAULT_ITEMS = [item["name"] for item in CHECKLIST if item["default"]]

Reply = TypeVar("Reply", bound=BaseModel)


def system_prompt(step: str) -> str:
    """总规则 + 这一步的提示词（plan / subject / evidence / write）。"""
    return f"{RULES}\n\n{(SKILL_DIR / f'{step}.md').read_text(encoding='utf-8').strip()}"


def ignore(_kind: str, _text: str) -> None:
    """收到片段什么也不做。传它是为了走流式：60 秒没有新内容就能发现接口卡住了。"""


def ask_json(llm: ChatModel, step: str, content: str, max_tokens: int,
             reply_type: type[Reply]) -> Reply | None:
    """请模型按 JSON 回答。格式不对就再问一次，还不对返回 None。"""
    messages = [{"role": "system", "content": system_prompt(step)},
                {"role": "user", "content": content}]
    for _ in range(2):
        text = llm.complete(messages, max_tokens, on_delta=ignore).content or ""
        # 模型偶尔会把 JSON 包在 ```json 代码块里，只取第一个 { 到最后一个 } 之间
        match = re.search(r"\{.*\}", text, re.DOTALL)
        try:
            return reply_type.model_validate_json(match.group(0) if match else text)
        except ValidationError as exc:
            log.warning("%s 这一步的回复不是要求的 JSON：%s", step, exc.errors(
                include_url=False, include_input=False)[:3])
    return None


@dataclass
class Subject:
    """调研的是谁、看哪几个期间。填进清单模板的花括号里。"""

    company: str
    doc_type: str
    period: str
    period_end: str
    last_year: int | None

    def fill(self, template: str) -> str:
        year = self.last_year
        return template.format(
            company=self.company, doc_type=self.doc_type, period=self.period,
            period_end=self.period_end,
            last_year=f"{year} 年度" if year else "最近一个完整年度",
            year_before=f"{year - 1} 年度" if year else "再往前一个年度",
        )


def unknown_subject(document_names: list[str]) -> Subject:
    """模型没认出公司和报告期时，用文档名和笼统的说法代替。"""
    return Subject("、".join(document_names), "内容", "最近一期", "最近一期末", None)
