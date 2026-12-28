"""整理证据：子 Agent（自训模型）只会搜索、阅读和引用，交不出结构化的结果，所以分两步：

    1. 主模型看它读过的原文，挑出这一项需要的事实，写成一条条证据（主体、指标、数值、期间、口径）；
    2. 程序逐条和原文核对，对不上的丢掉。

核对为什么不能只看“这个数在不在原文里”：同一张表里流动比率和应收账款周转率都是 1.70，
只核对数字，行拿错了也会通过。所以表格里的数要同时对上行名、列名。
"""

from __future__ import annotations

import ast
import logging
import re
import unicodedata
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from ..budget import OutOfBudget, estimate_tokens
from ..compose import TABLE_RULE, surroundings
from ..harness.calc import compute
from ..harness.citation import cuts_number, match_citation
from ..llm import ChatModel
from ..retrieval import Corpus
from .skill import ask_json, separate

log = logging.getLogger(__name__)

MAX_TOKENS = 16_000  # 思考 + 最多十来条证据的 JSON；8000 时真跑有截断，查到的东西就白丢了
# 写作预算 30 万里，最多这么多用来给模型看原文，剩下的写初稿和审核。每一项可能整理两次（还有补查）
MATERIAL_TOKENS = 180_000
MATERIAL_TOKENS_PER_ITEM = 25_000

# 完整的数：“20.5”不会匹配到“120.5”里，“120”也不会匹配到“-120”
NUMBER = re.compile(r"(?<![\d.])[-]?\d[\d,]*(?:\.\d+)?%?")
TOTAL_ROWS = {"合计", "总计", "小计"}
PARENTHESES = re.compile(r"\([^()]*\)")
ADJUSTED = re.compile(r"扣除|扣非|剔除|不含|模拟|备考")
UNIT_LINE = re.compile(r"单位:?([^|)]+)")
PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?%?")
EVIDENCE_ID = re.compile(r"E\d+")
# 清单里给模型看的提醒，例如“净利润（不是归属于母公司股东的净利润）”
REMINDER = re.compile(r"（不是[^）]*）")


class Evidence(BaseModel):
    """原文里直接写着的一个事实。"""

    id: str  # E1、E2……，算式里用
    source: int  # 来自第几段原文
    metric_no: int | None = None  # 对应第几个“应该找到的指标”；另外补充的为空
    subject: str
    metric: str
    value: str
    unit: str | None = None
    period: str
    basis: Literal["合并", "母公司", "备考合并", "未写明"]
    row_label: str | None = None  # 来自表格时：行名和列名，照抄
    column_label: str | None = None
    quote: str | None = None  # 来自正文时：包含这个事实的原句


class Derived(BaseModel):
    """算出来的事实。模型只写算式，结果由程序算。"""

    metric: str
    expression: str  # E1 - E2，用证据的 id
    unit: str


class NotUsable(BaseModel):
    """看起来像、其实不是要找的原文，例如子公司的财务数据。"""

    source: int
    reason: str


class EvidenceReply(BaseModel):
    # 先按普通字典收下、再逐条检查：一条写得不对，不连累其他的
    evidence: list[dict[str, Any]]
    derived: list[dict[str, Any]] = []
    not_usable: list[dict[str, Any]] = []


def shown(metric: str) -> str:
    """指标名写给用户看的样子：去掉只给模型看的提醒。"""
    return REMINDER.sub("", metric)


def _norm(text: str) -> str:
    """统一全角半角、去掉空白和千分位逗号，再比较。"""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[−–]", "-", text)
    return re.sub(r"(?<=\d),(?=\d)", "", re.sub(r"\s+", "", text))


def _numbers(text: str) -> set[str]:
    return set(NUMBER.findall(_norm(text)))


def _cells(line: str) -> list[str]:
    return [_norm(cell) for cell in line.strip().strip("|").split("|")]


# ---------------------------------------------------------------- 给模型看的原文


def materials_of(
    episode: dict[str, Any], corpus: Corpus, max_tokens: int
) -> list[dict[str, Any]]:
    """子 Agent 读过的段落，引用过的排在前面，其余的后读的排在前面，直到长度用完。

    给整段而不是它读到的那几行：表头和单位常在前几行，从中间读起就看不到。
    """
    cited = [(c["doc_id"], c["block_id"]) for c in episode["citations"]]
    read = [(doc_id, block_id) for doc_id, block_id, _ in episode["visible_texts"]]
    materials, left = [], max_tokens
    for _doc_id, block_id in dict.fromkeys(cited + read[::-1]):
        block = corpus.by_id[block_id]
        cost = estimate_tokens(block["text"])
        if cost <= left:
            left -= cost
            materials.append(block)
    return materials


def _render(item: dict[str, Any], materials: list[dict[str, Any]], corpus: Corpus) -> str:
    metrics = "\n".join(f"{no}. {metric}" for no, metric in enumerate(item["metrics"], 1))
    parts = [f"清单里的这一项：{item['name']}\n问题：{item['question']}\n\n"
             f"应该找到的指标：\n{metrics}"]
    for no, block in enumerate(materials, 1):
        sections = " › ".join(block["section_path"] or [])
        parts.append(f"【原文 {no}】{corpus.name_of(block['doc_id'])}　章节：{sections}\n"
                     f"{block['text']}")
    return "\n\n".join(parts)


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


def verify(evidence: Evidence, block: dict[str, Any]) -> str | None:
    """返回这条证据在原文里的那一行或那一句；对不上返回 None。"""
    if evidence.row_label is not None:
        return _table_row(evidence, block)
    if evidence.quote is None:
        return None
    match = match_citation(block["text"], [block["text"]], evidence.quote)
    quote = match.matched_text if match.accepted else None
    if match.error == "quote_ambiguous":  # 同一句话在这一段里出现了几次，用第一处
        at = block["text"].find(evidence.quote)
        if at >= 0 and not cuts_number(block["text"], at, at + len(evidence.quote)):
            quote = evidence.quote
    if quote is None:
        return None
    if "|" in quote or not _numbers(evidence.value) <= _numbers(quote):
        return None  # 从表格里抄的必须写行名和列名；说到的数字必须都在引文里
    return quote


def check_reply(
    reply: EvidenceReply, item: dict[str, Any], materials: list[dict[str, Any]], corpus: Corpus
) -> dict[str, Any]:
    """核对模型整理的结果。返回 {evidence, derived, missing, not_usable}；对不上的丢掉。"""
    kept: list[dict[str, Any]] = []
    position: dict[str, int] = {}  # 证据的 id -> 留下来的第几条（从 0 开始）
    for no, raw in enumerate(reply.evidence, 1):
        try:
            evidence = Evidence.model_validate(raw)
        except ValidationError:
            log.warning("「%s」第 %s 条证据的格式不对，丢掉", item["name"], no)
            continue
        if not 1 <= evidence.source <= len(materials):
            continue
        if evidence.metric_no not in range(1, len(item["metrics"]) + 1):
            evidence.metric_no = None  # 例如补查时清单变短了，模型还在用原来的编号
        block = materials[evidence.source - 1]
        match = verify(evidence, block)
        if match is not None and evidence.row_label and item["report_lines"]:
            # 对应着哪个指标的，行名要是那个指标；另外补充的，行名要和它自己写的指标名一致
            no_ = evidence.metric_no
            named = no_ and not item.get("own_names")
            wanted = item["metrics"][no_ - 1] if named else evidence.metric
            if not _is_line_of(wanted, evidence.row_label):
                match = None
        if match is None:
            # 不写内容：可能是用户上传的文件，日志不会跟着文件一起删
            log.warning("「%s」第 %s 条证据和原文对不上，丢掉（%s）", item["name"], no,
                        block["block_id"])
            continue
        if not evidence.row_label and not PLAIN_NUMBER.fullmatch(_norm(evidence.value)):
            evidence.value = match  # 文字结论直接用原句：模型概括时可能把“不存在”写成“存在”
        if evidence.unit and not _unit_is_stated(evidence, block, match):
            evidence.unit = None
        before, after = surroundings(block["text"], match) or ("", "")
        position[evidence.id] = len(kept)
        kept.append({
            **evidence.model_dump(include={"metric_no", "subject", "metric", "value", "unit",
                                           "period", "basis"}),
            "doc_id": block["doc_id"], "block_id": block["block_id"], "match": match,
            "before": before, "after": after,
            # 审核时用：是不是财务报表里的一行；是不是扫描页上没认准的
            "report_line": bool(evidence.row_label and item["report_lines"]),
            "from_scan": block["from_scan"],
            "source": corpus.source_of(block["doc_id"], block["block_id"]),
        })
    found = {evidence["metric_no"] for evidence in kept}
    return {
        "evidence": kept,
        "derived": [d for raw in reply.derived if (d := _calculate(raw, kept, position))],
        "missing": [shown(metric) for no, metric in enumerate(item["metrics"], 1)
                    if no not in found],
        "not_usable": _not_usable(reply, materials),
    }


def _not_usable(
    reply: EvidenceReply, materials: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """模型指出的“看起来像、其实不是”的段落。写得不对的那条不要，不影响别的。"""
    kept = []
    for raw in reply.not_usable:
        try:
            wrong = NotUsable.model_validate(raw)
        except ValidationError:
            continue
        if 1 <= wrong.source <= len(materials):
            kept.append({"block_id": materials[wrong.source - 1]["block_id"],
                         "reason": wrong.reason})
    return kept


def _calculate(
    raw: dict[str, Any], kept: list[dict[str, Any]], position: dict[str, int]
) -> dict[str, Any] | None:
    """按算式算出结果。用到的证据被丢掉了、单位不一样、算式不对，都不要这个结果。"""
    try:
        derived = Derived.model_validate(raw)
        inputs = {id_: kept[position[id_]] for id_ in EVIDENCE_ID.findall(derived.expression)}
        units = {"%" if e["value"].endswith("%") else e["unit"] for e in inputs.values()}
        if len(units) != 1:
            return None
        values = {id_: _norm(e["value"]).rstrip("%") for id_, e in inputs.items()}
        computed = compute(derived.expression, values, 2)
        unit = _result_unit(computed["expression_normalized"], units.pop(), derived.unit)
    except (ValidationError, KeyError, SyntaxError, ValueError, ArithmeticError):
        return None
    return {
        "metric": derived.metric, "result": f"{Decimal(computed['result']):,}", "unit": unit,
        # 给人看的算式：E1 - E3 写成 32.72 - 31.34
        "formula": EVIDENCE_ID.sub(lambda m: values[m.group(0)], derived.expression),
        "inputs": [position[id_] for id_ in inputs],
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


def extract(
    llm: ChatModel, corpus: Corpus, item: dict[str, Any], episode: dict[str, Any], items: int
) -> dict[str, Any]:
    """整理一项的证据。items：一共几项，用来平分写作预算。

    没整理成时带上 violation：读到了、但没整理出来，不能说成“文件里没有”。
    """
    share = min(MATERIAL_TOKENS_PER_ITEM, MATERIAL_TOKENS // (2 * items))
    materials = materials_of(episode, corpus, share)
    nothing = {"evidence": [], "derived": [], "missing": [shown(m) for m in item["metrics"]],
               "not_usable": []}
    if not materials:
        return nothing
    try:
        reply = ask_json(llm, separate("evidence", _render(item, materials, corpus)), MAX_TOKENS,
                         EvidenceReply)
    except OutOfBudget as exc:
        return {**nothing, "violation": exc.error_code}
    if reply is None:
        return {**nothing, "violation": "evidence_not_sorted"}
    return check_reply(reply, item, materials, corpus)
