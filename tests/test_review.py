"""审核初稿的测试：程序放过了错的数，用户会照着用；把对的数当成错的，好句子会被改掉。"""

import pytest

from margin.llm import LLMResponse
from margin.research.review import (
    check_numbers,
    current_sentences,
    current_text,
    news_of,
    replace_sentences,
    review,
    split_sentences,
    to_confirm,
)


def entry(no, metric, value, unit, period="2024 年末", **extra):
    return {"no": no, "subject": "甲公司", "metric": metric, "value": value, "unit": unit,
            "period": period, "basis": "合并", "match": f"| {metric} | {value} | 99 |",
            "report_line": True, "from_scan": False, "opposite": None, **extra}


ITEMS = [{
    "evidence": [
        entry(1, "营业收入", "803,500.20", "万元", "2024 年度"),
        entry(2, "净利润", "-1,234,567.89", "元", "2024 年度"),
        entry(3, "资产负债率", "32.72%", None, "2025-06-30"),
        entry(4, "资产负债率", "31.34%", None, "2024-12-31"),
        entry(6, "净汇兑亏损", "-5,347.73", "万元", "2024 年度", opposite="收益"),
        entry(5, "行政处罚", "报告期内有 10 项行政处罚，罚款合计 3.5 万元。", None, "报告期内",
              match="报告期内有 10 项行政处罚，罚款合计 3.5 万元。"),
        entry(7, "净汇兑亏损", "-100", "万元", "2024 年度", opposite="收益",
              match="净汇兑亏损为-100万元，净利润为-20万元"),
    ],
    "derived": [{"result": "2.57", "unit": "倍", "uses": [1, 2]}],
    "missing": ["2021 年度的营业收入"],
}]


def problems(text):
    return [issue["problem"] for issue in check_numbers(split_sentences(text), ITEMS)]


@pytest.mark.parametrize("sentence", [
    "2024 年度营业收入为 80.35 亿元[1]。",  # 换算单位，按写出来的位数四舍五入
    "2024 年度净亏损 123.46 万元[2]。",  # 负数换成“亏损”，不写负号
    "2025 年 6 月 30 日资产负债率为 32.72%[3]，比 2024 年末的 31.34%[4]上升 1.38 个百分点。",
    "报告期内有 10 项行政处罚，罚款合计 3.5 万元[5]。",
    "两者相差 2.57 倍[1][2]。",  # 算式的结果
    "资产负债率相对增长 4.40%[3][4]。",  # 增长率，和上升几个百分点是两回事
    "两项合计 803,376.74 万元[1][2]，净亏损分别为 123.46 万元、123.46 万元[2]。",
    "2021—2024 年资产负债率稳中有降，报告期为 5 个月[3]。",  # 说时间长短的，不是要核对的数
    "所选文件中未找到 2021 年度的营业收入。",
    "2024 年度净汇兑收益 5,347.73 万元[6]。",
    "2024 年度净汇兑收益 100 万元，净亏损 20 万元[7]。",  # 同一句里两个负数，意思不一样
    "2024 年度净汇兑亏损为 -5,347.73 万元[6]，由亏损转为收益 0.53 亿元[6]。",
])
def test_numbers_stated_or_computed_from_the_cited_evidence_pass(sentence):
    assert problems(sentence) == []


@pytest.mark.parametrize(("sentence", "wrong"), [
    ("2024 年度营业收入为 80.35 亿元[2]。", "80.35亿元"),  # 数对，引用错：点 [2] 看不到这个数
    # 两个数写反了
    ("营业收入 -123.46 万元[1]，净利润 80.35 亿元[2]。", "-123.46万元、80.35亿元"),
    ("2024 年度营业收入为 80.35 万元[1]。", "80.35万元"),  # 单位错
    ("2024 年度净利润为 123.46 万元[2]。", "123.46万元"),  # 丢了负号，也没说是亏损
    ("资产负债率上升 1.83 个百分点[3][4]。", "1.83个百分点"),  # 算错
    ("2024 年度营业收入为 99 万元[1]。", "99万元"),  # 同一行里别的列
    ("资产负债率为 -32.72%[3]。", "-32.72%"),  # “负债”里有个“负”字，不能当成说了亏损
    ("资产负债率为 32.72[3]。", "32.72"),  # 漏了百分号
    ("资产负债率相对增长 1.38%[3][4]。", "1.38%"),  # 差的是百分点，不是增长 1.38%
    ("处罚金额为 10 亿元[5]。", "10亿元"),  # 原文的 10 是“10 项”
    ("罚款合计 7 万元[5]。", "7万元"),  # 原句和挑出来的数是同一个，不能加成两倍
    ("营业收入为 80.35 亿元。", "80.35亿元 没有写引用"),
    # 真跑过两次：原文是负的亏损，写成了亏损
    ("2024 年度净汇兑亏损 5,347.73 万元[6]。",
     "5,347.73万元 在原文里是负数，实际是收益，方向写反了"),
    ("2023 年末资产负债率为 31.34%[4]。", "证据里没有 2023 年"),
])
def test_numbers_that_do_not_match_their_own_citation_are_reported(sentence, wrong):
    [problem] = problems(sentence)
    assert wrong in problem


def test_replacing_a_sentence_leaves_everything_else_untouched():
    text = "开头一句[1]。第二句！\n\n## 盈利能力\n\n营收 80 亿元[1]；利润为负[2]。\n\n最后没有句号"
    assert [(s["no"], s["section"]) for s in split_sentences(text)] == [
        (1, ""), (2, ""), (3, "盈利能力"), (4, "盈利能力")]
    assert replace_sentences(text, {2: "", 3: "改好了[2]。"}) == (
        "开头一句[1]。\n\n## 盈利能力\n\n改好了[2]。\n\n最后没有句号")


def handled(sentence, action, new_text=None, **extra):
    return {"by": "model", "sentence": sentence, "action": action, "new_text": new_text,
            "problem": "？", "basis": [], "reason": "有依据", **extra}


def test_comments_stay_on_their_sentence_after_others_are_split_or_deleted():
    """前面的句子改成两句、删掉以后，意见说的还是原来那一句；一模一样的两句也不能弄混。"""
    draft = "负债率 32.72%[3]。要删的。\n\n## 偿债能力\n\n负债率 32.72%[3]。最后一句。"
    done = [handled(1, "rewrite", "一句。两句。"), handled(2, "delete", "模型多写的"),
            handled(4, "rewrite", "改了一次。"), handled(4, "rewrite", "又改了一次。")]
    assert current_text(draft, done) == (
        "一句。两句。\n\n## 偿债能力\n\n负债率 32.72%[3]。又改了一次。")
    sentences = current_sentences(draft, done)
    assert [s["no"] for s in sentences] == [1, 3, 4]

    class Reviewer:
        def complete(self, *_args, **_kwargs):
            return LLMResponse(content='{"issues": [{"sentence": 4, "problem": "错"},'
                               ' {"sentence": 2, "problem": "已经删了"}]}',
                               reasoning=None, tool_calls=[], usage={})

    unhandled = [handled(1, "none"), handled(3, "none")]
    issues = review(Reviewer(), [], sentences, ITEMS, [handled(3, "rebut")], unhandled)["issues"]
    assert [(i["sentence"], i["section"], i["text"], i.get("answer")) for i in issues] == [
        (1, "", "一句。两句。", None), (3, "偿债能力", "负债率 32.72%[3]。", "有依据"),
        (4, "偿债能力", "又改了一次。", None)]


def test_reviewer_is_told_everything_it_missed_while_it_was_down():
    """中间有一轮没审成。改写过的要说，不然它以为这句没动过；没人判断过的反驳一条都不能少。"""
    done = [handled(1, "rebut"), handled(1, "rewrite", "新写法。"),
            handled(1, "rebut", problem="甲"), handled(1, "rebut", problem="乙"),
            handled(2, "rebut"), handled(2, "delete")]
    assert news_of(done) == [done[1], done[5], done[2], done[3]]


def test_two_wrong_numbers_in_one_split_sentence_are_both_reported():
    """两句都错，后一条的说明正好是前一条的一部分：不能当成同一个问题去掉。"""
    class Silent:
        def complete(self, *_args, **_kwargs):
            return LLMResponse(content='{"issues": []}', reasoning=None, tool_calls=[], usage={})

    text = "2024 年度营业收入为 110 万元[1]。2024 年度净亏损 10 万元[2]。"
    sentences = [{"no": 1, "section": "", "text": text}]
    [issue] = review(Silent(), [], sentences, ITEMS, [handled(1, "rebut", problem="期间")],
                     [])["issues"]
    assert issue["problem"].startswith("110万元") and "；10万元" in issue["problem"]
    assert (issue["basis"], issue["answer"]) == ([1, 2], "有依据（回应的是“期间”）")


def test_each_half_of_a_split_sentence_needs_its_own_citation():
    """一句改成两句：前一句的数没写引用，不能因为后一句引用了同一个数就放过。"""
    text = "营业收入为 80.35 亿元。2024 年度营业收入为 80.35 亿元[1]。"
    [issue] = check_numbers([{"no": 7, "section": "", "text": text}], ITEMS)
    assert (issue["sentence"], issue["problem"]) == (7, "80.35亿元 没有写引用")


def test_only_real_conflicts_in_the_source_are_left_to_the_user():
    """同一个指标原文有两个数、数字来自没认准的扫描页，要用户自己核对；
    口径不同、期间不同、只是一处写得粗一处写得细的，都不算冲突。"""
    evidence = [
        entry(1, "营业收入", "803,500.20", "万元", "2024 年度"),
        entry(2, "营业收入", "80.35", "亿元", "2024年度"),
        entry(3, "营业收入", "500.00", "万元", "2024 年度", basis="母公司"),
        entry(4, "短期借款", "100.00", "万元", "2024 年末"),
        entry(5, "短期借款", "120.00", "万元", "2024-12-31"),
        entry(6, "长期借款", "70.00", "万元", from_scan=True),
        entry(7, "应付债券", "70.00", "万元", from_scan=True),  # 初稿没有用到
        entry(8, "净利润", "10.00", "万元", "2024 年度"),
        entry(9, "净利润", "4.00", "万元", "2024年上半年"),
        entry(10, "资产负债率", "60.00", "%"),
        entry(11, "资产负债率（扣除代理款）", "50.00", "%"),
    ]
    found = to_confirm("短期借款 100.00 万元[4]，长期借款 70.00 万元[6]。",
                       [{"evidence": evidence}], [])
    assert [(f["kind"], f["basis"]) for f in found] == [("conflict", [4, 5]), ("scan", [6])]
