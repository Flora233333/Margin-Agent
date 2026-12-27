"""深度调研里由程序把关的部分：证据和原文逐条核对、算式、引用编号、清单模板。不联网、不用数据库。"""

from types import SimpleNamespace

import pytest
from research_script import CASH, DOC, RATIOS, corpus, fact

from margin.llm import LLMResponse
from margin.research.evidence import EvidenceReply, check_reply, materials_of
from margin.research.plan import confirmed_items
from margin.research.skill import CHECKLIST, Subject
from margin.research.write import number_citations, write_draft

ITEM = {"no": 1, "name": "偿债能力", "question": "？", "report_lines": True,
        "metrics": ["2025 年 6 月末的资产负债率（合并口径）", "2025 年 6 月末的流动比率"]}
OTHER_ITEM = {**ITEM, "name": "对外担保", "report_lines": False}
SUBJECT = Subject("甲公司", "募集说明书", "2025 年 1-6 月", "2025 年 6 月末", 2024)
TEXT = {"doc_id": DOC, "block_id": "t1", "section_path": ["七、对外担保", "（一）合并报表"],
        "text": "截至2025年6月末，公司对外担保余额为4,533.16万元，不存在重大未决诉讼。\n"
                "母公司净利润为-120.5万元。去年同期为-120.5万元。"}
DEBT = {"doc_id": DOC, "block_id": "d1", "section_path": ["43、一年内到期的非流动负债"],
        "text": "单位:元\n| 项目 | 期末余额 |\n| --- | --- |\n| 一年内到期的长期借款 | 200.00 |\n"
                "| 合计 | 24,740,700.00 |\n另有应收账款 3 万元。"}


def check(*evidence: dict, derived: tuple = (), item: dict = ITEM) -> dict:
    documents = corpus(7)
    documents.by_id |= {block["block_id"]: block for block in (TEXT, DEBT)}
    materials = [documents.by_id[RATIOS], documents.by_id[CASH], TEXT, DEBT]
    return check_reply(EvidenceReply(evidence=list(evidence), derived=list(derived)), item,
                       materials, documents)


def said(metric: str, value: str, quote: str, unit: str | None = None) -> dict:
    return {**fact(3, 1, metric, value, unit, "", ""), "row_label": None, "column_label": None,
            "quote": quote}


@pytest.mark.parametrize("wrong", [
    fact(1, 2, "流动比率", "1.70", "倍", "应收账款周转率(次)", "2025.6.30"),  # 数字凑巧一样
    fact(1, 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2024.12.31"),  # 上年末那一列
    # 单位是模型自己补进列名的
    fact(4, 2, "流动比率", "200.00", "万元", "一年内到期的长期借款", "期末余额(万元)"),
    fact(1, 2, "流动比率", "1.7", "倍", "流动比率(倍)", "2025.6.30"),  # 改写了数字
    fact(4, 1, "应付债券", "24,740,700.00", "元", "合计", "期末余额"),  # 别的表的合计
    said("对外担保", "533.16", "公司对外担保余额为4,533.16万元"),  # 只截了数字的一段
    said("净利润", "120.5", "母公司净利润为-120.5万元"),  # 丢了负号
    said("对外担保", "余额 9,999 万元", "公司对外担保余额为4,533.16万元"),  # 概括里的数字引文里没有
    said("对外担保", "没有", "公司不存在任何对外担保"),  # 编的原文
    said("亏损", "120.5", "120.5万元"),  # 原文里出现两次，都带负号
    {"source": 1, "metric": "缺字段"},
])
def test_evidence_that_does_not_match_the_source_is_dropped(wrong):
    """错的丢掉、记成缺项（会再补查一次），同一批里对的留下。"""
    right = fact(1, None, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30")
    result = check(wrong, right)
    assert [e["value"] for e in result["evidence"]] == ["32.72%"]
    assert result["missing"] == ITEM["metrics"]


def test_kept_evidence_carries_its_source_line_and_only_a_stated_unit():
    result = check(
        fact(2, 1, "经营现金流净额", "-4,552.41", "万元", "经营活动产生的现金流量净额",
             "2025年1-6月"),
        fact(4, 2, "一年内到期的非流动负债", "24,740,700.00", "万元", "合计", "期末余额"),
        said("对外担保", "4,533.16", "公司对外担保余额为4,533.16万元", "万元"),
        said("诉讼", "存在重大未决诉讼", "不存在重大未决诉讼"),
        item=OTHER_ITEM,
    )
    assert [e["match"] for e in result["evidence"]] == [
        "| 经营活动产生的现金流量净额 | -4,552.41 | 4,992.60 |", "| 合计 | 24,740,700.00 |",
        "公司对外担保余额为4,533.16万元", "不存在重大未决诉讼"]
    assert result["evidence"][3]["value"] == "不存在重大未决诉讼"  # 用原句，不用模型的概括
    # 第 2 条的表写的是“单位：元”，模型写成万元差了一万倍：去掉单位
    assert [e["unit"] for e in result["evidence"]] == ["万元", None, "万元", None]
    assert result["evidence"][0]["source"] == {
        "document_id": 7, "name": "甲公司募集说明书", "regions": None}
    assert result["missing"] == []


def test_calculations_are_done_by_code_and_only_on_verified_evidence_of_the_same_unit():
    now, bad, before = (
        fact(1, 1, "资产负债率", value, None, "资产负债率(合并)", column) | {"id": id_}
        for id_, value, column in (("E1", "32.72%", "2025.6.30"), ("E2", "99.99%", "2025.6.30"),
                                   ("E3", "31.34%", "2024.12.31")))
    times = fact(1, 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2025.6.30") | {"id": "E4"}

    def rule(expression: str) -> dict:
        return {"metric": "变化", "expression": expression, "unit": "个百分点"}

    result = check(now, bad, before, times, derived=(
        rule("E1 - E3"), rule("E1 - E2"), rule("E1 - E4"), rule("E1 - E9"), rule("E1 -")))
    assert [(d["result"], d["formula"], d["inputs"]) for d in result["derived"]] == [
        ("1.38", "32.72 - 31.34", [0, 1])]


@pytest.mark.parametrize(("wanted", "row", "same"), [
    ("2024 年度的净利润（不是归属于母公司股东的净利润）", '五、净利润(净亏损以"-"号填列)', True),
    ("2024 年度的净利润（不是归属于母公司股东的净利润）", "归属于母公司股东的净利润", False),
    ("2024 年度的营业收入", "其中:营业收入", True),
    ("2024 年度的营业收入", "一、营业总收入", False),
    ("2024 年末的资产负债率（合并口径）", "资产负债率(合并)", True),
    ("2024 年末的资产负债率（合并口径）", "资产负债率(母公司)", False),
])
def test_similar_statement_lines_are_not_confused(wanted, row, same):
    block = {"doc_id": DOC, "block_id": "x", "section_path": [],
             "text": f"| 项目 | 2024年 |\n| --- | --- |\n| {row} | 5.00 |"}
    documents = corpus(7)
    documents.by_id["x"] = block
    reply = EvidenceReply(evidence=[fact(1, 1, "指标", "5.00", None, row, "2024年")])
    result = check_reply(reply, {**ITEM, "metrics": [wanted]}, [block], documents)
    assert (result["missing"] == []) is same


def test_later_evidence_never_renumbers_earlier_citations():
    """补查的结果不管从哪一项来，编号都接在后面；同一行原文只占一个编号。"""
    def result(item_no: int, round_: int, *lines: str) -> dict:
        return {"item_no": item_no, "round": round_, "derived": [], "evidence": [
            {"doc_id": DOC, "block_id": RATIOS, "match": line, "before": "", "after": "",
             "source": None} for line in lines]}

    first = [result(2, 0, "丙"), result(1, 0, "甲", "乙", "甲")]
    assert [c["match"] for c in number_citations(first)] == ["甲", "乙", "丙"]
    later = [*first, result(1, 1, "丁", "丙")]
    assert [c["match"] for c in number_citations(later)] == ["甲", "乙", "丙", "丁"]
    assert [e["no"] for e in later[2]["evidence"]] == [4, 3]


def test_long_materials_keep_cited_paragraphs_first():
    """材料太长要去掉一些时，引用过的段落不能去掉。"""
    episode = {"citations": [{"doc_id": DOC, "block_id": RATIOS}],
               "visible_texts": [[DOC, RATIOS, []], [DOC, CASH, []]]}
    documents = corpus(7)
    assert [b["block_id"] for b in materials_of(episode, documents, 10_000)] == [RATIOS, CASH]
    assert [b["block_id"] for b in materials_of(episode, documents, 100)] == [RATIOS]


def test_every_checklist_item_becomes_a_complete_question():
    """模板写错花括号、一题问太多，子 Agent 会查错或交不了卷（finalize 最多交 4 个答案）。"""
    own = {"name": "应收账款", "question": "应收账款账面价值是多少？", "metrics": ["应收账款"]}
    checklist = {"proposed": [own],
                 "confirmed": [{"name": item["name"]} for item in CHECKLIST] + [
                     {"name": "应收账款"}, {"name": "用户自己加的", "question": "有几家子公司？"}]}
    items = confirmed_items(checklist, SUBJECT)
    assert [item["no"] for item in items] == list(range(1, len(CHECKLIST) + 3))
    for item in items:
        assert "甲公司" in item["question"] and "{" not in item["question"]
        assert 1 <= len(item["metrics"]) <= 4
    assert items[-2]["question"] == "根据甲公司的募集说明书：应收账款账面价值是多少？"


def test_dates_stated_in_the_evidence_are_not_reported_as_unsourced():
    """日子出自证据的期间，不能提示用户“没有核对到”；编出来的“30 亿元”仍要提示。"""
    evidence = {"no": 1, "subject": "甲公司", "metric": "流动比率", "period": "2025-06-30",
                "basis": "合并", "value": "1.70", "unit": "倍", "match": "| 流动比率 | 1.70 |"}
    summary = [{"no": 1, "name": "偿债能力", "evidence": [evidence], "derived": [], "missing": [],
                "finished": True}]
    citations = [{"no": 1, "match": evidence["match"], "before": "", "after": ""}]
    draft = "2025 年 6 月 30 日流动比率为 1.70 倍[1]，另有担保 30 亿元。"
    llm = SimpleNamespace(complete=lambda *_, **__: LLMResponse(draft, None, []))

    written = write_draft(llm, "偿债风险？", "甲公司", summary, citations, lambda _text: None)

    assert written["unverified"] == ["30"]
