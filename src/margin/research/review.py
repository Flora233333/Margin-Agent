"""审核初稿：程序逐句核对数字，审核模型查说法，有问题的打回给主模型逐条处理（计划第 6 节）。

一轮是这样：
    review    把初稿拆成一句一句，程序先查（数字在不在这句自己引用的证据里），再请审核模型查
              （主体、指标、期间说没说错，有没有说过头、漏掉要紧的）
    answer    主模型对每条意见选一种处理：改写这句、删掉这句、要求补查、反驳
处理完再审一轮，因为改过的句子可能又有新问题。最多打回两次，还没谈拢的交给用户（待人工确认）。

审核模型有自己的对话，看不到主模型的，免得被它带着走。几轮审核是同一个对话：
第 1 轮给全部证据和初稿，后面只给改了哪几句、哪几条意见不同意、补查到了什么。
主模型也在自己的对话里处理意见，证据和初稿前面都有。

第几句一直按最初的初稿算：一句改成两句仍是原来的编号，删掉的编号不再用。所以初稿本身不改，
只记下每条意见是怎么处理的（handled），现在的稿子由 current_sentences / current_text 合出来。
主模型被告知“意见可能有错”：不说的话它容易全部照改，把对的也改错。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from collections.abc import Iterator
from decimal import Decimal
from itertools import combinations, permutations
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..budget import OutOfBudget
from ..compose import CITE, MONEY_PLACES, NUMBER, plain_dates, plain_number
from ..harness.answers import round_half_up
from ..llm import ChatModel, is_retryable_for_attempt
from .evidence import ADJUSTED
from .skill import RULES, Message, ask_json, next_request
from .write import evidence_text

log = logging.getLogger(__name__)

MAX_TOKENS = 16_000  # 思考 + 意见，或者改写后的句子；10,000 时真跑有一份两遍都用完，那一轮等于没审
MAX_SEND_BACK = 2  # 最多打回几次

# 一句话到句号为止，后面紧跟的引用编号也算这一句的
SENTENCE = re.compile(r"[^。！？\n]*[。！？](?:\[\d+\])*|[^。！？\n]+")
SENTENCE_END = re.compile(r"[。！？](?:\[\d+\])*$")
CITE_GROUP = re.compile(r"(?:\[\d+\])+")
YEAR = re.compile(r"(?<!\d)20\d\d(?!\d)")
# 说期间的数字不是要核对的金额：2025 年 1-9 月、2024 年 12 月 31 日、9 月末、共 5 个月
PERIOD_WORDS = re.compile(
    r"20\d\d\s*[-—–~至]\s*20\d\d\s*年|20\d\d\s*年(?:\s*\d{1,2}\s*[-—–~至]\s*\d{1,2}\s*月|\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?"
    r"|\d{1,2}\s*[-—–~至]\s*\d{1,2}\s*月|\d{1,2}\s*个?月(?:\s*\d{1,2}\s*日)?")
# 原文是 -120，写成“净流出 120”“亏损 120”没有错。只看紧挨着这个数的几个字：
# 同一句里说另一个指标的“下降”不算；也不能认单独一个“负”字，“资产负债率”里就有
NEGATIVE_WORDS = re.compile(
    r"(?:流出|亏损|减少|下降|降低|降幅|回落|低于)[^，；、\d]{0,8}"
    r"(?:[\d,.]+[^，；\d]{0,8}[、和及]\s*)*$")  # “净流出分别为 1.2 亿元、3.4 亿元”
POSITIVE_WORDS = re.compile("收益|盈利|流入")  # “由亏损转为收益 120”说的是收益
PARENTHESES = re.compile(r"[（(][^()（）]*[)）]")
PARTS_OF_YEAR = (("上半年|半年度?", "1-6月"), ("前三季度", "1-9月"), ("第?一季度", "1-3月"))

POINTS = "个百分点"  # 两个百分比相减得到的是百分点，和“增长百分之几”不是一回事

Number = tuple[Decimal, str]  # 数值和单位


class ModelIssue(BaseModel):
    """审核模型的一条意见。"""

    sentence: int  # 第几句；漏了内容时，写应该补在哪一句
    problem: str = Field(min_length=1)
    basis: list[int] = []  # 依据哪几条证据


class ReviewReply(BaseModel):
    issues: list[ModelIssue]


class Handling(BaseModel):
    """主模型对一条意见的处理。"""

    issue: int  # 第几条意见
    action: Literal["rewrite", "delete", "search", "rebut"]
    text: str | None = None  # rewrite：改好的句子
    question: str | None = None  # search：要补查什么
    reason: str = ""  # 为什么这样处理；反驳时写依据


class AnswerReply(BaseModel):
    replies: list[Handling]


# ---------------------------------------------------------------- 拆句子、换句子


def split_sentences(text: str) -> list[dict[str, Any]]:
    """初稿拆成一句一句：{no, section（在哪一节）, text}。标题不算句子，编号从 1 开始。"""
    sentences: list[dict[str, Any]] = []
    section = ""
    for line in text.split("\n"):
        if line.startswith("## "):
            section = line.removeprefix("## ").strip()
            continue
        for match in SENTENCE.finditer(line):
            if match.group().strip():
                sentences.append({"no": len(sentences) + 1, "section": section,
                                  "text": match.group().strip()})
    return sentences


def replace_sentences(text: str, new: dict[int, str]) -> str:
    """把第几句换成新写的，空的就是删掉，其他的一个字不动。"""
    count = 0

    def swap(match: re.Match[str]) -> str:
        nonlocal count
        if not match.group().strip():
            return match.group()
        count += 1
        return new.get(count, match.group())

    lines = [line if line.startswith("## ") else SENTENCE.sub(swap, line)
             for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()  # 整段删掉时会多出空行


def _changes(handled: list[dict[str, Any]]) -> dict[int, str]:
    """改过的句子现在是什么样，删掉的是空的。同一句改过几次，以最后一次为准。"""
    return {r["sentence"]: r["new_text"] if r["action"] == "rewrite" else ""
            for r in handled if r["action"] in ("rewrite", "delete")}


def current_text(draft: str, handled: list[dict[str, Any]]) -> str:
    return replace_sentences(draft, _changes(handled))


def current_sentences(draft: str, handled: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """现在的每一句，编号是最初的。改成了两句的，text 里就是两句。"""
    changes = _changes(handled)
    return [{**s, "text": text} for s in split_sentences(draft)
            if (text := changes.get(s["no"], s["text"]))]


# ---------------------------------------------------------------- 程序核对


def _claims(text: str) -> Iterator[tuple[Number, bool]]:
    """文字里的数字和单位，说期间的不算；外加它前面有没有写“亏损”“净流出”这类词。"""
    text = PERIOD_WORDS.sub(" ", plain_dates(CITE.sub(" ", text)))
    for match in NUMBER.finditer(text):
        unit = (match[2] or "").replace("％", "%")
        if re.match(r"\s*个?百分点", text[match.end():]):
            unit = POINTS
        negative = NEGATIVE_WORDS.search(text[:match.start()])
        yield ((Decimal(plain_number(match[1])), unit),
               negative is not None and not POSITIVE_WORDS.search(negative[0]))


def _numbers(text: str) -> list[Number]:
    return [number for number, _ in _claims(text)]


def _same(claim: Number, source: Number, negated: bool = False) -> bool:
    """初稿里的数和证据里的是不是同一个。金额可以换算单位，按初稿保留的位数四舍五入再比。

    单位要一样，没写单位也算一种：原文的“10 项处罚”不能给“罚款 10 亿元”作证。
    """
    (value, unit), (true, true_unit) = claim, source
    if unit in MONEY_PLACES and true_unit in MONEY_PLACES:
        true = true.scaleb(MONEY_PLACES[true_unit] - MONEY_PLACES[unit])
    elif unit != true_unit:
        return False
    true = round_half_up(true, max(0, -value.as_tuple().exponent))
    return value == true or (negated and value == -true)


def _computed(numbers: list[Number]) -> list[Number]:
    """这几个数两两之间的差、和、增长率。初稿自己算的数，算得对就行。"""
    # 金额先都换成元；同一个数出现两次（例如查到两遍）只算一个，不然会凭空加出两倍
    facts = dict.fromkeys(
        (value.scaleb(MONEY_PLACES[unit]).normalize(), "元") if unit in MONEY_PLACES
        else (value.normalize(), unit) for value, unit in numbers)
    results = []
    for (a, unit), (b, other) in permutations(facts, 2):
        if unit == other:
            results += [(a - b, POINTS if unit == "%" else unit), (a + b, unit)]
            if b:
                results.append(((a - b) / abs(b) * 100, "%"))
    return results


def _evidence_numbers(entry: dict[str, Any]) -> list[Number]:
    """一条证据里的数。表格的一行还有别的期间，只认挑出来的那一格；正文认整句。"""
    # 表格的单位常写在行名里：“资产负债率（%）”
    unit = entry["unit"] or ("%" if "%" in entry["metric"] else "")
    source = f"{entry['value']}{unit}"
    if not entry["match"].startswith("|"):
        source += f" {entry['match']}"
    return _numbers(source)


def _derived_numbers(derived: dict[str, Any]) -> list[Number]:
    """程序按模型写的算式算出来的数。两个百分比的差，模型有时写“%”、有时写“个百分点”，都认。"""
    numbers = _numbers(f"{derived['result']}{derived['unit']}")
    return numbers + [(value, POINTS) for value, unit in numbers if unit == "%"]


def _segments(text: str) -> Iterator[tuple[str, list[int]]]:
    """按引用把一句话分成几截：（这一截的文字，它引用的编号）。最后一截没有引用，编号是空的。"""
    start = 0
    for group in CITE_GROUP.finditer(text):
        yield text[start:group.start()], [int(no) for no in CITE.findall(group.group())]
        start = group.end()
    yield text[start:], []


def check_numbers(
    sentences: list[dict[str, Any]], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """每句话里的数字，只和它自己引用的证据核对。返回对不上的，一句最多一条意见。

    “营业收入 80 亿元[1]”，而 80 其实在 [2] 里，也算错：用户点 [1] 会看不到这个数。
    一个编号改成了两句的，拆开核对：前一句没写引用，不能拿后一句的引用作证。
    """
    by_no: dict[int, list[Number]] = {}
    opposite: dict[int, list[tuple[Number, str]]] = {}  # 负的“亏损”这类，和它实际的意思
    derived: list[tuple[set[int], Number]] = []
    years: set[str] = set()
    for item in items:
        for entry in item["evidence"]:
            numbers = _evidence_numbers(entry)
            by_no.setdefault(entry["no"], []).extend(numbers)
            if entry["opposite"]:  # 只说挑出来的那个数：同一句里还可能有负的净利润，那是真亏
                [(value, _)] = _numbers(entry["value"])
                opposite.setdefault(entry["no"], []).extend(
                    (number, entry["opposite"]) for number in numbers if number[0] == value)
            years |= set(YEAR.findall(f"{entry['period']} {entry['match']}"))
        years |= set(YEAR.findall(" ".join(item["missing"])))  # “所选文件中未找到 2021 年度的……”
        derived += [(set(d["uses"]), number) for d in item["derived"]
                    for number in _derived_numbers(d)]

    issues = []
    for no, text in [(s["no"], part["text"]) for s in sentences
                     for part in split_sentences(s["text"])]:
        cited = {int(no) for no in CITE.findall(text)}
        whole = [number for c in cited for number in by_no.get(c, [])]
        computed = _computed(whole) + [number for uses, number in derived if uses <= cited]
        wrong, reversed_ = [], []
        for piece, nos in _segments(text):
            sources = [number for c in nos for number in by_no.get(c, [])] if nos else whole
            turned = [pair for c in (nos or sorted(cited)) for pair in opposite.get(c, [])]
            for number, negated in _claims(piece):
                shown = f"{number[0]:,}{number[1]}"
                meaning = next((word for source, word in turned
                                if _same((-number[0], number[1]), source)), None)
                if meaning is not None:  # 去掉负号写的：说成收益才对，说成亏损就反了
                    if negated:
                        reversed_.append(f"{shown} 在原文里是负数，实际是{meaning}，方向写反了")
                elif not any(_same(number, s, negated) for s in [*sources, *computed]):
                    wrong.append(shown)
        unknown = [f"{year} 年" for year in YEAR.findall(text) if year not in years]
        if reversed_:
            problem = "；".join(reversed_)
        elif wrong:
            problem = "、".join(wrong) + (" 在它引用的证据里找不到，算也算不出来" if cited
                                       else " 没有写引用")
        elif unknown:
            problem = f"证据里没有 {'、'.join(unknown)} 的内容"
        else:
            continue
        issues.append({"by": "program", "sentence": no, "problem": problem,
                       "basis": sorted(cited)})
    return issues


# ---------------------------------------------------------------- 审核模型和主模型


def _numbered(sentences: list[dict[str, Any]]) -> str:
    lines, section = [], None
    for sentence in sentences:
        if sentence["section"] != section:
            section = sentence["section"]
            lines.append(f"## {section or '开头'}")
        lines.append(f"第 {sentence['no']} 句：{sentence['text']}")
    return "\n".join(lines)


def first_request(
    company: str, sentences: list[dict[str, Any]], items: list[dict[str, Any]],
    rebuttals: list[dict[str, Any]],
) -> list[Message]:
    """审核对话的开头：全部证据和现在的稿子。

    前面的审核都没给出结果时，对话还是空的，也从这里开始；这时可能已经有反驳过的意见（程序核对的）。
    """
    content = (f"公司：{company}\n\n全部证据：\n\n{evidence_text(items)}\n\n\n"
               f"要审核的初稿：\n\n{_numbered(sentences)}")
    if rebuttals:
        content += "\n\n\n前面提过的意见，写初稿的人不同意的：\n" + "\n".join(
            _described(r) for r in rebuttals)
    return [{"role": "system", "content": RULES}, next_request("review", content)]


def again_request(news: list[dict[str, Any]], new_evidence: str) -> Message:
    """再审一轮时接着说的一句：上次审完以后，每条意见是怎么处理的，补查到了什么。"""
    handled = "\n".join(_described(r) for r in news) or "（都还没有处理）"
    content = f"上一轮的意见是这样处理的：\n{handled}"
    if new_evidence:
        content += f"\n\n\n补查的结果：\n\n{new_evidence}"
    return next_request("review_again", content)


def _described(r: dict[str, Any]) -> str:
    no = r["sentence"]
    if r["action"] == "rebut":
        return (f"- 第 {no} 句的意见不同意，保留现在的写法：“{r['text']}”\n"
                f"  意见：{r['problem']}\n  不同意的理由：{r['reason']}")
    done = f"改成：“{r['new_text']}”" if r["action"] == "rewrite" else "整句删掉了"
    return f"- 第 {no} 句{done}\n  理由：{r['reason']}"


def news_of(handled: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """审核模型还没看过的处理里，要告诉它的：每句最后改成了什么，和还等着它判断的反驳。

    中间有一轮没审成时，同一句可能处理过两次：先改写、后来又反驳的，两件都要说；
    先反驳、后来又改了的，反驳就不用再判断；反驳了两条不同意见的，两条都要判断。
    """
    changed: dict[int, dict[str, Any]] = {}
    rebutted: dict[int, list[dict[str, Any]]] = {}
    for r in handled:
        if r["action"] == "rebut":
            rebutted.setdefault(r["sentence"], []).append(r)
        else:
            changed[r["sentence"]] = r
            rebutted.pop(r["sentence"], None)
    return [*changed.values(), *(r for rs in rebutted.values() for r in rs)]


def review(
    llm: ChatModel, messages: list[Message], sentences: list[dict[str, Any]],
    items: list[dict[str, Any]], rebuttals: list[dict[str, Any]],
    unhandled: list[dict[str, Any]],
) -> dict[str, Any]:
    """审一轮。messages：审核的对话，最后一条是这一轮的要求。

    返回 {issues, sentences, failed}；同一句的几条意见合成一条。
    rebuttals：上次审完以后主模型不同意的意见，正在等审核模型重新判断。它仍然认为有错的，
    把主模型的理由也附上；这一轮没审成的，留着下一轮再判断，不退给主模型。
    unhandled：主模型没有处理的意见。这次没人再提，也不能算通过，接着要它处理；
    同一句又有了新意见的，合在一起，不能只留新的。
    failed：审核模型没有给出能用的结果（包括连不上），只有程序核对的意见，初稿照样交付。
    """
    found = check_numbers(sentences, items)
    by_no = {sentence["no"]: sentence for sentence in sentences}
    try:
        reply = ask_json(llm, messages, MAX_TOKENS, ReviewReply)
    except OutOfBudget:
        reply = None
    except Exception as exc:
        if not is_retryable_for_attempt(exc):  # 用户停止、失去执行权、配置错误，照常往外抛
            raise
        log.warning("审核模型连不上，这一轮只核对数字：%s", exc)
        reply = None
    found = [*unhandled, *found]
    if reply is not None:
        found += [{"by": "model", **issue.model_dump()} for issue in reply.issues
                  if issue.sentence in by_no]
    merged: dict[int, dict[str, Any]] = {}
    for issue in found:
        no = issue["sentence"]
        same = merged.get(no)
        if same is None:
            merged[no] = {**issue, "section": by_no[no]["section"], "text": by_no[no]["text"]}
        else:
            if issue["problem"] not in same["problem"].split("；"):  # 程序每一轮都会报同样的问题
                same["problem"] += f"；{issue['problem']}"
            same["basis"] = sorted({*same["basis"], *issue["basis"]})
    for r in rebuttals:  # 到最后也没谈拢的话，请用户确认时两边的说法都要有
        if issue := merged.get(r["sentence"]):
            # 同一句可能又有了别的问题，写明这个理由回应的是哪一条
            about = "" if r["problem"] == issue["problem"] else f"（回应的是“{r['problem']}”）"
            issue["answer"] = r["reason"] + about
    return {"issues": [merged[no] for no in sorted(merged)], "sentences": len(sentences),
            "failed": reply is None}


def review_reply(issues: list[dict[str, Any]]) -> Message:
    """这一轮的意见，作为审核模型说过的话接在它的对话里。

    里面也有程序核对出来的。不存它的原话：换 Worker 接着跑时只有步骤表里合并过的意见，
    这样两种情况拼出来的对话一样。
    """
    found = [{key: issue[key] for key in ("sentence", "problem", "basis")} for issue in issues]
    return {"role": "assistant", "content": json.dumps({"issues": found}, ensure_ascii=False)}


def answer_request(
    issues: list[dict[str, Any]], new_evidence: str, *, can_search: bool
) -> Message:
    """接在主模型对话后面的一句：审核意见，和刚补查到的内容。证据和初稿它前面都看过，不再给一遍。"""
    asked = "\n".join(
        f"意见 {no}（{'程序核对' if issue['by'] == 'program' else '审核模型'}）："
        f"{issue['section'] or '开头'}，第 {issue['sentence']} 句“{issue['text']}”\n"
        f"  问题：{issue['problem']}"
        + (f"\n  依据：{''.join(f'[{n}]' for n in issue['basis'])}" if issue["basis"] else "")
        for no, issue in enumerate(issues, 1))
    found = f"补查的结果：\n\n{new_evidence}\n\n\n" if new_evidence else ""
    note = "" if can_search else "\n\n这一次不能再补查了，action 不能选 search。"
    return next_request("answer", f"{found}审核意见：\n{asked}{note}")


def answer(
    llm: ChatModel, messages: list[Message], count: int, *, can_search: bool
) -> list[dict[str, Any]]:
    """请主模型逐条处理意见。返回和 count 条意见一一对应的处理；没处理的 action 是 none。"""
    try:
        reply = ask_json(llm, messages, MAX_TOKENS, AnswerReply)
    except OutOfBudget:
        reply = None
    given = {handling.issue: handling for handling in reply.replies} if reply else {}
    return [_usable(given.get(no), can_search) for no in range(1, count + 1)]


def _usable(handling: Handling | None, can_search: bool) -> dict[str, Any]:
    """缺了要紧内容的处理当成没处理：这句话保持原样，下一轮还会被指出来。"""
    if (handling is None
            or (handling.action == "rewrite" and not handling.text)
            or (handling.action == "search" and not (can_search and handling.question))):
        return {"action": "none", "reason": handling.reason if handling else ""}
    done = handling.model_dump(include={"action", "text", "question", "reason"})
    if handling.action == "rewrite":  # 只能是句子，不能带换行和标题，否则会多出一节
        text = re.sub(r"\s*\n\s*(?:#+ *)?", "", done["text"].strip())
        # 少了句号，会和后面一句连成一句
        done["text"] = text if SENTENCE_END.search(text) else f"{text}。"
    return done


# ---------------------------------------------------------------- 待人工确认


def to_confirm(
    text: str, items: list[dict[str, Any]], unsettled: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """只有三种情况请用户自己核对：原文有两个不同的数、数字来自看不清的扫描页、两轮还没谈拢。

    没查到、没有依据的不算：前者写“未找到”，后者这句话已经删掉或改掉了。
    """
    entries = [e for item in items for e in item["evidence"]]
    found = [{"kind": "conflict", "problem": f"原文里有两个不同的数：{_name(a)}，{_name(b)}",
              "basis": [a["no"], b["no"]]}
             for a, b in _conflicts(entries)]
    used = {int(no) for no in CITE.findall(text)}
    scans = {e["no"]: e for e in entries
             if e["from_scan"] and e["no"] in used and _numbers(e["value"])}
    found += [{"kind": "scan", "basis": [no],
               "problem": f"{_name(e)}来自扫描页，可能认错，请看原页"} for no, e in scans.items()]
    found += [{"kind": "dispute", "text": issue["text"], "problem": issue["problem"],
               "answer": issue.get("answer", ""), "basis": issue["basis"]} for issue in unsettled]
    return found


def _conflicts(entries: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """同一主体、指标、期间、口径，换算单位后还是两个数。只看财务报表里的数，免得误报。"""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for e in entries:
        if e["report_line"] and len(_numbers(f"{e['value']}{e['unit'] or ''}")) == 1:
            # “（扣除代理款）”这类说明了口径的括号要留着，去掉就成了另一个指标
            metric = e["metric"] if ADJUSTED.search(e["metric"]) \
                else PARENTHESES.sub("", e["metric"])
            key = (e["subject"], metric, _period(e["period"]), e["basis"])
            groups.setdefault(key, []).append(e)
    pairs = []
    for group in groups.values():
        for a, b in combinations(group, 2):
            [x], [y] = (_numbers(f"{e['value']}{e['unit'] or ''}") for e in (a, b))
            if not _same(x, y) and not _same(y, x):  # 一处写得粗、一处写得细，不算两个数
                pairs.append((a, b))
                break  # 同一个指标报一次就够
    return pairs


def _period(text: str) -> tuple[int, ...]:
    """把期间的不同写法对齐：2024 年末 = 2024-12-31，9 月末 = 9 月 30 日，上半年 = 1-6 月。"""
    for words, months in PARTS_OF_YEAR:
        text = re.sub(words, months, text)
    digits = tuple(int(d) for d in re.findall(r"\d+", text))
    if "末" in text and len(digits) == 1:
        return (*digits, 12, 31)
    if "末" in text and len(digits) == 2:
        return (*digits, calendar.monthrange(*digits)[1])
    return digits


def _name(e: dict[str, Any]) -> str:
    """{metric}（{period}）{value} {unit}[{no}]，给用户看的一条证据。"""
    return f"{e['metric']}（{e['period']}）{e['value']} {e['unit'] or ''}[{e['no']}]"
