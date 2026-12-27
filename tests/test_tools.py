"""工具规则测试：每条规则对应一种模型会犯的错误。"""

import json

import pytest

from margin.harness.tools import TOOLS
from margin.harness.tools.base import TOOL_SCHEMAS
from margin.harness.tools.remind import with_reminders


def run(registry, name, **args):
    return registry.execute(name, json.dumps(args, ensure_ascii=False))


def test_schema_and_argument_models_agree():
    """发给模型的 schema 与实际校验参数的 Pydantic 模型必须一致，否则模型照着说明调用也会报错。"""
    assert [s["function"]["name"] for s in TOOL_SCHEMAS] == list(TOOLS)
    for schema in TOOL_SCHEMAS:
        name = schema["function"]["name"]
        params = schema["function"]["parameters"]
        model = TOOLS[name][1]
        assert set(params["properties"]) == set(model.model_fields), name
        required = {f for f, info in model.model_fields.items() if info.is_required()}
        assert set(params.get("required", [])) == required, name


def test_read_requires_search_first(make_registry):
    result = run(make_registry(), "read_section", doc_id="jia_2023", block_id="jia_2023_b0001")
    assert result["error"] == "search_required"


def test_cannot_read_block_never_returned_by_search(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="185001")  # 只会命中乙公司债券
    result = run(registry, "read_section", doc_id="jia_2022", block_id="jia_2022_b0001")
    assert result["error"] == "block_not_located"


def test_bad_arguments_are_reported_not_raised(make_registry):
    result = run(make_registry(), "search_docs", query="甲公司", unknown_field=1)
    assert result["ok"] is False
    assert result["error"] == "bad_args"


def test_read_section_paginates_by_lines(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="甲公司 2023 营业收入")
    first = run(registry, "read_section", doc_id="jia_2023", block_id="jia_2023_b0001",
                max_chars=100)["data"]
    assert first["complete"] is True
    assert first["next_row_offset"] is None
    second = run(registry, "read_section", doc_id="jia_2023", block_id="jia_2023_b0001",
                 row_offset=1)["data"]
    assert second["text"].startswith("归属于母公司")


def test_cite_requires_text_seen_before(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="甲公司 2023 营业收入")
    quote = "实现营业收入120.5亿元"
    before = run(registry, "cite", doc_id="jia_2023", block_id="jia_2023_b0001", quote=quote)
    assert before["error"] == "quote_not_visible"

    run(registry, "read_section", doc_id="jia_2023", block_id="jia_2023_b0001")
    after = run(registry, "cite", doc_id="jia_2023", block_id="jia_2023_b0001", quote=quote)
    assert after["ok"] is True
    assert after["data"]["level"] == "exact"


def test_cite_tolerates_whitespace_but_not_paraphrase(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="甲公司 2023 营业收入")
    run(registry, "read_section", doc_id="jia_2023", block_id="jia_2023_b0001")
    spaced = run(registry, "cite", doc_id="jia_2023", block_id="jia_2023_b0001",
                 quote="实现营业收入 120.5 亿元")
    assert spaced["ok"] is True
    paraphrased = run(registry, "cite", doc_id="jia_2023", block_id="jia_2023_b0001",
                      quote="营业收入达到了120.5亿元")
    assert paraphrased["error"] == "quote_not_found"
    assert paraphrased["detail"]["suggested_quote"]  # 给出可照抄的原文建议


def test_cite_normalized_preserves_decimal_minus_and_percent_semantics():
    """金融引文第 3 级匹配：忽略千分位逗号和普通标点，但绝不能吞掉小数点、负号和百分号。"""
    from margin.harness.citation import match_citation

    rev = "2023年实现营业收入为12.5亿元，毛利率为3.5%，净利润为−1,200.50万元。"
    # 千分位逗号差异与 Unicode 减号 vs ASCII 负号：仍能正常匹配并回指原文切片
    ok = match_citation(rev, [rev], "净利润为 -1200.50 万元")
    assert (ok.accepted, ok.level, ok.matched_text) == (True, "normalized", "净利润为−1,200.50万元")

    # 小数点漏写（12.5 -> 125）、负号丢失（-1200.50 -> 1200.50）、百分号丢失（3.5% -> 3.5）一律拒绝
    assert match_citation(rev, [rev], "营业收入为125亿元").accepted is False
    assert match_citation(rev, [rev], "净利润为1200.50万元").accepted is False
    assert match_citation(rev, [rev], "毛利率为3.5，净利润").accepted is False


def test_cite_cannot_cut_a_number_at_either_end_of_a_quote():
    from margin.harness.citation import match_citation

    text = "净利润为− 120.50万元，毛利率为3.5%，营业收入为120.50亿元"
    for quote in ("120.50万元", "120.50 万元", "毛利率为3.5", "营业收入为120", "20.50亿元"):
        assert not match_citation(text, [text], quote).accepted
    assert match_citation(text, [text], "−120.50万元").accepted
    assert match_citation(text, [text], "毛利率为3.5%").accepted


def test_find_in_block_returns_context_around_keyword(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="甲公司 2023 营业收入")
    data = run(registry, "find_in_block", doc_id="jia_2023", block_id="jia_2023_b0001",
               keywords=["研发投入"], before_chars=0, after_chars=10)["data"]
    assert data["matches_returned"] == 1
    assert data["matches"][0]["text"].startswith("研发投入3.1亿元")


def test_write_note_needs_new_progress_between_updates(make_registry):
    registry = make_registry()
    assert run(registry, "write_note", note="第一版")["error"] == (
        "write_note_requires_new_non_note_result")
    run(registry, "search_docs", query="甲公司")
    assert run(registry, "write_note", note="第一版")["ok"] is True
    assert run(registry, "write_note", note="第二版")["ok"] is False


def test_search_in_document_only_for_searched_docs(make_registry):
    registry = make_registry()
    run(registry, "search_docs", query="185001")  # 只会命中乙公司债券
    assert run(registry, "search_in_document", doc_id="jia_2023", query="营业收入")[
        "error"] == "document_not_searched"
    data = run(registry, "search_in_document", doc_id="yi_bond",
               queries=["票面利率", "债券代码"])["data"]
    assert [r["query"] for r in data["query_results"]] == ["票面利率", "债券代码"]


@pytest.mark.parametrize(
    ("answer_format", "answers", "expected"),
    [("multi", ["C、A"], ["AC"]), ("tf", ["正确"], ["A"]), ("pct", ["12.4％"], ["12.40%"])],
)
def test_finalize_normalizes_answers(make_registry, answer_format, answers, expected):
    registry = make_registry({"question": "q", "answer_format": answer_format})
    run(registry, "search_docs", query="甲公司")
    result = run(registry, "finalize", answers=answers)
    assert result["data"]["submitted"] == expected
    # 结束后不能再调用工具
    assert run(registry, "search_docs", query="甲公司")["error"] == "episode_terminated"


# ---- 产品模式的引用提醒（PLAN §5.8 ②）----

PRODUCT_TASK = {"question": "甲公司2023年营业收入是多少亿元？", "answer_format": "num",
                "require_citation": True}


def test_uncited_answer_is_reminded_once_then_accepted_and_marked(make_registry):
    """没有引用就交：第一次被提醒；模型坚持再交就照收，标 uncited（不能卡死，用户总要看到答案）。"""
    registry = make_registry(PRODUCT_TASK)
    run(registry, "search_docs", query="甲公司 2023 营业收入")

    assert run(registry, "finalize", answers=["120.5"])["error"] == "citation_required"
    result = run(registry, "finalize", answers=["120.5"])
    assert result["data"] == {"submitted": ["120.50"], "raw": ["120.5"], "uncited": True}


def test_answer_cited_after_reminder_is_not_marked(make_registry):
    """被提醒后补了引用再交：正常收下，不标 uncited。"""
    registry = make_registry(PRODUCT_TASK)
    quote = {"doc_id": "jia_2023", "block_id": "jia_2023_b0001"}
    run(registry, "search_docs", query="甲公司 2023 营业收入")
    assert run(registry, "finalize", answers=["120.5"])["error"] == "citation_required"
    run(registry, "read_section", **quote)
    assert run(registry, "cite", quote="实现营业收入120.5亿元", **quote)["ok"] is True

    assert "uncited" not in run(registry, "finalize", answers=["120.5"])["data"]


def test_evaluation_replay_is_never_reminded(make_registry):
    """评测回放关闭提醒：没有引用也一次收下，结果和加提醒之前完全一样。"""
    registry = make_registry({**PRODUCT_TASK, "require_citation": False})
    run(registry, "search_docs", query="甲公司 2023 营业收入")

    assert run(registry, "finalize", answers=["120.5"])["data"] == {
        "submitted": ["120.50"], "raw": ["120.5"]}


def answer_once_reminded(make_registry, question: str, doc_id: str, quote: str, answer: str):
    """查这份文档、引一句、交答案，返回交卷前提醒的结果。"""
    registry = make_registry({"question": question, "answer_format": None})
    registry.tools = {**TOOLS, "finalize": (with_reminders(TOOLS["finalize"][0]),
                                            TOOLS["finalize"][1])}
    block = {"doc_id": doc_id, "block_id": f"{doc_id}_b0001"}
    run(registry, "search_docs", query=f"{question} {quote}")
    run(registry, "read_section", **block)
    assert run(registry, "cite", quote=quote, **block)["ok"]
    result = run(registry, "finalize", answers=[answer])
    # 不管第一次有没有退回，再交一次一定收下：提醒错了也不能卡住它
    assert result["ok"] or run(registry, "finalize", answers=[answer])["ok"]
    return result.get("error"), result.get("detail")


def test_answer_citing_another_company_is_sent_back_once(make_registry):
    """问的是 22乙债01，引用的是甲公司的年报：原文确实存在，cite 查不出来。"""
    error, detail = answer_once_reminded(
        make_registry, "22乙债01 的营业收入", "jia_2023", "营业收入120.5亿元", "120.5")
    assert error == "citation_other_document"
    assert [d["doc_id"] for d in detail["documents_matching_question"]] == ["yi_bond"]


@pytest.mark.parametrize(("answer", "missing"), [
    ("营业收入120.5亿元，净利润8.2亿元", ["8.2"]),
    ("1205000万元", None),  # 换算过单位的不算漏引，否则它会白跑很多轮
    ("0.01万亿元", None),
    ("2023年为120.5亿元", None),  # 年份不用引
])
def test_numbers_missing_from_the_quotes_are_sent_back_once(make_registry, answer, missing):
    error, detail = answer_once_reminded(
        make_registry, "甲公司营业收入", "jia_2023", "营业收入120.5亿元", answer)
    assert error == ("citation_incomplete" if missing else None)
    assert missing is None or detail["numbers_without_citation"] == missing
