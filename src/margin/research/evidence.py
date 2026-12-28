"""核对子 Agent 存下的证据：每一条都和原文比，对不上的退回去，写明原因让它改。

核对为什么不能只看“这个数在不在原文里”：同一张表里流动比率和应收账款周转率都是 1.70，
只核对数字，行拿错了也会通过。所以表格里的数要同时对上行名、列名。

程序只管这几件能算清楚的事：数和原文一致、是要找的那一行、单位原文写过、正负的意思、算式。
该读哪一段、文件里有没有披露，由子 Agent 判断。
"""

from __future__ import annotations

import ast
import re
import unicodedata
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..compose import TABLE_RULE, surroundings
from ..harness.calc import compute
from ..harness.citation import cuts_number, match_citation
from ..retrieval import Corpus

# 完整的数：“20.5”不会匹配到“120.5”里，“120”也不会匹配到“-120”
NUMBER = re.compile(r"(?<![\d.])[-]?\d[\d,]*(?:\.\d+)?%?")
TOTAL_ROWS = {"合计", "总计", "小计"}
PARENTHESES = re.compile(r"\([^()]*\)")
ADJUSTED = re.compile(r"扣除|扣非|剔除|不含|模拟|备考")
SCOPE = re.compile(rf"合并|母公司|归属于|{ADJUSTED.pattern}")
UNIT_LINE = re.compile(r"单位:?([^|)]+)")
PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?%?")
EVIDENCE_ID = re.compile(r"E\d+")
# 清单里给模型看的提醒，例如“净利润（不是归属于母公司股东的净利润）”
REMINDER = re.compile(r"（不是[^）]*）")
# 指标名本身就是亏损、流出，数还是负的，实际是反过来的：“净汇兑亏损 -5,347.73”是赚了
OPPOSITE = {"亏损": "收益", "流出": "净流入"}
OPPOSITE_NAME = re.compile("|".join(OPPOSITE))
# “净利润（净亏损以“-”号填列）”“信用减值损失（损失以“-”号填列）”：写明了负数就是亏损
MINUS_IS_LOSS = re.compile(r"(?:亏损|损失|流出)以.{0,3}-.{0,3}号")


class Rejected(Exception):
    """这一条和原文对不上。说明写给子 Agent 看，它照着改。"""


class Evidence(BaseModel):
    """原文里直接写着的一个事实。字段说明会发给子 Agent。"""

    # 发给模型的说明里每个字段都是必填，没有的写 null。llama.cpp 按说明里的顺序限制输出，
    # 可选的字段跳过去就补不回来：真跑里漏了 metric_no、value，退回几次都改不对
    model_config = ConfigDict(extra="forbid", json_schema_extra=lambda schema: schema.update(
        required=list(schema["properties"])))

    metric_no: int | None = Field(
        default=None,
        description="回答的是“要找的内容”里的第几个，写编号；不在其中、另外存的有用信息写 null")
    doc_id: str
    block_id: str = Field(description="这个事实写在哪一段，要先读过")
    subject: str = Field(description="说的是谁")
    metric: str = Field(description="指标名，和原文一致")
    value: str | None = Field(
        default=None, description="照抄那一格或那句话里的数，不换算、不改写，例如 32.72%、-。"
                                  "文字结论写 null，以 quote 为准")
    unit: str | None = Field(
        default=None, description="万元、元、倍……看表格上方的“单位：”；自带 % 或文字结论的写 null")
    period: str = Field(description="期间或时点，例如 2025 年 1-6 月、2025-06-30")
    basis: Literal["合并", "母公司", "备考合并", "未写明"] = Field(
        default="未写明", description="看表名、章节名和行名；文字结论写“未写明”")
    row_label: str | None = Field(
        default=None, description="来自表格的写这一行的行名，照抄；来自正文的写 null")
    column_label: str | None = Field(
        default=None, description="来自表格的写这一列的标题，照抄；来自正文的写 null")
    quote: str | None = Field(
        default=None, description="来自正文的写包含这个事实的原句或半句，逐字照抄，取最能说明"
                                  "问题的连续一两句，不要整段抄，也不要用省略号跳过中间的字；"
                                  "来自表格的写 null")
    note: str | None = Field(
        default=None,
        description="只看这一条容易误解时写一句：负数是赚是亏、原文怎么解释、有什么限定；"
                    "不需要就写 null")


def shown(metric: str) -> str:
    """指标名写给用户看的样子：去掉只给模型看的提醒。"""
    return REMINDER.sub("", metric)


def found_metrics(evidence: list[dict[str, Any]], derived: list[dict[str, Any]]) -> set[int | None]:
    """要找的内容里有着落的是哪几个：原文直接写着的，或者用证据算出来的。"""
    return {entry["metric_no"] for entry in [*evidence, *derived]}


def _norm(text: str) -> str:
    """统一全角半角、去掉空白和千分位逗号，再比较。"""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[−–]", "-", text)
    return re.sub(r"(?<=\d),(?=\d)", "", re.sub(r"\s+", "", text))


def _numbers(text: str) -> set[str]:
    return set(NUMBER.findall(_norm(text)))


def _cells(line: str) -> list[str]:
    return [_norm(cell) for cell in line.strip().strip("|").split("|")]


# ---------------------------------------------------------------- 程序核对


def _table_row(evidence: Evidence, block: dict[str, Any]) -> str | None:
    """表格里的证据：找到行名、列名、数值都对上的那一行，返回整行原文；找不到返回 None。"""
    lines = block["text"].split("\n")
    value, column = _norm(evidence.value), _norm(evidence.column_label or "")
    row_label = _norm(evidence.row_label or "")
    if not column:
        return None
    start = 0  # 这张表从哪一行开始
    for i, line in enumerate(lines):
        if not line.startswith("|"):
            start = i + 1
            continue
        if TABLE_RULE.fullmatch(line.strip()):
            continue
        cells = _cells(line)
        for j, cell in enumerate(cells):
            if cell != value or row_label not in cells[:j]:
                continue
            above = [_cells(head)[j] for head in lines[start:i] if j < len(_cells(head))]
            # 只能是模型写的包含在表头里。反过来不行：它会把单位自己补进列名，“期末余额（万元）”
            if not any(column in head for head in above):
                continue
            if row_label in TOTAL_ROWS and not _about(evidence.metric, block, lines[:start]):
                continue
            return line.strip()
    return None


def _about(metric: str, block: dict[str, Any], before: list[str]) -> bool:
    """“合计”这一行是谁的合计，只能看表名和章节名：里面要有指标名里连着的 4 个字。"""
    return _share_words(metric, "".join([*(block["section_path"] or []), *before]))


def _share_words(name: str, context: str) -> bool:
    """名字里有没有连着的 4 个字出现在 context 里；名字不到 4 个字时要整个出现。"""
    name, context = _norm(name), _norm(context)
    return any(name[k:k + 4] in context for k in range(max(1, len(name) - 3)))


def _full_label(row_label: str, value: str, line: str) -> str:
    """行名占两列时（“资产负债率(%) | 合并”）模型常只写其中一列，核对时两列一起看。

    后面的列只要写口径的：还可能是附注编号（“七、61”），接上去就认不出行名了。
    """
    label = _norm(row_label)
    if label in TOTAL_ROWS:
        return label
    cells = _cells(line)
    at = cells.index(label) + 1
    return "".join([*cells[:at], *(cell for cell in cells[at:cells.index(_norm(value), at)]
                                   if SCOPE.search(cell))])


def _is_line_of(metric: str, row_label: str) -> bool:
    """表格的这一行是不是要找的报表项目。

    数字、行名、列名都对得上，也可能根本不是要找的指标：把应收账款周转率那一行说成流动比率。
    """
    row, wanted = _norm(row_label), _norm(metric)
    if row in TOTAL_ROWS:  # 是谁的合计，前面看表名核对过了
        return True
    # “资产负债率(扣除代理款)”和“资产负债率”是两个数，这种括号不能当成说明去掉
    if ADJUSTED.search(row) and not ADJUSTED.search(wanted):
        return False
    name = PARENTHESES.sub("", row).split("、")[-1].split(":")[-1]  # “五、净利润(…)”“其中:营业收入”
    plain = PARENTHESES.sub("", wanted)
    if "归属于" in row and "归属于" not in plain:
        return False
    if "母公司" in row.replace("归属于母公司", "") and "合并" in wanted:
        return False
    return _share_words(name, plain)


def _unit_is_stated(evidence: Evidence, block: dict[str, Any], match: str) -> bool:
    """单位是不是原文写的。写错单位差一千倍，所以原文没有的一律去掉，初稿会说“未写明”。"""
    unit = _norm(evidence.unit or "")
    text = _norm(block["text"][:block["text"].find(match)])
    near = _norm(match + (evidence.column_label or ""))
    if match.startswith("|"):
        declared = UNIT_LINE.findall(text)  # 离这一行最近的“单位：万元”
        near += declared[-1] if declared else text
    # “元”不能在“万元”里找到
    return re.search(rf"(?<![百千万亿]){re.escape(unit)}", near) is not None


def verify(evidence: Evidence, block: dict[str, Any]) -> str:
    """返回这条证据在原文里的那一行或那一句；对不上抛 Rejected。"""
    text = block["text"]
    if evidence.row_label is not None:
        if evidence.value is None:
            raise Rejected("来自表格的要写 value，照抄那一格")
        row = _table_row(evidence, block)
        if row is None:
            value = _norm(evidence.value)
            same = [line for line in text.split("\n") if line.startswith("|")
                    and value in _cells(line)]
            raise Rejected(
                f"行名、列名和数值没有同时对上。这个数在这一段的这些行里：{same[:3]}。"
                "行名、列名照抄，看清是不是要找的那一行、那一列" if same
                else "这一段的表格里没有这个数。value 照抄那一格的内容，不要换算、改写")
        return row
    if evidence.quote is None:
        raise Rejected("来自表格的写 row_label 和 column_label，来自正文的写 quote")
    match = match_citation(text, [text], evidence.quote)
    quote = match.matched_text if match.accepted else None
    if match.error == "quote_ambiguous":  # 同一句话在这一段里出现了几次，用第一处
        at = text.find(evidence.quote)
        if at >= 0 and not cuts_number(text, at, at + len(evidence.quote)):
            quote = evidence.quote
    if match.error == "quote_too_short":
        raise Rejected("quote 太短，至少要有 6 个字，把前后的几个字也抄上")
    if quote is None:
        raise Rejected("quote 和原文对不上：要是原文里连续的一段，逐字照抄，不能用省略号跳字，"
                       "也不能从数字中间截断。换成更短的一句就行")
    if "|" in quote:
        raise Rejected("这是表格里的内容，写 row_label 和 column_label，不要写 quote")
    if evidence.value is not None and not _numbers(evidence.value) <= _numbers(quote):
        raise Rejected("value 里的数不在 quote 里（正负号也要一样）")
    return quote


def check(
    evidence: Evidence, item: dict[str, Any], block: dict[str, Any], corpus: Corpus
) -> dict[str, Any]:
    """核对一条证据，返回要存下来的内容；对不上抛 Rejected。"""
    match = verify(evidence, block)
    metrics = item["metrics"]
    no = evidence.metric_no if evidence.metric_no in range(1, len(metrics) + 1) else None
    if evidence.row_label and item["report_lines"]:
        # 对应着哪个指标的，行名要是那个指标；另外存的，行名要和它自己写的指标名一致
        named = no and not item.get("own_names")
        wanted = metrics[no - 1] if named else evidence.metric
        label = _full_label(evidence.row_label, evidence.value, match)
        if not _is_line_of(wanted, label):
            raise Rejected(f"这一行是“{label}”，不是“{wanted}”。换成要找的那一行；"
                           "这个数本身有用的话，metric_no 写 null、metric 照抄行名")
    value = evidence.value
    if value is None or (
            not evidence.row_label and not PLAIN_NUMBER.fullmatch(_norm(value))):
        value = match  # 文字结论直接用原句：模型概括时可能把“不存在”写成“存在”
    unit = evidence.unit
    if unit and not _unit_is_stated(evidence, block, match):
        unit = None
    before, after = surroundings(block["text"], match) or ("", "")
    return {
        **evidence.model_dump(include={"subject", "metric", "period", "basis", "note"}),
        "metric_no": no, "value": value, "unit": unit,
        "doc_id": block["doc_id"], "block_id": block["block_id"], "match": match,
        "before": before, "after": after,
        "opposite": _opposite(value, match),
        # 审核时用：是不是财务报表里的一行；是不是扫描页上没认准的
        "report_line": bool(evidence.row_label and item["report_lines"]),
        "from_scan": block["from_scan"],
        "source": corpus.source_of(block["doc_id"], block["block_id"]),
    }


def _opposite(value: str, match: str) -> str | None:
    """负的“亏损”实际是收益，负的“流出”实际是净流入；不是这种情况返回 None。

    只看紧挨着这个数的名字。“损失”不管：利润表里的“资产减值损失 -120”有的公司表示亏了 120，
    有的表示赚了 120，光看这一行分不清。
    """
    number = _norm(value)
    if not PLAIN_NUMBER.fullmatch(number) or not number.startswith("-"):
        return None
    text = _norm(match)
    if MINUS_IS_LOSS.search(text):
        return None
    if match.startswith("|"):
        name = PARENTHESES.sub("", "".join(_cells(match)[:_cells(match).index(number)]))
    else:  # “净汇兑亏损分别为 4,603.50 万元、3,262.56 万元和 -5,347.73 万元”：看这半句
        name = re.split(r"[,，;；。]", text[:text.index(number)])[-1]
    found = OPPOSITE_NAME.findall(name)
    return OPPOSITE[found[-1]] if found else None


def calculate(
    metric: str, expression: str, stated: str, kept: list[dict[str, Any]]
) -> dict[str, Any]:
    """按算式算出结果。kept：已经存下的证据。算不出来、单位对不上抛 ValueError。"""
    by_id = {e["id"]: i for i, e in enumerate(kept)}
    used = list(dict.fromkeys(EVIDENCE_ID.findall(expression)))
    unknown = [id_ for id_ in used if id_ not in by_id]
    if unknown or not used:
        raise ValueError(f"算式里要用存下来的证据编号，没有 {'、'.join(unknown) or '用到证据'}")
    inputs = {id_: kept[by_id[id_]] for id_ in used}
    values = {id_: _norm(e["value"]).rstrip("%") for id_, e in inputs.items()}
    if not all(re.fullmatch(r"-?\d+(\.\d+)?", value) for value in values.values()):
        raise ValueError("参加计算的证据里有的不是一个数")
    units = {"%" if e["value"].endswith("%") else e["unit"] for e in inputs.values()}
    if len(units) != 1:
        raise ValueError("参加计算的几个数单位要一样")
    computed = compute(expression, values, 2)
    return {
        "metric": metric, "result": f"{Decimal(computed['result']):,}",
        "unit": _result_unit(computed["expression_normalized"], units.pop(), stated),
        # 给人看的算式：E1 - E3 写成 32.72 - 31.34
        "formula": EVIDENCE_ID.sub(lambda m: values[m.group(0)], expression),
        "inputs": [by_id[id_] for id_ in used],
    }


def _result_unit(expression: str, unit: str | None, stated: str) -> str:
    """计算结果的单位。模型写的 stated 不能直接信：100 万元加 50 万元，它可能写成 150 亿元。

    按算式推：几个数加减，结果还是原来的单位；两个数相除，单位约掉了，
    乘过 100 是百分比，没乘是倍数。
    推不出来、或者和模型写的矛盾，抛 ValueError，这个结果就不要了。
    """
    tree = ast.parse(expression, mode="eval").body
    scaled = any(isinstance(node, ast.Constant) for node in ast.walk(tree))
    power, hundreds = _dimension(tree)
    if (power, hundreds) == (1, 0):
        if unit == "%" and stated in ("个百分点", "百分点"):
            return stated
        if scaled and stated != (unit or ""):  # 例如除以 10000 换算单位，分不清该是哪个
            raise ValueError("算式里有换算")
        return unit or ""
    if (power, hundreds) == (0, 1) and stated == "%":
        return stated
    if (power, hundreds) == (0, 0) and stated in ("倍", "次", ""):
        return stated
    raise ValueError("推不出单位")


def _dimension(node: ast.expr) -> tuple[int, int]:
    """算式的结果带几次单位、净乘了几个 100。金额是 (1, 0)，E1 / E2 * 100 是 (0, 1)。"""
    if isinstance(node, ast.Name):
        return 1, 0
    if isinstance(node, ast.Constant):
        return 0, int(node.value == 100)
    if isinstance(node, ast.UnaryOp):
        return _dimension(node.operand)
    if isinstance(node, ast.Call) and node.func.id == "round":
        return _dimension(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Div)):
        sign = 1 if isinstance(node.op, ast.Mult) else -1
        left, right = _dimension(node.left), _dimension(node.right)
        return left[0] + sign * right[0], left[1] + sign * right[1]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):  # 复合增长率：比例开几次方
        parts, same = [node.left], (0, 0)
    elif isinstance(node, ast.BinOp):  # 加、减
        parts, same = [node.left, node.right], None
    elif isinstance(node, ast.Call) and node.func.id in ("sum", "avg", "max", "min", "abs"):
        parts, same = node.args, None
    else:
        raise ValueError("推不出单位")
    dimensions = {_dimension(part) for part in parts}
    if len(dimensions) != 1 or same not in (None, *dimensions):
        raise ValueError("单位不同的数不能相加")
    return dimensions.pop()
