"""深度调研里由程序把关的部分：证据和原文逐条核对、算式、引用编号、清单模板。不联网、不用数据库。"""

import json

import pytest
from research_script import CASH, DOC, PLAN, RATIOS, corpus, fact

from margin.llm import LLMResponse
from margin.research.evidence import EvidenceReply, check_reply, materials_of
from margin.research.plan import confirmed_items, conversation, make_plan
from margin.research.skill import CHECKLIST, Subject
from margin.research.write import new_evidence_text, number_citations, write_draft

ITEM = {"no": 1, "name": "偿债能力", "question": "？", "report_lines": True,
        "metrics": ["2025 年 6 月末的资产负债率（合并口径）", "2025 年 6 月末的流动比率"]}
OTHER_ITEM = {**ITEM, "name": "对外担保", "report_lines": False}
SUBJECT = Subject("甲公司", "募集说明书", "2025 年 1-6 月", "2025 年 6 月末", 2024)
TEXT = {"doc_id": DOC, "block_id": "t1", "section_path": ["七、对外担保", "（一）合并报表"],
        "from_scan": False,
        "text": "截至2025年6月末，公司对外担保余额为4,533.16万元，不存在重大未决诉讼。\n"
                "母公司净利润为-120.5万元。去年同期为-120.5万元。"}
DEBT = {"doc_id": DOC, "block_id": "d1", "section_path": ["43、一年内到期的非流动负债"],
        "from_scan": False,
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
    """错的丢掉、记成缺项，同一批里对的留下。"""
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


@pytest.mark.parametrize(("expression", "stated", "unit"), [
    ("E1 + E2", "亿元", "万元"),  # 模型把单位写大了一万倍：按参加计算的数来
    ("(E1 - E2) / E2 * 100", "%", "%"),
    ("E1 / E2", "倍", "倍"),
    ("round((E1 / E2 - 1) * 100, 2)", "%", "%"),
    ("((E1 / E2) ** (1 / 3) - 1) * 100", "%", "%"),  # 三年复合增长率
    ("E1 / ((E1 + E2) / 2) * 100", "%", "%"),
    ("E1 / E2", "%", None),  # 没有乘 100，不能写成百分比
    ("E1 / E2 * 100%", "%", None),  # 100% 就是 1，等于没有乘
    ("E1 / E2", "万元", None),
    ("(E1 + E2) / 10000", "亿元", None),  # 换算的倍数核对不了
])
def test_unit_of_a_calculation_follows_the_expression(expression, stated, unit):
    """单位写错差一万倍，而后面的审核会相信程序算出来的数，所以单位也要由程序定。"""
    debts = [fact(1, None, name, value, "万元", "", "") | {"id": id_, "row_label": None,
                                                         "column_label": None, "quote": quote}
             for id_, name, value, quote in (
                 ("E1", "担保", "100", "担保余额100万元"), ("E2", "质押", "50", "质押余额50万元"))]
    block = {**TEXT, "text": "担保余额100万元，质押余额50万元。"}
    documents = corpus(7)
    documents.by_id["t1"] = block
    result = check_reply(EvidenceReply(evidence=debts, derived=[
        {"metric": "合计", "expression": expression, "unit": stated}]), OTHER_ITEM, [block],
        documents)
    assert [d["unit"] for d in result["derived"]] == ([unit] if unit else [])


@pytest.mark.parametrize("no", [4, -1])
def test_wrong_metric_number_does_not_break_the_item(no):
    """补查时清单只剩一两个指标，模型还写着原来的第 4 个：这一条照样核对，不能让整份调研失败。"""
    result = check(fact(1, no, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30"))
    assert [e["metric_no"] for e in result["evidence"]] == [None]
    assert result["missing"] == ITEM["metrics"]


@pytest.mark.parametrize(("wanted", "row", "same"), [
    ("2024 年度的净利润（不是归属于母公司股东的净利润）", '五、净利润(净亏损以"-"号填列)', True),
    ("2024 年度的净利润（不是归属于母公司股东的净利润）", "归属于母公司股东的净利润", False),
    ("2024 年度的营业收入", "其中:营业收入", True),
    ("2024 年度的营业收入", "一、营业总收入", False),
    ("2024 年末的资产负债率（合并口径）", "资产负债率(合并)", True),
    ("2024 年末的资产负债率（合并口径）", "资产负债率(扣除代理款)(%)", False),
    ("2024 年末的资产负债率（合并口径）", "资产负债率(母公司)", False),
])
def test_similar_statement_lines_are_not_confused(wanted, row, same):
    block = {"doc_id": DOC, "block_id": "x", "section_path": [], "from_scan": False,
             "text": f"| 项目 | 2024年 |\n| --- | --- |\n| {row} | 5.00 |"}
    documents = corpus(7)
    documents.by_id["x"] = block
    reply = EvidenceReply(evidence=[fact(1, 1, "指标", "5.00", None, row, "2024年")])
    result = check_reply(reply, {**ITEM, "metrics": [wanted]}, [block], documents)
    assert (result["missing"] == []) is same


@pytest.mark.parametrize("value, found", [("11.64", True), ("14.04", False)])
def test_row_label_in_two_columns_is_read_as_a_whole(value, found):
    """真跑过：模型只写了后一列“合并”，查对的资产负债率被丢掉，初稿写成“未找到”。
    把母公司那一行说成合并口径的，仍然要丢掉。"""
    block = {"doc_id": DOC, "block_id": "x", "section_path": [], "from_scan": False,
             "text": "| 主要财务指标 | 主要财务指标 | 2025年6月30日 |\n| --- | --- | --- |\n"
                     "| 资产负债率(%) | 母公司 | 14.04 |\n| 资产负债率(%) | 合并 | 11.64 |"}
    documents = corpus(7)
    documents.by_id["x"] = block
    row = "合并" if found else "母公司"
    reply = EvidenceReply(evidence=[fact(1, 1, "资产负债率", value, "%", row, "2025年6月30日")])
    wanted = "2025 年 6 月末的资产负债率（合并口径）"
    result = check_reply(reply, {**ITEM, "metrics": [wanted]}, [block], documents)
    assert (result["missing"] == []) is found


def test_later_evidence_never_renumbers_earlier_citations():
    """补查的结果不管从哪一项来，编号都接在后面；同一行原文只占一个编号。"""
    def result(item_no: int, round_: int, *lines: str) -> dict:
        return {"item_no": item_no, "round": round_, "derived": [], "evidence": [
            {"doc_id": DOC, "block_id": RATIOS, "match": line, "before": "", "after": "",
             "source": None} for line in lines]}

    first = [result(2, 0, "丙"), result(1, 0, "甲", "乙", "甲")]
    assert [c["match"] for c in number_citations(first)] == ["甲", "乙", "丙"]
    later = [*first, result(1, 2, "丁", "丙")]
    assert [c["match"] for c in number_citations(later)] == ["甲", "乙", "丙", "丁"]
    assert [e["no"] for e in later[2]["evidence"]] == [4, 3]


def test_long_materials_keep_cited_paragraphs_first():
    """材料太长要去掉一些时，引用过的段落不能去掉。"""
    episode = {"citations": [{"doc_id": DOC, "block_id": RATIOS}],
               "visible_texts": [[DOC, RATIOS, []], [DOC, CASH, []]]}
    documents = corpus(7)
    assert [b["block_id"] for b in materials_of(episode, documents, 10_000)] == [RATIOS, CASH]
    assert [b["block_id"] for b in materials_of(episode, documents, 100)] == [RATIOS]


def test_items_with_the_same_name_keep_their_own_metrics():
    """六个指标拆成两项、名字却一样：以前后一项会盖掉前一项，前三个指标悄悄没人查。"""
    class Model:
        def complete(self, *_args, **_kwargs):
            own = [{"name": "研发", "metrics": ["甲"]}, {"name": "研发", "metrics": ["乙"]},
                   {"name": "盈利能力", "metrics": ["2022 年度的营业收入"]}]
            return LLMResponse(content=json.dumps(PLAN | {"own": own}), reasoning=None,
                               tool_calls=[], usage={})

    proposed = make_plan(Model(), corpus(7), "？", [DOC])["proposed"]
    checklist = {"proposed": proposed, "confirmed": [{"name": p["name"]} for p in proposed]}
    metrics = [item["metrics"] for item in confirmed_items(checklist, SUBJECT)]
    assert metrics[-3:] == [["甲"], ["乙"], ["2022 年度的营业收入"]]


@pytest.mark.parametrize("items, expected", [
    # 真跑过：8 次里有 2 次把模板的整行抄进来，按名字对不上，确认页上一项都没有
    (["现金流：经营活动产生的现金流量净额，最近一期和最近两个完整年度"], ["现金流"]),
    (["财务分析"], ["盈利能力", "偿债能力", "现金流", "有息债务", "对外担保", "诉讼和处罚"]),
])
def test_checklist_is_never_empty(items, expected):
    class Model:
        def complete(self, *_args, **_kwargs):
            return LLMResponse(content=json.dumps(PLAN | {"items": items, "own": []}),
                               reasoning=None, tool_calls=[], usage={})

    proposed = make_plan(Model(), corpus(7), "？", [DOC])["proposed"]
    assert [item["name"] for item in proposed] == expected


def test_unanswered_questions_of_the_second_search_are_named():
    """一项最多补查 4 个问题。只说“没有找到”，主模型会以为没派出去的第 5 个也查过了。"""
    result = {"item_no": 1, "evidence": [], "derived": [], "missing": ["甲", "乙"]}
    for violation, said_ in ((None, "没有找到：甲；乙"), ("max_turns", "还不知道有没有：甲；乙")):
        assert said_ in new_evidence_text([ITEM], [{**result, "violation": violation}])


def test_every_checklist_item_becomes_a_complete_question():
    """模板写错花括号、一题问太多，子 Agent 会查错或交不了卷（finalize 最多交 4 个答案）。"""
    own = {"name": "应收账款", "metrics": ["2025 年 6 月末的应收账款", "2024 年度的坏账损失"]}
    checklist = {"proposed": [own],
                 "confirmed": [{"name": item["name"]} for item in CHECKLIST] + [
                     {"name": "应收账款"}, {"name": "有几家", "question": "有几家子公司？"}]}
    items = confirmed_items(checklist, SUBJECT)
    assert [item["no"] for item in items] == list(range(1, len(CHECKLIST) + 3))
    for item in items:
        assert "甲公司" in item["question"] and "{" not in item["question"]
        assert 1 <= len(item["metrics"]) <= 4
    assert [item["question"] for item in items[-2:]] == [
        "根据甲公司的募集说明书，找出下面的内容，并引用原文："
        "2025 年 6 月末的应收账款；2024 年度的坏账损失",
        "根据甲公司的募集说明书，找出下面的内容，并引用原文：有几家子公司？"]
    # 写初稿的模型也要看到用户的整句话，不能只看到前 30 个字的名字
    said_before = conversation(corpus(7), "写初稿", [DOC], items, SUBJECT)[-1]["content"]
    assert "有几家子公司？" in said_before and "2024 年度的坏账损失" in said_before


@pytest.mark.parametrize(("replies", "expected"), [
    ([("## 盈利能力\n收入为 2", "length"), ("完整的初稿。", "stop")], {"text": "完整的初稿。"}),
    ([("## 盈利能力\n收入为 2", "length"), ("", "length")], {"error": "unfinished_reply"}),
])
def test_half_written_draft_is_never_delivered(replies, expected):
    """长度上限用完时，正文会断在半句话上。真跑时有一份这样的初稿少了五节，照样交付了。"""
    class Model:
        def complete(self, *_args, **_kwargs):
            text, reason = replies.pop(0)
            return LLMResponse(content=text, reasoning=None, tool_calls=[], usage={},
                               finish_reason=reason)

    assert write_draft(Model(), [], [], lambda _: None) == expected
