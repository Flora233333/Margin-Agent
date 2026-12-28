"""深度调研里由程序把关的部分：证据和原文逐条核对、算式、引用编号、清单模板。不联网、不用数据库。"""

import json

import pytest
from fakes import call
from research_script import CASH, DOC, PLAN, RATIOS, corpus, fact

from margin.graph.build import build_item_graph
from margin.graph.nodes import EpisodeNodes
from margin.llm import LLMResponse
from margin.research.nodes import ResearchNodes
from margin.research.plan import confirmed_items, conversation, make_plan
from margin.research.skill import CHECKLIST, Subject
from margin.research.tools import build_item_registry
from margin.research.write import (
    evidence_text,
    new_evidence_text,
    number_citations,
    summarize,
    write_draft,
)
from margin.retrieval import HybridRetriever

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


def tools(*blocks: dict, item: dict = ITEM):
    """子 Agent 的工具，这几段都已经读过。"""
    documents = corpus(7)
    documents.by_id |= {block["block_id"]: block for block in (TEXT, DEBT, *blocks)}
    registry = build_item_registry(item, documents, HybridRetriever.create(documents))
    registry.state.visible_texts = {(DOC, block_id): [] for block_id in documents.by_id}
    return registry


def use(registry, name: str, **arguments) -> dict:
    return registry.execute(name, json.dumps(arguments))


def save(registry, *evidence: dict) -> dict:
    return use(registry, "save_evidence", evidence=list(evidence))["data"]


def said(metric: str, value: str | None, quote: str, unit: str | None = None) -> dict:
    return {**fact("t1", 1, metric, value, unit, "", ""), "row_label": None,
            "column_label": None, "quote": quote}


@pytest.mark.parametrize("wrong", [
    fact(RATIOS, 2, "流动比率", "1.70", "倍", "应收账款周转率(次)", "2025.6.30"),  # 数字凑巧一样
    fact(RATIOS, 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2024.12.31"),  # 上年末那一列
    # 单位是模型自己补进列名的
    fact("d1", 2, "流动比率", "200.00", "万元", "一年内到期的长期借款", "期末余额(万元)"),
    fact(RATIOS, 2, "流动比率", "1.7", "倍", "流动比率(倍)", "2025.6.30"),  # 改写了数字
    fact("d1", 1, "应付债券", "24,740,700.00", "元", "合计", "期末余额"),  # 别的表的合计
    said("对外担保", "533.16", "公司对外担保余额为4,533.16万元"),  # 只截了数字的一段
    said("净利润", "120.5", "母公司净利润为-120.5万元"),  # 丢了负号
    said("对外担保", "余额 9,999 万元", "公司对外担保余额为4,533.16万元"),  # 概括里的数字引文里没有
    said("对外担保", "没有", "公司不存在任何对外担保"),  # 编的原文
    said("亏损", "120.5", "120.5万元"),  # 原文里出现两次，都带负号
    {"block_id": RATIOS, "metric": "缺字段"},
    fact("没有这一段", 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2025.6.30"),
])
def test_evidence_that_does_not_match_the_source_is_sent_back(wrong):
    """错的退回去、说明原因，同一批里对的照样存下。"""
    right = fact(RATIOS, None, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30")
    registry = tools()
    result = save(registry, wrong, right)
    assert [r["index"] for r in result["rejected"]] == [1] and result["rejected"][0]["reason"]
    assert [e["value"] for e in registry.state.evidence] == ["32.72%"]
    assert len(result["still_needed"]) == 2


def test_kept_evidence_carries_its_source_line_and_only_a_stated_unit():
    registry = tools(item=OTHER_ITEM)
    result = save(
        registry,
        fact(CASH, 1, "经营现金流净额", "-4,552.41", "万元", "经营活动产生的现金流量净额",
             "2025年1-6月"),
        fact("d1", 2, "一年内到期的非流动负债", "24,740,700.00", "万元", "合计", "期末余额"),
        said("对外担保", "4,533.16", "公司对外担保余额为4,533.16万元", "万元"),
        said("诉讼", None, "不存在重大未决诉讼"),
    )
    evidence = registry.state.evidence
    assert [e["match"] for e in evidence] == [
        "| 经营活动产生的现金流量净额 | -4,552.41 | 4,992.60 |", "| 合计 | 24,740,700.00 |",
        "公司对外担保余额为4,533.16万元", "不存在重大未决诉讼"]
    assert evidence[3]["value"] == "不存在重大未决诉讼"  # 文字结论用原句，不用模型的概括
    # 第 2 条的表写的是“单位：元”，模型写成万元差了一万倍：去掉单位，并且告诉它
    assert [e["unit"] for e in evidence] == ["万元", None, "万元", None]
    assert ["notice" in e for e in result["saved"]] == [False, True, False, False]
    assert evidence[0]["source"] == {"document_id": 7, "name": "甲公司募集说明书", "regions": None}
    assert result["still_needed"] == []


def test_saving_the_same_evidence_again_only_fills_in_which_metric_it_answers():
    """真跑过：第一次没写对应第几个，又存一遍来补。不能变成两条，也不能一直说还缺。"""
    registry = tools()
    one = fact(RATIOS, None, "流动比率", "1.70", "倍", "流动比率(倍)", "2025.6.30")
    assert len(save(registry, one)["still_needed"]) == 2
    again = save(registry, one | {"metric_no": 2})
    assert ([e["id"] for e in again["saved"]], len(again["still_needed"])) == (["E1"], 1)
    assert [e["metric_no"] for e in registry.state.evidence] == [2]


def test_correcting_the_unit_of_saved_evidence():
    """第一次单位写错被去掉了，改对了再存一次：要补上，不然初稿会写成“原文没有写单位”。"""
    registry = tools(item=OTHER_ITEM)
    one = fact("d1", 1, "长期借款", "200.00", "万元", "一年内到期的长期借款", "期末余额")
    assert "notice" in save(registry, one)["saved"][0]
    assert "notice" not in save(registry, one | {"unit": "元"})["saved"][0]
    assert [e["unit"] for e in registry.state.evidence] == ["元"]


def test_calculation_written_with_guessed_ids_never_uses_another_number():
    """三条一起存、中间一条被退回，同一轮里算 E1 - E2：不能拿第三条顶替第二条。"""
    registry = tools()
    this_year, last_year = (
        fact(RATIOS, 1, "资产负债率", value, None, "资产负债率(合并)", column)
        for value, column in (("32.72%", "2025.6.30"), ("31.34%", "2024.12.31")))
    save(registry, this_year, last_year | {"value": "31.43%"},
         fact(RATIOS, None, "速动比率", "1.60", "倍", "速动比率(倍)", "2025.6.30"))
    change = {"metric": "变化", "metric_no": None, "unit": "个百分点"}
    assert not use(registry, "save_calculation", expression="E1 - E2", **change)["ok"]
    assert [e["id"] for e in save(registry, last_year)["saved"]] == ["E4"]
    assert use(registry, "save_calculation", expression="E1 - E4", **change)["ok"]


def test_metric_that_has_to_be_calculated_counts_as_found():
    """清单只要比例，原文只有分子和分母：算出来就是有着落了，不能逼它说文件里没有。"""
    block = {**TEXT, "block_id": "x", "text": "研发费用为50万元，营业收入为1000万元。"}
    registry = tools(block, item={**OTHER_ITEM, "metrics": ["研发费用占营业收入的比例"]})
    save(registry, *({**said(name, value, f"{name}为{value}万元", "万元"), "block_id": "x",
                      "metric_no": None} for name, value in (("研发费用", "50"),
                                                             ("营业收入", "1000"))))
    assert use(registry, "finish", not_found=[])["error"] == "undecided"
    use(registry, "save_calculation", metric="研发费用占营业收入的比例", metric_no=1,
        expression="E1 / E2 * 100", unit="%")
    assert use(registry, "finish", not_found=[])["ok"]


def test_calculations_only_use_saved_evidence_of_the_same_unit():
    registry = tools()
    save(registry,
         fact(RATIOS, 1, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30"),
         fact(RATIOS, 1, "资产负债率", "31.34%", None, "资产负债率(合并)", "2024.12.31"),
         fact(RATIOS, 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2025.6.30"))
    for expression in ("E1 - E2", "E1 - E3", "E1 - E9", "E1 -", "32.72 - 31.34"):
        done = use(registry, "save_calculation", metric="变化", metric_no=None,
                   expression=expression, unit="个百分点")
        assert done["ok"] is (expression == "E1 - E2")
    assert [(d["result"], d["formula"], d["inputs"]) for d in registry.state.derived] == [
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
    registry = tools({**TEXT, "text": "担保余额100万元，质押余额50万元。"}, item=OTHER_ITEM)
    save(registry, said("担保", "100", "担保余额100万元", "万元"),
         said("质押", "50", "质押余额50万元", "万元"))
    use(registry, "save_calculation", metric="合计", metric_no=None, expression=expression,
        unit=stated)
    assert [d["unit"] for d in registry.state.derived] == ([unit] if unit else [])


@pytest.mark.parametrize("no", [4, -1])
def test_wrong_metric_number_does_not_count_as_found(no):
    """补查时只剩一两个指标，模型还写着原来的第 4 个：这一条照样存，但不能当成找到了哪一个。"""
    registry = tools()
    save(registry, fact(RATIOS, no, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30"))
    assert [e["metric_no"] for e in registry.state.evidence] == [None]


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
    result = save(tools(block, item={**ITEM, "metrics": [wanted]}),
                  fact("x", 1, "指标", "5.00", None, row, "2024年"))
    assert (result["still_needed"] == []) is same


@pytest.mark.parametrize("label, value, found", [
    ("合并", "11.64", True), ("资产负债率(%)", "11.64", True),
    ("母公司", "14.04", False), ("资产负债率(%)", "14.04", False)])
def test_row_label_in_two_columns_is_read_as_a_whole(label, value, found):
    """真跑过：模型只写了后一列“合并”，查对的资产负债率被丢掉，初稿写成“未找到”。
    把母公司那一行说成合并口径的，写哪一列都不收。"""
    block = {"doc_id": DOC, "block_id": "x", "section_path": [], "from_scan": False,
             "text": "| 主要财务指标 | 主要财务指标 | 2025年6月30日 |\n| --- | --- | --- |\n"
                     "| 资产负债率(%) | 母公司 | 14.04 |\n| 资产负债率(%) | 合并 | 11.64 |"}
    wanted = "2025 年 6 月末的资产负债率（合并口径）"
    result = save(tools(block, item={**ITEM, "metrics": [wanted]}),
                  fact("x", 1, "资产负债率", value, "%", label, "2025年6月30日"))
    assert (result["still_needed"] == []) is found


@pytest.mark.parametrize(("source", "opposite"), [
    ("| 净汇兑亏损 | -5,347.73 |", "收益"),
    ("| 经营活动现金净流出 | -5,347.73 |", "净流入"),
    ("| 净汇兑亏损 | 5,347.73 |", None),
    ('| 五、净利润(净亏损以"-"号填列) | -5,347.73 |', None),
    ('| 净汇兑亏损(收益以"-"号填列) | -5,347.73 |', "收益"),  # 写明了负数是收益
    ("| 净利润 | -5,347.73 |", None),
    ("| 资产减值损失 | -5,347.73 |", None),  # 有的公司负数是亏，有的是赚，不替它下结论
    ("净汇兑亏损分别为 4,603.50 万元、3,262.56 万元和-5,347.73 万元", "收益"),
    ("上年亏损 100 万元，本年净利润为 -5,347.73 万元", None),
])
def test_negative_loss_is_marked_as_a_gain(source, opposite):
    """真跑过：“净汇兑亏损 -5,347.73”是赚了，初稿写成了亏损。"""
    table = source.startswith("|")
    block = {"doc_id": DOC, "block_id": "x", "section_path": [], "from_scan": False,
             "text": f"| 项目 | 2024年度 |\n| --- | --- |\n{source}" if table else source}
    registry = tools(block, item=OTHER_ITEM)
    value = "5,347.73" if "-5" not in source else "-5,347.73"
    place = {"row_label": source.split(" | ")[0].strip("| "), "column_label": "2024年度"} \
        if table else {"row_label": None, "column_label": None, "quote": source}
    save(registry, {**fact("x", 1, "汇兑", value, None, "", ""), **place})
    assert [e["opposite"] for e in registry.state.evidence] == [opposite]


def test_item_cannot_finish_with_a_metric_unaccounted_for():
    """被退回的那一条没有改好就想结束：不能让它悄悄变成“文件里没有”。"""
    registry = tools()
    save(registry, fact(RATIOS, 1, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30"))
    refused = use(registry, "finish", not_found=[])
    assert (refused["error"], refused["detail"]) == (
        "undecided", ["2. 2025 年 6 月末的流动比率"])
    assert use(registry, "finish", not_found=[{"metric_no": 2, "reason": "指标表里没有"}])["ok"]
    assert registry.state.not_found == [
        {"metric": "2025 年 6 月末的流动比率", "reason": "指标表里没有"}]


def test_evidence_survives_running_out_of_turns():
    """轮数用完：已经存下的照样交，缺的不能说成没找到；快用完时要提醒，写完笔记也看得到存过什么。"""
    one = fact(RATIOS, 1, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30")

    class Model:
        def __init__(self):
            self.seen = []

        def chat(self, messages, *_args, **_kwargs):
            self.seen.append(messages)
            turn = len(self.seen) - 1
            script = {0: call("read_section", doc_id=DOC, block_id=RATIOS),
                      1: call("save_evidence", evidence=[one]),
                      2: call("write_note", note="还差流动比率")}
            return script.get(turn) or call("search_in_document", doc_id=DOC, query=f"流动 {turn}")

    documents = corpus(7)
    registry = build_item_registry(ITEM, documents, HybridRetriever.create(documents))
    model = Model()
    nodes = EpisodeNodes(ITEM, model, registry, "research", max_turns=8)
    collect = ResearchNodes._collect  # 只用到参数，不用建整个主流程
    state = build_item_graph(
        nodes, lambda state: collect(None, {"item": ITEM, "round": 0}, state)
    ).invoke({**nodes.first_state(), "step_no": 0})
    results = [state["result"]]
    number_citations(results)
    told = evidence_text(summarize([ITEM], results))
    assert "[1] 甲公司｜资产负债率｜2025.6.30｜合并口径｜32.72%" in told
    assert "还不知道有没有：2025 年 6 月末的流动比率" in told
    assert "E1 资产负债率｜2025.6.30｜32.72%" in model.seen[3][-1]["content"]
    warned = [m["content"] for m in model.seen[-1] if "还能再调用" in (m["content"] or "")]
    assert ["5 轮" in warned[0], "1 轮" in warned[1]] == [True, True]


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
    result = {"item_no": 1, "evidence": [], "derived": [], "missing": ["甲", "乙"],
              "not_found": []}
    for violation, said_ in ((None, "没有找到：甲；乙"), ("max_turns", "还不知道有没有：甲；乙")):
        assert said_ in new_evidence_text([ITEM], [{**result, "violation": violation}])


def test_every_checklist_item_becomes_a_complete_question():
    """模板写错花括号、漏了公司名，子 Agent 会查错。"""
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
        "公司：甲公司\n这一项：应收账款\n要找的内容：\n"
        "1. 2025 年 6 月末的应收账款\n2. 2024 年度的坏账损失",
        "公司：甲公司\n这一项：有几家\n要找的内容：\n1. 有几家子公司？"]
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
