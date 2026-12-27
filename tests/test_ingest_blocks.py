"""切段规则的测试：切错了，搜索会漏、引用会指到错的地方，而且要很久以后才发现。"""

import pytest

from margin.ingest.blocks import MAX_TEXT_CHARS, build_blocks


def element(kind, text, y=0.1, **extra):
    return {"type": kind, "bbox": [0.1, y, 0.9, y + 0.05],
            "content": [{"type": "text", "content": text}], **extra}


def table(html, y=0.5, caption=None, **extra):
    content = [{"type": "table_body", "content": html}]
    if caption:
        content.insert(0, {"type": "table_caption", "content": caption})
    return {"type": "table", "bbox": [0.1, y, 0.9, y + 0.2], "content": content, **extra}


def pages(*pages_blocks):
    return [{"page_idx": i, "blocks": blocks} for i, blocks in enumerate(pages_blocks)]


def test_table_continued_on_next_page_becomes_one_block_with_both_pages():
    """资产负债表跨两页：接成一张，重复的表头去掉，两页的位置都记下，单位跟着表走。"""
    head = "<tr><td>项目</td><td>2025年末</td></tr>"
    blocks = build_blocks("text06", pages(
        [element("paragraph_title", "二、合并资产负债表"), element("text", "单位：万元", y=0.4),
         table(f"<table>{head}<tr><td>货币资金</td><td>35.6</td></tr></table>")],
        [element("header", "某公司募集说明书"),
         table(f"<table>{head}<tr><td>总资产</td><td>410.2</td></tr></table>", y=0.05,
               continues_prev=True)],
    ))

    assert [b["block_id"] for b in blocks] == ["text06_b0001"]
    assert blocks[0]["text"] == (
        "## 二、合并资产负债表\n单位：万元\n| 项目 | 2025年末 |\n| --- | --- |\n"
        "| 货币资金 | 35.6 |\n| 总资产 | 410.2 |")
    assert [r["page"] for r in blocks[0]["regions"]] == [1, 2]
    assert blocks[0]["has_table"] is True


def test_unit_parsed_as_a_footnote_of_the_previous_table_goes_to_the_next_one():
    """资产负债表下面紧跟利润表：“单位：万元”被认成前一张表的注，利润表就不知道是万元还是元。"""
    first = table("<table><tr><td>项目</td></tr><tr><td>资产</td></tr></table>")
    first["content"].append({"type": "table_footnote", "content": "注：已审计"})
    first["content"].append({"type": "table_footnote", "content": "单位：万元"})
    blocks = build_blocks("text01", pages([
        first, table("<table><tr><td>项目</td></tr><tr><td>营业收入</td></tr></table>", y=0.8)]))
    assert [b["text"].split("\n")[-1] for b in blocks] == ["注：已审计", "| 营业收入 |"]
    assert blocks[1]["text"].startswith("单位：万元\n| 项目 |")


def test_merged_cells_are_filled_so_every_number_keeps_its_row_and_column_name():
    """合并单元格不展开的话，“120”那一列就看不出是 2025 年的。"""
    blocks = build_blocks("d", pages([table(
        '<table><tr><td rowspan="2">项目</td><td colspan="2">2025年</td></tr>'
        "<tr><td>金额</td><td>占比</td></tr><tr><td>借款</td><td>120</td><td>30%</td></tr>"
        "</table>")]))

    assert blocks[0]["text"].splitlines() == [
        "| 项目 | 2025年 | 2025年 |", "| --- | --- | --- |",
        "| 项目 | 金额 | 占比 |", "| 借款 | 120 | 30% |"]


@pytest.mark.parametrize(("head", "expected"), [
    ("项目2025年1-9月2024年度", "| 项目 | 2025年1-9月 | 2024年度 |"),
    ("2025年2024年项目6月30日12月31日", "| 项目 | 2025年6月30日 | 2024年12月31日 |"),
    # 两个期间写在一列里：拆开就把列对错了
    ("项目2025-09-30/2025年1-9月", "| 项目2025-09-30/2025年1-9月 | 项目2025-09-30/2025年1-9月 "
                                  "| 项目2025-09-30/2025年1-9月 |"),
])
def test_header_read_as_one_cell_is_split_back_into_its_columns(head, expected):
    """每一列的列名都一样时，分不清哪个数是哪一年的，对的证据也会核对不上。"""
    blocks = build_blocks("d", pages([table(
        f'<table><tr><td colspan="3">{head}</td></tr>'
        "<tr><td>短期借款</td><td>-</td><td>797.69</td></tr></table>")]))
    assert blocks[0]["text"].splitlines()[0] == expected


def test_long_table_is_split_and_every_part_repeats_the_header():
    rows = "".join(f"<tr><td>{'子公司' * 20}{n}</td><td>{n}.5</td></tr>" for n in range(200))
    blocks = build_blocks("d", pages([table(
        f"<table><tr><td>名称</td><td>持股</td></tr>{rows}</table>")]))

    assert len(blocks) > 1
    assert all(b["text"].startswith("| 名称 | 持股 |\n| --- |") for b in blocks)
    assert sum(b["text"].count("子公司" * 20) for b in blocks) == 200


def test_each_part_of_a_table_over_many_pages_only_records_its_own_pages():
    """长表拆开后每份都记全部页码的话，点最后一份的引用会翻到表的第一页。"""
    def page_table(n, **extra):
        rows = "".join(f"<tr><td>{'子公司' * 20}{i}</td><td>{n}.5</td></tr>" for i in range(60))
        return [table(f"<table><tr><td>名称</td><td>持股</td></tr>{rows}</table>", **extra)]
    blocks = build_blocks("d", pages(page_table(1), page_table(2, continues_prev=True),
                                     page_table(3, continues_prev=True)))

    assert blocks[0]["regions"][0]["page"] == 1
    assert [r["page"] for r in blocks[-1]["regions"]] == [3]


def test_section_path_follows_heading_numbers_not_everything_seen_before():
    """章节路径是当前所在的层级：“（二）”来了以后，“（一）”不再出现在路径里。"""
    body = "正文" * 250  # 够长，下一个标题会另起一段
    blocks = build_blocks("d", pages([
        element("paragraph_title", "第三节 发行人情况"), element("paragraph_title", "一、财务分析"),
        element("paragraph_title", "（一）资产"), element("text", body),
        element("paragraph_title", "（二）负债"), element("text", body),
        element("paragraph_title", "二、对外担保"), element("text", body)]))

    assert [b["section_path"] for b in blocks] == [
        ["第三节 发行人情况"],  # 段落属于它开头所在的章节
        ["第三节 发行人情况", "一、财务分析", "（二）负债"],
        ["第三节 发行人情况", "二、对外担保"]]


def test_long_text_overlaps_and_stays_under_the_limit():
    sentences = [f"第{n}句说明本期债券的偿付安排。" for n in range(300)]
    blocks = build_blocks("d", pages([element("text", "".join(sentences))]))

    assert all(len(b["text"]) <= MAX_TEXT_CHARS for b in blocks)
    joined = "".join(b["text"] for b in blocks)
    assert all(sentence in joined for sentence in sentences)
    assert blocks[1]["text"][:50] in blocks[0]["text"]  # 开头重复上一段的结尾


def test_scanned_numbers_are_marked_only_when_two_readings_disagree():
    """扫描页的数字两遍对不上，写初稿时不能直接用；对得上的照常使用。"""
    html = ("<table><tr><td>项目</td><td>金额</td></tr>"
            "<tr><td>净利润</td><td>1,234.5</td></tr></table>")

    def scanned(second_reading):
        page = pages([table(html)])[0] | {"second_reading": second_reading}
        return build_blocks("d", [page])[0]["from_scan"]

    assert scanned("净利润 1234.5") is False
    assert scanned("净利润 1,284.5") is True
    assert scanned("净利润 -1,234.5") is True  # 漏看负号，盈利会变成亏损
    assert scanned("") is True  # 用户上传的扫描页只读一遍，没法核对
