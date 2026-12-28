"""撰写回答的代码校验：模型写的回答进库之前要过这一关。"""

from fakes import FakeLLM, call, say

from margin.compose import check, citations_of, compose
from margin.harness import Step
from margin.retrieval import Corpus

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


def test_numbers_from_the_previous_round_are_not_evidence():
    """上一轮答了合并收入 80 亿元，追问母公司的，模型又写 80 亿元、没有引用：要标成没核实。"""
    llm = FakeLLM([], compose="母公司营业收入为 80 亿元。")
    before = [{"role": "user", "content": "合并营业收入？"},
              {"role": "assistant", "content": "80 亿元。"}]
    written = compose(llm, "那母公司呢？", FINAL, [], Corpus([]), dialogue=(before, []))
    assert llm.last_messages[:2] == before
    assert written["unverified"] == ["80"]


def test_model_that_still_wants_to_search_is_asked_once_more():
    """该写回答了它又调用工具：正文是空的，不能就这样退回短答案。"""
    replies = [call("search_docs", query="再查查"), say("营业收入为 80 亿元。")]
    asked = []

    class Model:
        def chat(self, _messages, _tools, _max_tokens, tool_choice, on_delta):
            asked.append(tool_choice)
            return replies.pop(0)

    written = compose(Model(), "营业收入？", FINAL, [], Corpus([]), dialogue=([], []))
    assert (written["text"], asked) == ("营业收入为 80 亿元。", ["auto", "none"])


def test_cited_table_row_comes_with_its_header_and_section():
    """引的是表格里的一行：给撰写模型的前文是表头 + 分隔行，而不是前 60 个字。

    按字数截会截掉“2025年度 | 2024年度”，模型分不清列，在思考里反复推，
    token 用完也没写出正文（run 94）。
    合并和母公司的利润表行名、列名一样，还要带上章节，否则会把母公司的数说成合并的。"""
    header = "| 项目 | 2025年度 | 2024年度 |\n| --- | --- | --- |\n"
    text = f"单位：元\n{header}| 营业成本 | 21 | 20 |\n| 营业收入 | 34 | 32 |"
    corpus = Corpus([{"doc_id": "text05", "block_id": "text05_b0223", "text": text,
                      "section_path": ["财务会计信息", "财务报表", "4、母公司利润表"]}], {})
    step = Step(step_no=0, turn=0, reasoning=None, tool_name="cite", arguments="{}",
                result={"ok": True, "data": {
                    "doc_id": "text05", "block_id": "text05_b0223", "grounded": True,
                    "matched_text": "| 营业收入 | 34 | 32 |"}})

    [citation] = citations_of([step], corpus)

    assert citation["before"] == header + "…\n"  # 中间隔着的“营业成本”一行写成 …
    assert citation["section"] == "财务报表 › 4、母公司利润表"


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


def test_dates_written_another_way_are_not_flagged_but_give_no_cover_to_amounts():
    """表头是 2024.12.31，回答写“2024 年 12 月 31 日”，不该提示未核实；编出来的“31 亿元”要提示。"""
    head = [{**CITATIONS[0], "before": "| 项目 | 2024.12.31 |"}]
    text = "截至 2024 年 12 月 31 日（即 2024-12-31），营业收入为 31 亿元[1]。"
    assert check(text, "", FINAL, head, [])["unverified"] == ["31"]


def test_number_check_only_converts_between_compatible_units():
    """只按原文里的金额单位换算，不能把同单位放大、比率当金额或给无单位数字猜倍率。"""
    source = "营收12.5亿元，利润12万元，毛利率3.5%，表内金额 | 87654 |"
    text = "营收12500亿元，利润12亿元，毛利率3.5亿元，表内金额8.77亿元。"
    assert check(text, source, FINAL, [], [])["unverified"] == ["12", "12500", "3.5", "8.77"]
    correct = "营收125000万元，利润120000元，毛利率3.50％，提高3.5个百分点。"
    assert check(correct, source, FINAL, [], [])["unverified"] == []


def test_long_identifiers_do_not_break_rounding_or_hide_other_numbers():
    source = "流水号1234567890123456789，编号123456789012345678901234567890，营收12.55万元"
    assert check("营收12.6万元，利润88万元", source, FINAL, [], [])["unverified"] == ["88"]
