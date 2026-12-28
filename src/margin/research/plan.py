"""列清单：找出要查的文档，决定查哪几项，认出公司和报告期。

存进 runs.checklist，等用户确认（或修改）。

这几件事一次问完。以前认报告期要单独再问一次：一次看 8 份候选，曾经把别家的 1-9 月安到鼎捷数智头上。
后来给每份候选都附上了报告期的定义和表格里的期间，合在一起问了 66 次（13 家公司），没有再认错。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict
from itertools import pairwise
from typing import Any

from pydantic import BaseModel, Field

from ..budget import OutOfBudget
from ..compose import TABLE_RULE
from ..llm import ChatModel
from ..retrieval import Corpus, HybridRetriever
from .skill import (
    DEFAULT_ITEMS,
    RULES,
    TEMPLATE,
    Message,
    Subject,
    ask_json,
    next_request,
    unknown_subject,
)

MAX_CANDIDATES = 8
MAX_TOKENS = 4000  # 思考 + 一小段 JSON
# 释义表里的“报告期、最近三年及一期 | 指 | 2022 年度……及 2025 年 1-6 月”
REPORT_PERIOD = re.compile(r"[^\n]{0,30}报告期[^\n]{0,20}指[^\n]{0,80}")
# 表头里的期间，去掉空格以后：2025年1-6月、2024年度、2025.6.30、2024年12月31日
TABLE_PERIOD = re.compile(r"20\d\d(?:年(?:度|\d{1,2}[-—–~至]\d{1,2}月|\d{1,2}月(?:\d{1,2}日|末))?"
                          r"|[-.]\d{1,2}[-.]\d{1,2})")

COMPANY = re.compile(r"(?<![一-鿿])[一-鿿（）]{2,20}?有限(?:责任)?公司")

# 重组报告书里有三套报表：上市公司自己的、标的公司的、备考合并的（假设交易已经完成编出来的）。
# 不点名的话，子 Agent 会拿备考合并的营业收入当成公司的
RESTRUCTURING = re.compile(r"重组|购买资产|收购")
OWN_REPORTS = "要本次交易前上市公司自己的数，不要标的公司的，也不要备考合并报表的。"


class OwnItem(BaseModel):
    """模板里没有、模型自己写的一项。只写要找哪几个指标，问题由程序拼（confirmed_items）。"""

    name: str = Field(min_length=1, max_length=20)  # 重名时要加序号，确认接口最多收 30 个字
    metrics: list[str] = Field(min_length=1, max_length=4)


class SubjectReply(BaseModel):
    """调研的是哪家公司、看哪几个期间。"""

    company: str = Field(min_length=1)
    doc_type: str = Field(min_length=1)
    period: str = Field(min_length=1)
    period_end: str = Field(min_length=1)
    last_year: int


class PlanReply(SubjectReply):
    title: str = Field(min_length=1, max_length=40)
    documents: list[int]
    items: list[str]  # 从模板里选的
    own: list[OwnItem] = []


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
        # 封面上的公司名常是一张图片，开头里看不到，只好从正文里数
        companies = Counter(name for block in blocks for name in COMPANY.findall(block["text"]))
        parts.append(f"候选 {no}：{corpus.name_of(doc_id)}\n开头：{blocks[0]['text'][:300]}\n"
                     f"文中出现最多的公司：{'、'.join(n for n, _ in companies.most_common(4))}\n"
                     f"报告期的定义：{period}\n"
                     f"表格里最常见的期间：{'、'.join(_table_periods(blocks)) or '（没有）'}")
    return "\n\n".join(parts)


def _table_periods(blocks: list[dict[str, Any]]) -> list[str]:
    """表头里出现最多的几个期间。有的文档没写报告期的定义，只能看财务表格列了哪几期。"""
    counts: Counter[str] = Counter()
    for block in blocks:
        lines = block["text"].split("\n")
        for head, rule in pairwise(lines):
            if TABLE_RULE.fullmatch(rule.strip()):
                counts.update(set(TABLE_PERIOD.findall(re.sub(r"\s", "", head))))
    return [period for period, _ in counts.most_common(6)]


def _opening(corpus: Corpus, asked: str, doc_ids: list[str]) -> list[Message]:
    """主模型这个对话的开头：总规则、列清单的要求和候选文档。"""
    return [{"role": "system", "content": RULES},
            next_request("plan", f"用户的要求：{asked}\n\n{_describe(corpus, doc_ids)}")]


def make_plan(llm: ChatModel, corpus: Corpus, question: str, doc_ids: list[str]) -> dict[str, Any]:
    """列出清单。返回存进 runs.checklist 的内容，外加 title。

    模型的回复不能用时退回默认清单，文档选搜索结果的第一份，用户可以在确认时改；subject 是 None。
    """
    try:
        reply = ask_json(llm, _opening(corpus, question, doc_ids), MAX_TOKENS, PlanReply)
    except OutOfBudget:  # 第一次问到一半断了，剩下的额度不够再问一次
        reply = None
    chosen = doc_ids[:1]
    names = list(DEFAULT_ITEMS)
    own: list[OwnItem] = []
    if reply is not None:
        chosen = [doc_ids[no - 1] for no in dict.fromkeys(reply.documents)
                  if 1 <= no <= len(doc_ids)]
        # 模型有时把模板那一行连同后面的说明一起抄来（“盈利能力：合并口径的……”），只认冒号前的名字
        copied = [item.split("：")[0].strip() for item in reply.items]
        own = _distinct(reply.own)
        # 一项都没认出来时用默认清单，不能给用户一张空的
        names = [name for name in dict.fromkeys(copied) if name in TEMPLATE] or (
            [] if own else names)
    return {
        "title": reply.title if reply else question.strip()[:20],
        "proposed": [{"name": name} for name in names] + [item.model_dump() for item in own],
        "documents": [_reference(corpus, doc_id) for doc_id in chosen],
        "candidates": [_reference(corpus, doc_id) for doc_id in doc_ids],
        "subject": reply and reply.model_dump(include=set(Subject.__dataclass_fields__)),
    }


def _distinct(own: list[OwnItem]) -> list[OwnItem]:
    """重名的加上序号。之后都按名字找这一项，重名会查错指标：模型把一项拆成两项时可能起一样的名字，
    查别的年份的营业收入时可能还叫“盈利能力”。"""
    taken = set(TEMPLATE)
    for item in own:
        name, no = item.name, 2
        while item.name in taken:
            item.name, no = f"{name}（{no}）", no + 1
        taken.add(item.name)
    return own


def _reference(corpus: Corpus, doc_id: str) -> dict[str, Any]:
    return {"id": corpus.document_ids[doc_id], "title": corpus.name_of(doc_id)}


def subject_of(
    llm: ChatModel, corpus: Corpus, question: str, doc_ids: list[str], checklist: dict[str, Any]
) -> Subject:
    """要调研的公司和报告期。列清单时已经认过，直接用。

    用户换了文档，或者当时没认出来（包括以前列的、没有这一项的清单），拿选定的这几份重新问一次，
    只取公司和报告期，清单还是用户确认的那份。
    """
    known = checklist.get("subject")
    chosen = {corpus.document_ids[doc_id] for doc_id in doc_ids}
    if known is None or chosen != {document["id"] for document in checklist["documents"]}:
        asked = (f"{question}\n（用户后来选定了下面这些文档，不用再挑，全部选上；"
                 "公司和期间按它们填，和上面说的公司不一样时以文档为准。）")
        reply = ask_json(llm, _opening(corpus, asked, doc_ids), MAX_TOKENS, SubjectReply)
        if reply is None:
            return unknown_subject([corpus.name_of(doc_id) for doc_id in doc_ids])
        known = reply.model_dump()
    return Subject(**known)


def conversation(
    corpus: Corpus, question: str, doc_ids: list[str], items: list[dict[str, Any]],
    subject: Subject,
) -> list[Message]:
    """确认以后，主模型的对话从这里接着往下说：它列清单时看到的和答的，加上用户最后确认的结果。

    按确认的内容重新拼，不用当时的原文：没选中的候选去掉，用户改过的以改后的为准；
    重新生成和换 Worker 接着跑时，拼出来的也一样。items：confirmed_items 整理好的。
    """
    # 模板里没有的项把指标也写上：用户加的那种，名字可能只是一句话的前 30 个字
    chosen = [item["name"] if item["name"] in TEMPLATE
              else {"name": item["name"], "metrics": item["metrics"]} for item in items]
    reply = {"documents": list(range(1, len(doc_ids) + 1)), "items": chosen, **asdict(subject)}
    return [*_opening(corpus, question, doc_ids),
            {"role": "assistant", "content": json.dumps(reply, ensure_ascii=False)}]


def item_request(company: str, name: str, metrics: list[str], hint: str = "") -> str:
    """交给子 Agent 的一项。它只看得到这些，所以要写明是哪家公司。"""
    wanted = "\n".join(f"{no}. {metric}" for no, metric in enumerate(metrics, 1))
    return (f"公司：{company}\n这一项：{name}\n要找的内容：\n{wanted}"
            + (f"\n说明：{hint}" if hint else ""))


def confirmed_items(checklist: dict[str, Any], subject: Subject) -> list[dict[str, Any]]:
    """用户确认的每一项，要找的指标和交给子 Agent 的话都填好。编号从 1 开始，0 留给主流程。

    模板里没有的项有两种：模型写的，指标存在 proposed 里，确认时只传名字；
    用户自己加的，要查什么就是他写的那句话，长的放在 question 里，name 是前 30 个字。
    """
    own = {item["name"]: item["metrics"] for item in checklist["proposed"] if "metrics" in item}
    items = []
    for no, chosen in enumerate(checklist["confirmed"], 1):
        name = chosen["name"]
        if name in TEMPLATE:
            hint = TEMPLATE[name].get("hint", "")
            if TEMPLATE[name].get("report_lines") and RESTRUCTURING.search(subject.doc_type):
                hint += OWN_REPORTS
            metrics = [subject.fill(metric) for metric in TEMPLATE[name]["metrics"]]
        else:
            hint = ""
            metrics = own.get(name) or [chosen.get("question") or name]
        items.append({"no": no, "name": name, "metrics": metrics,
                      "question": item_request(subject.company, name, metrics, hint),
                      "report_lines": TEMPLATE.get(name, {}).get("report_lines", False)})
    return items
