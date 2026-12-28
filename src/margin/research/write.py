"""写初稿：只给主模型核对过的证据。写完交给 review.py 审核。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ..budget import OutOfBudget
from ..compose import drop_invalid
from ..llm import ChatModel
from .skill import Message, next_request

log = logging.getLogger(__name__)

MAX_TOKENS = 16_000  # 思考 + 1500 字以内的正文；8000 时真跑有一份写到一半就用完了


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
    """每一项合起来找到了什么、第一次查找还缺什么。

    审核时要求的补查只多带来证据：它找的是一句话，不是清单里的指标，不好判断补上了哪个。
    所以 missing 一直是第一次的结果，补查过的写明“第一次”，免得和后来找到的数对不上。
    """
    summary = []
    for item in items:
        mine = sorted((r for r in results if r["item_no"] == item["no"]), key=lambda r: r["round"])
        first = mine[0]
        summary.append({
            "no": item["no"], "name": item["name"],
            "evidence": [e for result in mine for e in result["evidence"]],
            "derived": [d for result in mine for d in result["derived"]],
            "missing": first["missing"], "not_found": first["not_found"],
            "searched_again": len(mine) > 1,
            # 没有缺项就算查完，不管子 Agent 是不是正常交卷的
            "finished": not first["missing"] or first["violation"] is None,
        })
    return summary


def _found(source: dict[str, Any]) -> list[str]:
    """查到的证据和算出来的数，一条一行。"""
    lines = []
    for e in source["evidence"]:
        value = f"{e['value']} {e['unit']}" if e["unit"] else e["value"]
        basis = "" if e["basis"] == "未写明" else f"{e['basis']}口径｜"
        if e["opposite"]:
            value += f"（负数，实际是{e['opposite']}）"
        scan = "（扫描页上认出来的，没有核对过）" if e["from_scan"] else ""
        lines.append(f"[{e['no']}] {e['subject']}｜{e['metric']}｜{e['period']}｜"
                     f"{basis}{value}{scan}")
        # 表格里的一行还有别的期间，不给，免得抄错列；文字结论的 value 就是原文
        if not e["match"].startswith("|") and e["value"] != e["match"]:
            lines.append(f"    原文：{e['match']}")
        if e["note"]:
            lines.append(f"    查找时写的说明（不是原文）：{e['note']}")
    return lines + [
        f"计算：{d['metric']} = {d['result']} {d['unit']}（算式 {d['formula']}，用到 "
        f"{''.join(f'[{no}]' for no in d['uses'])}）" for d in source["derived"]]


def _absent(source: dict[str, Any]) -> str:
    """没找到的指标，子 Agent 说明了查过哪里的一起写上。"""
    reasons = {n["metric"]: n["reason"] for n in source["not_found"]}
    return "；".join(f"{metric}（{reasons[metric]}）" if metric in reasons else metric
                    for metric in source["missing"])


def new_evidence_text(items: list[dict[str, Any]], results: list[dict[str, Any]]) -> str:
    """只写补查的结果。results 要先编好号：新查到的数可能和以前的在同一行，编号不一定是新的。"""
    names = {item["no"]: item["name"] for item in items}
    parts = []
    for result in sorted(results, key=lambda r: r["item_no"]):
        lines = [f"## {names[result['item_no']]}", *_found(result)]
        if result["missing"]:  # 写明问的是哪几个：一项最多补查 4 个问题，多出来的没有查过
            finished = result["violation"] is None
            outcome = "补查过，没有找到" if finished else "补查没有做完，还不知道有没有"
            lines.append(f"{outcome}：{_absent(result)}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def evidence_text(summary: list[dict[str, Any]]) -> str:
    """证据写成给模型看的文字，一项一节。"""
    parts = []
    for item in summary:
        lines = [f"## {item['name']}", *_found(item)]
        missing = _absent(item)
        if not item["finished"]:  # 不能说成没找到：可能是轮数或额度用完
            lines.append(f"（这一项没查完，还不知道有没有：{missing}）")
        elif missing:
            when = "第一次查找时" if item["searched_again"] else ""
            lines.append(f"{when}没有找到：{missing}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def draft_request(summary: list[dict[str, Any]]) -> Message:
    return next_request("write", f"全部证据：\n\n{evidence_text(summary)}")


def write_draft(
    llm: ChatModel, messages: list[Message], citations: list[dict[str, Any]],
    on_text: Callable[[str], None],
) -> dict[str, Any]:
    """写初稿，返回 {text}。messages：主模型到这里为止的对话，最后一条是写初稿的要求和证据。

    写不出来返回 {error}：已经查到的证据照样交付，页面显示证据和“初稿没有写成”。
    """
    def forward(kind: str, text: str) -> None:
        if kind == "content":
            on_text(text)

    # 思考型模型偶尔把长度用在思考上，正文是空的，或者写到一半就断了：再试一次。
    # 写的时候页面只显示写了多少字，重写时字数会接着往上加，写完就换成正式的初稿
    for _ in range(2):
        try:
            response = llm.complete(messages, MAX_TOKENS, on_delta=forward)
        except OutOfBudget as exc:
            return {"error": exc.error_code}
        text = response.content or ""
        if text.strip() and response.finish_reason != "length":
            break
        log.warning("初稿没有写完（正文 %s 字，finish_reason=%s）",
                    len(text), response.finish_reason)
    else:
        return {"error": "unfinished_reply"}
    return {"text": drop_invalid(text, len(citations)).strip()}
