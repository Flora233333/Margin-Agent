"""交卷前提醒：自训模型调用 finalize 时先检查引用，有问题退回去，每种最多一次。

实测（计划 9.2）：不限定文档时，24 次里有 6 次查成了别家公司的文档，提醒一次后全部找了回来；
漏引的数字提醒后也都补上了。提示词和工具说明不改，只是 finalize 多了两种错误结果：

    citation_other_document  问题里写了公司名，引用的却是别家公司的文档
    citation_incomplete      答案里的数字，在引用的原文里找不到

评测（80 题）不用它，成绩才能和以前的比。
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from ..answers import round_half_up
from .args import FinalizeArgs
from .base import ToolContext, ToolError, ToolFn

NUMBER = re.compile(r"\d[\d,，]*(?:\.\d+)?")
YEAR = re.compile(r"(19|20)\d\d")
# 元、千元、万元、百万元、亿元之间换算，小数点要移动几位
UNIT_SHIFTS = (0, 1, 2, 3, 4, 5, 6, 8)


def with_reminders(finalize: ToolFn) -> ToolFn:
    def finalize_after_checking(ctx: ToolContext, args: FinalizeArgs) -> dict[str, Any]:
        # 一条都没引用时不管：finalize 自己会提醒
        if ctx.state.citations:
            _check_documents(ctx)
            _check_numbers(ctx, args.answers)
        return finalize(ctx, args)

    return finalize_after_checking


def _remind(ctx: ToolContext, error: ToolError) -> None:
    if error.code not in ctx.state.reminded:
        ctx.state.reminded.append(error.code)
        raise error


def _check_documents(ctx: ToolContext) -> None:
    aliases = ctx.retriever.aliases
    if aliases is None or ctx.retriever.out_of_scope is not None:
        return  # 已经限定了只能查哪几份文档，不会查错公司
    entities = {entity for row in aliases.search(ctx.state.task["question"])
                for entity in row["matched_entities"]}
    # 同一家公司有几年的年报时，search 只给出其中一份，这里要全部算上
    named = {alias.doc_id for alias in aliases.aliases if alias.normalized in entities}
    cited = {citation["doc_id"] for citation in ctx.state.citations}
    if not named or cited <= named:
        return
    titles = ctx.corpus.titles
    _remind(ctx, ToolError(
        "citation_other_document",
        {"cited_documents": [{"doc_id": d, "title": titles[d]} for d in sorted(cited - named)],
         "documents_matching_question": [{"doc_id": d, "title": titles[d]}
                                         for d in sorted(named)[:5]]},
        "check whether the cited documents belong to the entity asked about; if not, search and "
        "read the matching document, cite it and submit corrected answers; if they do, call "
        "finalize again",
    ))


def _check_numbers(ctx: ToolContext, answers: list[str]) -> None:
    quoted = [Decimal(n) for citation in ctx.state.citations
              for n in _plain_numbers(citation["matched_text"])]
    missing = [n for answer in answers for n in _plain_numbers(answer)
               if ("." in n or len(n) >= 4) and not YEAR.fullmatch(n)  # 太短的、年份不查
               and not any(_same_amount(Decimal(n), q) for q in quoted)]
    if missing:
        _remind(ctx, ToolError(
            "citation_incomplete",
            {"numbers_without_citation": missing, "cited_quotes": len(ctx.state.citations)},
            "cite the source row that contains each listed number, then call finalize again; "
            "if a number was calculated, call finalize again without new citations",
        ))


def _plain_numbers(text: str) -> list[str]:
    return [re.sub(r"[,，]", "", n) for n in NUMBER.findall(text)]


def _same_amount(answer: Decimal, quoted: Decimal) -> bool:
    """换了单位也算同一个数：原文 104,492.87（万元），答案 10.45（亿元）。

    不这样的话，它会以为没有引用，白白多查很多轮（计划 9.2 里有一次因此用完了轮数）。
    """
    digits = -answer.as_tuple().exponent
    return any(round_half_up(quoted.scaleb(shift), digits) == answer
               for places in UNIT_SHIFTS for shift in (places, -places))
