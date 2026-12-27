"""撰写回答的代码校验：模型写的回答进库之前要过这一关。"""

from margin.compose import check, citations_of
from margin.harness import Step

CITATIONS = [{"no": 1, "doc_id": "gs_2022", "block_id": "gs_2022_b0042",
              "match": "营业收入 | 12,046,275.40", "before": "合并利润表 ", "after": "万元 |"}]
FINAL = {"name": "finalize", "submitted": ["1204.63"], "raw": ["1204.63"]}


def test_unknown_refs_are_removed_and_unsourced_numbers_flagged():
    """[3] 没有对应的来源卡片：删掉，否则页面上点了没反应；9.9% 在材料里找不到：记为未核实。
    带千分位的 12,046,275.40 和原文写法一致，算有出处。"""
    text = ("广晟控股2022年营业收入为1204.63亿元。\n\n"
            "合并利润表“营业收入”为12,046,275.40万元[1][3]，同比增长9.9%。")

    written = check(text, "广晟控股2022年营业收入是多少亿元？", FINAL, CITATIONS, [])

    assert "[3]" not in written["text"] and "[1]" in written["text"]
    assert (written["citations"], written["unverified"]) == ([1], ["9.9"])


def test_cited_table_row_comes_with_its_header():
    """引的是表格里的一行：给撰写模型的前文是表头 + 分隔行，而不是前 60 个字。
    按字数截会截掉“2025年12月31日 | 2024年12月31日”，模型分不清列，在思考里反复推列的顺序，
    token 用完也没写出正文（run 94）。"""
    header = ("| 资产质量指标(%) | 2025年12月31日 | 2024年12月31日 | 本年末比上年末增减 "
              "| 2023年12月31日 |\n| --- | --- | --- | --- | --- |\n")
    table = ("资产质量\n" + header
             + "| 正常贷款率 | 98.87 | 98.88 | 下降0.01个百分点 | 98.90 |\n"
             "| 不良贷款率 | 0.94 | 0.95 | 下降0.01个百分点 | 0.95 |")
    block = {"doc_id": "cmb_2025", "block_id": "cmb_2025_b0018"}
    steps = [
        Step(step_no=0, turn=0, reasoning=None, tool_name="read_section", arguments="{}",
             result={"ok": True, "data": {**block, "text": table}}),
        Step(step_no=1, turn=1, reasoning=None, tool_name="cite", arguments="{}",
             result={"ok": True, "data": {**block, "grounded": True,
                                           "matched_text": "| 不良贷款率 | 0.94 | 0.95 |"}}),
    ]

    [citation] = citations_of(steps)

    assert citation["before"] == header + "…\n"  # 中间隔着的“正常贷款率”一行写成 …


def test_number_check_rejects_substrings_sign_flips_and_self_certified_answers():
    """数字核验按完整带符号数值对比客观证据：不能用 120.50 子串放行 20.50、不能把 -120 放行成 120，
    也不能让模型用自己在 finalize 里错交的 125.00 给正文里的 125 自证清白。"""
    cites = [
        {
            "no": 1,
            "doc_id": "d1",
            "block_id": "b1",
            "match": "营业收入120.50亿元，子公司营业收入12.5亿元，净利润-120万元",
            "before": "",
            "after": "",
        }
    ]
    wrong_final = {"name": "finalize", "submitted": ["125.00"], "raw": ["125"]}
    text = "营业收入20.50亿元[1]，子公司营业收入125亿元[1]，净利润120万元[1]。"

    written = check(text, "业绩情况如何？", wrong_final, cites, [])

    assert written["unverified"] == ["120", "125", "20.50"]


def test_number_check_only_converts_between_compatible_units():
    """只按原文里的金额单位换算，不能把同单位放大、比率当金额或给无单位数字猜倍率。"""
    source = "营收12.5亿元，利润12万元，毛利率3.5%，表内金额 | 87654 |"
    text = "营收12500亿元，利润12亿元，毛利率3.5亿元，表内金额8.77亿元。"
    assert check(text, source, FINAL, [], [])["unverified"] == ["12", "12500", "3.5", "8.77"]
    correct = "营收125000万元，利润120000元，毛利率3.50％。"
    assert check(correct, source, FINAL, [], [])["unverified"] == []


def test_long_identifiers_do_not_break_rounding_or_hide_other_numbers():
    source = "流水号1234567890123456789，编号123456789012345678901234567890，营收12.55万元"
    assert check("营收12.6万元，利润88万元", source, FINAL, [], [])["unverified"] == ["88"]
