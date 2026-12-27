"""写初稿：只给主模型核对过的证据，写完由程序检查引用编号和数字。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from ..budget import OutOfBudget
from ..compose import check
from ..llm import ChatModel
from .skill import system_prompt

log = logging.getLogger(__name__)

MAX_TOKENS = 8000  # 思考 + 1500 字以内的正文
ISO_DATE = re.compile(r"(\d{4})[-.](\d{1,2})[-.](\d{1,2})")


def number_citations(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给证据的原文编号 [1] [2]……，写进每条证据的 no，返回编好号的原文。

    第一次查找的排在前面，补查的接在后面：初稿写好以后再补查，已有的编号不会变。
    几个数出自表格的同一行时，共用一个编号。计算结果用到了哪几条，也换成编号记在 uses 里。
    """
    citations: list[dict[str, Any]] = []
    numbers: dict[tuple[str, str, str], int] = {}
    for result in sorted(results, key=lambda r: (r["round"], r["item_no"])):
        for evidence in result["evidence"]:
            key = (evidence["doc_id"], evidence["block_id"], evidence["match"])
            if key not in numbers:
                numbers[key] = len(citations) + 1
                citations.append({"no": numbers[key]} | {field: evidence[field] for field in (
                    "doc_id", "block_id", "match", "before", "after", "source")})
            evidence["no"] = numbers[key]
        for derived in result["derived"]:
            derived["uses"] = sorted({result["evidence"][i]["no"] for i in derived["inputs"]})
    return citations


def summarize(items: list[dict[str, Any]], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每一项合起来找到了什么、还缺什么。补查过的，缺项以最后一次为准。"""
    summary = []
    for item in items:
        mine = sorted((r for r in results if r["item_no"] == item["no"]), key=lambda r: r["round"])
        summary.append({
            "no": item["no"], "name": item["name"],
            "evidence": [e for result in mine for e in result["evidence"]],
            "derived": [d for result in mine for d in result["derived"]],
            "missing": mine[-1]["missing"],
            # 没有缺项就算查完，不管子 Agent 是不是正常交卷的
            "finished": not mine[-1]["missing"] or mine[-1]["violation"] is None,
        })
    return summary


def evidence_text(summary: list[dict[str, Any]]) -> str:
    """证据写成给模型看的文字，一项一节。"""
    parts = []
    for item in summary:
        lines = [f"## {item['name']}"]
        for e in item["evidence"]:
            value = f"{e['value']} {e['unit']}" if e["unit"] else e["value"]
            basis = "" if e["basis"] == "未写明" else f"{e['basis']}口径｜"
            lines.append(f"[{e['no']}] {e['subject']}｜{e['metric']}｜{e['period']}｜"
                         f"{basis}{value}")
            # 表格里的一行还有别的期间，不给，免得抄错列；文字结论的 value 就是原文
            if not e["match"].startswith("|") and e["value"] != e["match"]:
                lines.append(f"    原文：{e['match']}")
        lines += [f"计算：{d['metric']} = {d['result']} {d['unit']}（算式 {d['formula']}，用到 "
                  f"{''.join(f'[{no}]' for no in d['uses'])}）" for d in item["derived"]]
        if item["missing"]:
            lines.append(f"没有找到：{'、'.join(item['missing'])}")
        if not item["finished"]:
            lines.append("（这一项没查完）")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def write_draft(
    llm: ChatModel, question: str, company: str, summary: list[dict[str, Any]],
    citations: list[dict[str, Any]], on_text: Callable[[str], None],
) -> dict[str, Any]:
    """写初稿，返回 {text, citations, unverified}。

    写不出来返回 {error}：已经查到的证据照样交付，页面显示证据和“初稿没有写成”。
    """
    content = (f"用户的要求：{question}\n公司：{company}\n\n全部证据：\n\n{evidence_text(summary)}")
    messages = [{"role": "system", "content": system_prompt("write")},
                {"role": "user", "content": content}]

    def forward(kind: str, text: str) -> None:
        if kind == "content":
            on_text(text)

    for _ in range(2):  # 思考型模型偶尔把长度全用在思考上，正文是空的：再试一次
        try:
            response = llm.complete(messages, MAX_TOKENS, on_delta=forward)
        except OutOfBudget as exc:
            return {"error": exc.error_code}
        text = response.content or ""
        if text.strip():
            break
        log.warning("写初稿时模型没有输出正文（finish_reason=%s）", response.finish_reason)
    else:
        return {"error": "empty_reply"}
    # 除了原文，算出来的数、证据写明的期间也算有出处。“2025-06-30”要写成年月日：
    # 只留下一个光秃秃的 30，初稿里编出来的“30 亿元”也会当成有出处
    computed = [f"{d['formula']} = {d['result']} {d['unit']}"
                for item in summary for d in item["derived"]]
    periods = [ISO_DATE.sub(r"\1年\2月\3日", e["period"])
               for item in summary for e in item["evidence"]]
    return check(text, question, {}, citations, computed + periods)
