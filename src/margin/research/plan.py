"""列清单：找出要查的文档，认出公司和报告期，决定查哪几项。

清单存进 runs.checklist，等用户确认（或修改）以后才开始查。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from ..llm import ChatModel
from ..retrieval import Corpus, HybridRetriever
from .skill import DEFAULT_ITEMS, TEMPLATE, Subject, ask_json, unknown_subject

MAX_CANDIDATES = 8
MAX_OWN_ITEMS = 2
MAX_TOKENS = 2500  # 思考 + 一小段 JSON
# 释义表里的“报告期、最近三年及一期 | 指 | 2022 年度……及 2025 年 1-6 月”
REPORT_PERIOD = re.compile(r"[^\n]{0,30}报告期[^\n]{0,20}指[^\n]{0,80}")


class OwnItem(BaseModel):
    """模型按用户的问题自己加的一项。"""

    name: str = Field(min_length=1, max_length=30)
    question: str = Field(min_length=1, max_length=300)
    metrics: list[str] = Field(min_length=1, max_length=4)


class PlanReply(BaseModel):
    title: str = Field(min_length=1, max_length=40)
    company: str = Field(min_length=1)
    doc_type: str = Field(min_length=1)
    period: str = Field(min_length=1)
    period_end: str = Field(min_length=1)
    last_year: int
    documents: list[int]
    optional: list[str] = []
    own: list[OwnItem] = []

    def subject(self) -> Subject:
        return Subject(self.company, self.doc_type, self.period, self.period_end, self.last_year)


def candidates(
    corpus: Corpus, retriever: HybridRetriever, question: str
) -> list[str]:
    """按用户的问题找出可能要查的文档。限定了范围时就是范围里的全部。"""
    if retriever.out_of_scope is not None:
        return list(retriever.doc_rows)
    found = retriever.search_docs(question, 3 * MAX_CANDIDATES)["results"]
    # 库里的法规没有起名字，也不是哪家公司的文件，不当候选
    return [row["doc_id"] for row in found if row["doc_id"] in corpus.names][:MAX_CANDIDATES]


def _describe(corpus: Corpus, doc_ids: list[str]) -> str:
    """每份文档的名字、开头和报告期，够模型认出是谁的什么文件。"""
    parts = []
    for no, doc_id in enumerate(doc_ids, 1):
        blocks = corpus.by_doc[doc_id]
        period = next((m.group(0) for block in blocks
                       if (m := REPORT_PERIOD.search(block["text"]))), "（没有找到）")
        parts.append(f"候选 {no}：{corpus.name_of(doc_id)}\n开头：{blocks[0]['text'][:300]}\n"
                     f"报告期的定义：{period}")
    return "\n\n".join(parts)


def make_plan(llm: ChatModel, corpus: Corpus, question: str, doc_ids: list[str]) -> dict[str, Any]:
    """列出清单。返回存进 runs.checklist 的内容，外加 title。

    模型的回复不能用时退回默认清单：文档选搜索结果的第一份，公司和期间用笼统的说法，
    用户可以在确认时改。
    """
    reply = ask_json(llm, "plan", f"用户的要求：{question}\n\n{_describe(corpus, doc_ids)}",
                     MAX_TOKENS, PlanReply)
    chosen = doc_ids[:1]
    names = list(DEFAULT_ITEMS)
    own: list[OwnItem] = []
    if reply is not None:
        chosen = [doc_ids[no - 1] for no in dict.fromkeys(reply.documents)
                  if 1 <= no <= len(doc_ids)]
        names += [name for name in dict.fromkeys(reply.optional)
                  if name in TEMPLATE and name not in names]
        own = [item for item in reply.own if item.name not in TEMPLATE][:MAX_OWN_ITEMS]
    return {
        "title": reply.title if reply else question.strip()[:20],
        "proposed": [{"name": name} for name in names] + [item.model_dump() for item in own],
        "documents": [_reference(corpus, doc_id) for doc_id in chosen],
        "candidates": [_reference(corpus, doc_id) for doc_id in doc_ids],
        "subject": vars(reply.subject()) if reply else None,
    }


def _reference(corpus: Corpus, doc_id: str) -> dict[str, Any]:
    return {"id": corpus.document_ids[doc_id], "title": corpus.name_of(doc_id)}


def subject_of(llm: ChatModel, corpus: Corpus, checklist: dict[str, Any], question: str,
               doc_ids: list[str]) -> Subject:
    """最后确认的这些文档是哪家公司的、报告期是什么。用户换了文档，就按换过的重新认一次。"""
    proposed = {document["id"] for document in checklist["documents"]}
    if checklist["subject"] and proposed == {corpus.document_ids[doc_id] for doc_id in doc_ids}:
        return Subject(**checklist["subject"])
    reply = ask_json(llm, "plan", f"用户的要求：{question}\n用户已经选定了下面这些文档，"
                     f"按它们填写。\n\n{_describe(corpus, doc_ids)}", MAX_TOKENS, PlanReply)
    if reply is None:
        return unknown_subject([corpus.name_of(doc_id) for doc_id in doc_ids])
    return reply.subject()


def confirmed_items(checklist: dict[str, Any], subject: Subject) -> list[dict[str, Any]]:
    """用户确认的每一项，要问的问题和应该找到的指标都填好。编号从 1 开始，0 留给主流程。"""
    own = {item["name"]: item for item in checklist["proposed"] if "question" in item}
    items = []
    for no, chosen in enumerate(checklist["confirmed"], 1):
        name = chosen["name"]
        if name in TEMPLATE:
            question = subject.fill(TEMPLATE[name]["question"])
            metrics = [subject.fill(metric) for metric in TEMPLATE[name]["metrics"]]
        else:
            planned = own.get(name, {})
            question = chosen.get("question") or planned.get("question") or name
            metrics = planned.get("metrics") or [name]
            # 自己加的题目里可能没写公司名，子 Agent 只看得到这一句话
            if subject.company not in question:
                question = f"根据{subject.company}的{subject.doc_type}：{question}"
        items.append({"no": no, "name": name, "question": question, "metrics": metrics,
                      "report_lines": TEMPLATE.get(name, {}).get("report_lines", False)})
    return items
