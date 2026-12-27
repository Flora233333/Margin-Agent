"""切段：把 MinerU 的解析结果（一页一页的标题、正文、表格）切成 blocks 表里的段落。

输入是 MinerU 的 middle_json 里的 pages，每页是一串带位置的元素：
    {"type": "paragraph_title", "bbox": [0.1, 0.2, 0.9, 0.25], "content": [{"type": "text", ...}]}
bbox 是占页面宽高的比例（0～1），左上角是原点。
扫描页没有文字层，内容是 OCR 认出来的，页上多带一个 second_reading：另一个模型读同一页得到的全文
（只读了一遍时是空字符串）。两次读到的数字对不上的段落标上 from_scan，写初稿时不直接采用。

输出的格式和旧语料一样，自训的检索模型按这个格式训练过，不能随便改：
    - 段落编号 <文档名>_b0001，从 1 开始连续；
    - 正文最多 1200 字一段，写不下时下一段重复上一段最后 100 字，避免一句话正好从中间断开；
    - 一张表单独成段，写成 | 单元格 | 单元格 |，第一行后面跟分隔行；
      超过 4800 字按行拆开，每段重复表头。
和旧语料不同、也更好的地方：
    - 章节路径是真正的层级（第三节 › 二、› （一）），旧的是把前面出现过的标题全列上；
    - 跨页的表接成一张；表名、“单位：万元”和表前面的一两句引导语跟着表走，读表时不用再翻前一段；
    - 记下每段在 PDF 的哪几页、什么位置（regions），点引用时能翻到原页。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from typing import Any

MAX_TEXT_CHARS = 1200
OVERLAP_CHARS = 100
# 遇到新标题时，已经攒够这么多字就另起一段；不够就接着攒，免得切出大量只有一两句的段落
MIN_TEXT_CHARS = 400
MAX_TABLE_CHARS = 4800
# 表格前面攒着的正文不到这么多字，就并进表格那一段，不单独切出一小段
MAX_TABLE_LEAD_CHARS = 200

# 页眉、页脚、页码每页都有，留着只会干扰搜索；图片没有文字（图的标题会保留）
SKIPPED = {"header", "footer", "page_number", "image_body", "chart_body"}

# 标题的编号决定它是第几级，数字越小越靠外层。
# MinerU 只区分整篇的大标题（1）和其他标题（2）；PDF 书签只有四分之一的文件有，所以按编号认
HEADING_LEVELS = [
    (1, re.compile(r"第\s*[一二三四五六七八九十百零\d]+\s*[章节编]|第[一二三四五六七八九十]+部分")),
    (2, re.compile(r"[一二三四五六七八九十]+\s*、|第\s*[一二三四五六七八九十百零\d]+\s*条")),
    (3, re.compile(r"[（(]\s*[一二三四五六七八九十]+\s*[）)]")),
    (5, re.compile(r"\d+(\s*[.．]\s*\d+)+")),  # 1.1、2.3.1
    (4, re.compile(r"\d+\s*[、.．]")),
    (6, re.compile(r"[（(]\s*\d+\s*[）)]|[①②③④⑤⑥⑦⑧⑨⑩]|\d+\s*[）)]")),
]
UNNUMBERED_LEVEL = 7  # 没有编号的标题（如“合并资产负债表”）挂在最近一个有编号的标题下面
TOP_TITLES = {
    "声明", "发行人声明", "公司声明", "目录", "释义", "重大事项提示", "重要提示", "致股东"}
MAX_HEADING_CHARS = 50  # 比这长的“标题”其实是一整句正文

UNIT_LINE = re.compile(r"[（(]?\s*(金额)?单位\s*[：:]")
NUMBER_CELL = re.compile(r"[（(]?[-+−]?[\d,，]+(\.\d+)?%?[）)]?")
TOC_LINE = re.compile(r"[.．·…\s]\d{1,3}$")
# 表头里的一个期间：2025年1-9月、2024年度、2024年12月31日、2024-12-31、2024.12.31
_DATE = (r"20\d\d(?:-\d\d-\d\d|\.\d{1,2}\.\d{1,2}"
         r"|年(?:\d{1,2}-\d{1,2}月|\d{1,2}月(?:\d{1,2}日|末)?|上半年度?|半年度|度|末)?)")
PERIOD = re.compile(f"{_DATE}(?:/{_DATE})?")  # 2025-09-30/2025年1-9月 是一列
# 挤成一格的表头：“项目2025年1-9月2024年度”；分两行印的是“2025年2024年项目6月30日12月31日”
JOINED_HEADER = re.compile(rf"(\D*)((?:{PERIOD.pattern})+)")
JOINED_TWO_LINES = re.compile(r"((?:20\d\d年)+)(\D*)((?:\d{1,2}月\d{1,2}日)+)")
SENTENCE_END = re.compile(r"(?<=[。！？；\n])")
CLAUSE_END = re.compile(r"(?<=[，,；;])")


@dataclass
class Element:
    """MinerU 的一个元素，已经变成纯文字。"""

    kind: str  # heading / text / table
    text: str  # 表格是空的，内容在 rows
    regions: list[dict[str, Any]]
    level: float = 0  # 标题的级别，见 HEADING_LEVELS
    rows: list[list[str]] | None = None
    row_regions: list[dict[str, Any]] | None = None  # 每一行在哪一页（跨页的表各行不同）
    caption: str = ""  # 表名、单位
    note: str = ""  # 表下面的注
    from_scan: bool = False  # 来自扫描页，而且有数字没核对上


# ------------------------------------------------------------ 第一步：读出元素


def _plain(content: Any) -> str:
    """content 可能是字符串，也可能是一层套一层的列表；全部拼成纯文字。"""
    if isinstance(content, str):
        return content
    return "".join(_plain(part["content"]) for part in content)


class _TableParser(HTMLParser):
    """把 <table> 变成二维数组。合并的单元格在它占的每一格里都填上同样的字。"""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.spans: dict[int, tuple[str, int]] = {}  # 列号 -> (文字, 还要往下填几行)
        self.cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self._fill_from_above()
            self.size = {name: int(value or 1) for name, value in attrs
                         if name in ("rowspan", "colspan")}
            self.cell = []

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self.cell is not None:
            text = clean(unicodedata.normalize("NFKC", "".join(self.cell))).replace("|", "/")
            for _ in range(self.size.get("colspan", 1)):
                if self.size.get("rowspan", 1) > 1:
                    self.spans[len(self.rows[-1])] = (text, self.size["rowspan"] - 1)
                self.rows[-1].append(text)
            self.cell = None
        elif tag == "tr":
            self._fill_from_above()

    def _fill_from_above(self) -> None:
        row = self.rows[-1]
        while len(row) in self.spans:
            column = len(row)
            text, left = self.spans.pop(column)
            row.append(text)
            if left > 1:
                self.spans[column] = (text, left - 1)


# 全角的字母、数字、百分号转半角；中文标点保持原样（表格单元格里则一律转半角，和旧语料一致）
HALF_WIDTH = {ord(full): unicodedata.normalize("NFKC", full)
              for full in map(chr, range(0xFF01, 0xFF5F)) if full.isalnum() or full in "％．"}


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(HALF_WIDTH)).strip()


def parse_table(html: str) -> list[list[str]]:
    parser = _TableParser()
    parser.feed(html)
    width = max((len(row) for row in parser.rows), default=0)
    return [split_joined_header(row + [""] * (width - len(row)))
            for row in parser.rows if any(row)]


def split_joined_header(row: list[str]) -> list[str]:
    """MinerU 有时把整行表头认成一个格子（“项目2025年1-9月2024年度2023年度”），按期间拆回各列。

    不拆的话每一列的列名都一样，看不出哪个数是哪一年的。只有期间正好比列数少一个时才拆
    （第一列是“项目”），其他情况分不清哪个期间对哪一列，保持原样。
    """
    texts = {cell for cell in row if cell}
    if len(row) < 3 or len(texts) != 1:
        return row
    text = texts.pop().replace(" ", "")
    if match := JOINED_HEADER.fullmatch(text):
        label, periods = match[1], PERIOD.findall(match[2])
    elif match := JOINED_TWO_LINES.fullmatch(text):
        years, days = re.findall(r"20\d\d年", match[1]), re.findall(r"\d+月\d+日", match[3])
        label = match[2]
        periods = [year + day for year, day in zip(years, days, strict=False)]
    else:
        return row
    return [label, *periods] if len(periods) == len(row) - 1 else row


def _is_toc(lines: list[str]) -> bool:
    """目录页：大部分行以页码结尾。目录里全是标题，留着会在搜索时抢走真正的章节。"""
    return len(lines) >= 3 and sum(bool(TOC_LINE.search(line)) for line in lines) > len(lines) / 2


# 负号前面紧挨着数字时是连字符（2024-2025），不算负号
NUMBER = re.compile(r"(?:(?<![\d年月日])[-−])?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?%?")


def _numbers(text: str) -> set[str]:
    """文字（或表格 HTML）里的数字，用来比较两次识别的结果。

    去掉千分位逗号，保留负号和百分号：-12.5 认成 12.5 也算没对上。
    """
    text = re.sub(r"<[^>]+>", " ", clean(text))  # 标签里的 rowspan="2" 不算
    return {re.sub("[,，]", "", number).replace("−", "-") for number in NUMBER.findall(text)}


def read_elements(pages: list[dict[str, Any]]) -> list[Element]:
    elements: list[Element] = []
    for page in pages:
        for block in page.get("blocks", []):  # 空白页没有这个字段
            if block["type"] in SKIPPED:
                continue
            region = {"page": page["page_idx"] + 1, "bbox": [round(v, 4) for v in block["bbox"]]}
            add = _add_table if block["type"] == "table" else _add_text
            element = add(elements, block, region)
            if element is not None and "second_reading" in page:
                read = _numbers(_plain(block["content"]))
                if not read <= _numbers(page["second_reading"]):
                    element.from_scan = True
    return elements


def _add_text(
    elements: list[Element], block: dict[str, Any], region: dict[str, Any]
) -> Element | None:
    """加进一段正文或标题；返回它所在的元素，没有内容时返回 None。"""
    kind = block["type"]
    if kind in ("index", "list"):
        lines = [clean(_plain(item["content"])) for item in block["content"]]
        text = "" if _is_toc(lines) else "\n".join(line for line in lines if line)
    else:
        parts = block["content"]
        if not isinstance(parts, str):  # 公式是一个字符串，其他都是一串零件
            parts = [part for part in parts if part["type"] not in SKIPPED]
        text = clean(_plain(parts))
    if not text:
        return None
    if block.get("continues_prev") and elements and elements[-1].kind == "text":
        # 一段话跨了页：接回去，中间不加换行
        elements[-1].text += text
        elements[-1].regions.append(region)
    elif kind.endswith("_title") and len(text) <= MAX_HEADING_CHARS:
        level = 1 if kind == "doc_title" else heading_level(text)
        elements.append(Element("heading", text, [region], level))
    else:
        elements.append(Element("text", text, [region]))
    return elements[-1]


def _add_table(
    elements: list[Element], block: dict[str, Any], region: dict[str, Any]
) -> Element | None:
    parts: dict[str, list[str]] = {}
    for part in block["content"]:
        parts.setdefault(part["type"], []).append(_plain(part["content"]))
    rows = [row for html in parts.get("table_body", []) for row in parse_table(html)]
    caption = "\n".join(clean(text) for text in parts.get("table_caption", []))
    note = "\n".join(clean(text) for text in parts.get("table_footnote", []))
    if not rows:
        return None
    if block.get("continues_prev") and elements and elements[-1].rows is not None:
        previous = elements[-1]
        # 跨页的表：下一页如果又印了一遍表头，去掉重复的那一行
        rows = rows[1:] if rows[0] == previous.rows[0] else rows
        previous.rows += rows
        previous.row_regions += [region] * len(rows)
        previous.regions.append(region)
        previous.note = "\n".join(filter(None, [previous.note, note]))
        return previous
    # “单位：万元”常被认成表格前面单独的一行正文，挪到表里，读这张表时才知道单位
    if elements and elements[-1].kind == "text" and UNIT_LINE.match(elements[-1].text) \
            and len(elements[-1].text) <= MAX_HEADING_CHARS:
        unit = elements.pop()
        caption = "\n".join(filter(None, [caption, unit.text]))
    if elements and elements[-1].rows is not None:
        # 也有认成上一张表的注的：上一张表的最后一行注是单位，就是这张表的
        others, _, last = elements[-1].note.rpartition("\n")
        if UNIT_LINE.match(last):
            elements[-1].note = others
            caption = "\n".join(filter(None, [caption, last]))
    elements.append(Element("table", "", [region], rows=rows, row_regions=[region] * len(rows),
                            caption=caption, note=note))
    return elements[-1]


# ------------------------------------------------------------ 第二步：切成段落


def heading_level(text: str) -> float:
    if text.replace(" ", "") in TOP_TITLES:
        return 1
    for level, pattern in HEADING_LEVELS:
        match = pattern.match(text)
        if match and level == 5:
            return level + len(re.findall(r"[.．]", match.group())) / 10  # 3.2 在 3.2.1 的外层
        if match:
            return level
    return UNNUMBERED_LEVEL


class _Blocks:
    """边读边切：手上攒着一段正文，攒满了或者遇到表格就交出去。"""

    def __init__(self, doc_key: str) -> None:
        self.doc_key = doc_key
        self.blocks: list[dict[str, Any]] = []
        self.path: list[tuple[float, str]] = []  # 当前所在的章节：[(级别, 标题), ...]
        self.headings = 0
        self.section_id = "s000"
        self._clear()

    def _clear(self) -> None:
        self.parts: list[Element] = []  # 攒着的文字，每块带着自己的位置和扫描标记
        self.size = 0
        self.section: tuple[str, list[str]] | None = None

    def add_heading(self, element: Element) -> None:
        if self.size >= MIN_TEXT_CHARS:
            self.flush()
        self.path = [item for item in self.path if item[0] < element.level]
        self.path.append((element.level, element.text))
        self.headings += 1
        self.section_id = f"s{self.headings:03d}"
        mark = "# " if element.level == 1 else "## "
        self.add_text(Element("text", mark + element.text, element.regions,
                              from_scan=element.from_scan))

    def add_text(self, element: Element) -> None:
        for piece in split_long(element.text, MAX_TEXT_CHARS):
            if self.parts and self.size + 1 + len(piece) > MAX_TEXT_CHARS:
                tail = _tail(self.parts, OVERLAP_CHARS)
                self.flush()
                if sum(len(part.text) + 1 for part in tail) + len(piece) <= MAX_TEXT_CHARS:
                    for part in tail:
                        self._append(part)
            self._append(replace(element, text=piece))

    def _append(self, part: Element) -> None:
        if self.section is None:  # 段落属于它开头所在的章节
            self.section = self.section_id, [title for _, title in self.path]
        self.size += len(part.text) + (1 if self.parts else 0)
        self.parts.append(part)

    def add_table(self, element: Element) -> None:
        if self.size > MAX_TABLE_LEAD_CHARS:
            self.flush()
        lead = self.parts
        self.section = self.section_id, [title for _, title in self.path]
        for head, body in split_table(element.rows):
            rows = element.rows[:head] + [element.rows[i] for i in body]
            width = max(len(row) for row in rows)
            lines = [f"| {' | '.join(row + [''] * (width - len(row)))} |" for row in rows]
            lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
            text = "\n".join(filter(None, [*(part.text for part in lead), element.caption,
                                           *lines, element.note]))
            # 跨很多页的表拆开后，每一份只记自己那几行所在的页，点引用才不会翻到表的第一页
            regions = [element.row_regions[i] for i in body] or element.regions
            self._emit(text, [r for part in lead for r in part.regions] + regions,
                       has_table=True,
                       from_scan=element.from_scan or any(part.from_scan for part in lead))
            lead = []  # 拆成几份时，引导语只放第一份
        self._clear()

    def flush(self) -> None:
        if self.parts:
            self._emit("\n".join(part.text for part in self.parts),
                       [region for part in self.parts for region in part.regions],
                       has_table=False, from_scan=any(part.from_scan for part in self.parts))
        self._clear()

    def _emit(self, text: str, regions: list[dict[str, Any]], *, has_table: bool,
              from_scan: bool) -> None:
        assert self.section is not None
        section_id, section_path = self.section
        self.blocks.append({
            "block_id": f"{self.doc_key}_b{len(self.blocks) + 1:04d}",
            "ordinal": len(self.blocks),
            "text": text,
            "section_id": section_id,
            "section_path": section_path,
            "has_table": has_table,
            "regions": merge_regions(regions),
            "from_scan": from_scan,
        })


def _tail(parts: list[Element], limit: int) -> list[Element]:
    """最后 limit 个字，每块仍然带着自己的位置和扫描标记。"""
    tail: list[Element] = []
    for part in reversed(parts):
        tail.insert(0, replace(part, text=part.text[-limit:]))
        limit -= len(part.text) + 1  # 1 是两块之间的换行
        if limit <= 0:
            break
    return tail


def split_long(text: str, limit: int) -> list[str]:
    """超过上限的一段先按句号断，再按逗号断，都不行就硬切。"""
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    for sentence in SENTENCE_END.split(text):
        clauses = [sentence] if len(sentence) <= limit else CLAUSE_END.split(sentence)
        for clause in clauses:
            pieces += [clause[i:i + limit].strip() for i in range(0, len(clause), limit)]
    return [piece for piece in pieces if piece]


def split_table(rows: list[list[str]]) -> list[tuple[int, list[int]]]:
    """长表按行拆开。每一份是（表头有几行，正文是第几行到第几行），表头是开头没有数字的那几行。"""
    head = 1
    while head < min(4, len(rows)) and not any(NUMBER_CELL.fullmatch(c) for c in rows[head][1:]):
        head += 1
    if head == min(4, len(rows)):
        head = 1  # 整张表都是文字，分不出表头有几行，按一行算
    groups: list[tuple[int, list[int]]] = [(head, [])]
    size = 0
    for i, row in enumerate(rows[head:], head):
        row_size = sum(len(cell) for cell in row) + len(row)
        if groups[-1][1] and size + row_size > MAX_TABLE_CHARS:
            groups.append((head, []))
            size = 0
        groups[-1][1].append(i)
        size += row_size
    return groups


def merge_regions(regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一页的几个框合成一个大框：跳到原页时标出大致位置就够了。"""
    merged: dict[int, list[float]] = {}
    for region in regions:
        x0, y0, x1, y1 = region["bbox"]
        box = merged.setdefault(region["page"], [x0, y0, x1, y1])
        box[:] = [min(box[0], x0), min(box[1], y0), max(box[2], x1), max(box[3], y1)]
    return [{"page": page, "bbox": box} for page, box in sorted(merged.items())]


def build_blocks(doc_key: str, pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一份文档的 MinerU 解析结果 -> 段落列表（字段对应 blocks 表的列）。"""
    builder = _Blocks(doc_key)
    for element in read_elements(pages):
        if element.kind == "heading":
            builder.add_heading(element)
        elif element.kind == "table":
            builder.add_table(element)
        else:
            builder.add_text(element)
    builder.flush()
    return builder.blocks
