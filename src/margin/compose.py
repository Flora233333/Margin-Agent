"""撰写回答（PLAN §5.8 ③）：Harness 结束后，把“已校验的证据”写成一段带 [n] 的回答。

Harness 交出的只是短答案（例如 1204.63），页面要的是设计稿那样的回答：
一句话结论 + 每个事实后面跟着 [n] 的段落 + 可选的“口径说明”。
由同一个模型写，流式推给前端。有两种写法：
    - 通用大模型接着查资料的对话写（prompts/answer.txt）：读过的原文、前几轮的完整回答都在前面，
      最后只加写作要求、编号好的引用和计算。前缀和上一次请求一样，输入大多能命中缓存；
    - 自训小模型另开一次对话（prompts/compose.txt）：它只训练过查资料、交短答案。输入是
      实验 E2 的“输入 a”：问题、提交结果、引用原文（带前后文）、计算、最新的工作笔记。

模型写完后由代码校验，再写库：
    - 不存在的 [n] 删掉（只留下右侧真有那张卡片的编号）；
    - 回答里的数字要能在问题、引用原文或计算结果里核对到（含常见会计单位换算，
      不把模型自己交的短答案当证据），找不到的记为“未核实数字”，
      存下来、页面上轻提示（不删：可能只是换了写法，例如“二〇二二年”）。
工作笔记是模型自己写的，里面的数字没经过 cite 校验，所以给模型看、但不算出处。

失败（网关报错、超时）不能让这道题失败：返回 {"error": ...}，页面退回“短答案 + 依据列表”。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import redis
from sqlalchemy.exc import OperationalError

from .citations import CitationNumbers
from .harness import Step
from .harness.answers import round_half_up
from .lease import AttemptDeadlineExceeded, LeaseLost
from .llm import ChatModel, LLMCallAborted, describe_error
from .retrieval import Corpus
from .semaphore import SlotWaitCancelled

log = logging.getLogger(__name__)

_PROMPTS = Path(__file__).parent / "prompts"
PROMPT = (_PROMPTS / "compose.txt").read_text(encoding="utf-8")
ANSWER_REQUEST = (_PROMPTS / "answer.txt").read_text(encoding="utf-8")
# 思考 + 300 字以内的回答。原来是 4000，“帮我看看这家公司的风险”这类没有唯一答案的问题
# 想得久，会把它全用在思考上、写不出正文
MAX_TOKENS = 8000
CONTEXT_CHARS = 60  # 引用原文前后各带多少字，让模型知道这个数字是哪一行、哪一列

TABLE_RULE = re.compile(r"\|(\s*:?-+:?\s*\|)+")  # 表格的分隔行，例如 | --- | --- |
CITE = re.compile(r"\[(\d+)\]")
# 提取完整数字（含非数字后的负号，如“-120万元”，同时避免把“2024-12-31”里的“-12”拆成负数）
NUMBER = re.compile(
    r"(?<![\d.])([−–－-]?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(亿元|百万元|万元|千元|元|[%％‰年月日])?"
)
POINTS = re.compile(r"\s*个?百分点")
ISO_DATE = re.compile(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?!\d)")
# 用相对“元”的十进制位数换算，只有明确标注金额单位时才移动小数点。
MONEY_PLACES = {"元": 0, "千元": 3, "万元": 4, "百万元": 6, "亿元": 8}


def citations_of(steps: list[Step], corpus: Corpus) -> list[dict[str, Any]]:
    """通过校验的引用，按 citations.py 的规则编号（和右侧来源卡片是同一套号），带上前后文和章节。

    前后文从整段原文里截，不从模型读过的片段里截：片段可能从表的中间开始，找不到表头。
    章节也要带：合并利润表和母公司利润表的行名、列名完全一样，只有章节标题能区分，
    不告诉模型的话，它会把母公司的数写成合并的。
    """
    numbers = CitationNumbers()
    citations = []
    for step in steps:
        no = numbers.number(step.tool_name, step.result)
        if no is None:
            continue
        data = step.result["data"]
        block = corpus.by_id[data["block_id"]]
        before, after = surroundings(block["text"], data["matched_text"]) or ("", "")
        citations.append({
            "no": no, "doc_id": data["doc_id"], "block_id": data["block_id"],
            "section": " › ".join((block["section_path"] or [])[-2:]),
            "match": data["matched_text"], "before": before, "after": after})
    return citations


def surroundings(text: str, match: str) -> tuple[str, str] | None:
    """引文前后各一小段；引的是表格里的一行时，前面换成表头。这段原文里没有这句引文返回 None。"""
    at = text.find(match)
    if at < 0:
        return None
    end = at + len(match)
    return (_table_head(text, at) or text[max(0, at - CONTEXT_CHARS):at],
            text[end:end + CONTEXT_CHARS])


def _table_head(text: str, at: int) -> str | None:
    """引文是表格里的一行时，前文换成这张表的表头行 + 分隔行（中间隔着的行写成 …）。

    不是表格返回 None。按字数截的前文常常截掉表头：run 94 引的是“| 不良贷款率 | 0.94 | 0.95 | …”，
    前 60 个字只剩“…| 本年末比上年末增减 | 2023年12月31日 |”，看不出哪一列是 2024 年。
    撰写的模型就在思考里反复推列的顺序，4000 个 token 全用在思考上，没写出正文
    （重放 6 次 1 次这样）；带上表头后重放 12 次，思考中位数约 375 token，没有一次写不出来。
    """
    row_start = text.rfind("\n", 0, at) + 1
    if not text.startswith("|", row_start):
        return None
    lines = text[:row_start].split("\n")[:-1]  # 引文所在行之前的各行
    for i in range(len(lines) - 1, 0, -1):
        if TABLE_RULE.fullmatch(lines[i].strip()):
            gap = "…\n" if i < len(lines) - 1 else ""
            return f"{lines[i - 1]}\n{lines[i]}\n{gap}{text[row_start:at]}"
    return None


def computations_of(steps: list[Step]) -> list[str]:
    """成功的计算，每条写成“算式 = 结果”。"""
    rows = []
    for step in steps:
        if step.tool_name not in ("compute", "date_calc") or not step.result["ok"]:
            continue
        args = json.loads(step.arguments)
        data = step.result["data"]
        if step.tool_name == "compute":
            variables = "，".join(f"{k}={v}" for k, v in (args.get("variables") or {}).items())
            expression = f"{args['expression']}（{variables}）" if variables else args["expression"]
            rows.append(f"{expression} = {data['result_exact']}（保留后 {data['result']}）")
        else:
            start = f"{args['base_date']} 起 {args['duration']} {args['unit']}"
            rows.append(f"{start} = {data['date']}")
    return rows


def latest_note(steps: list[Step]) -> str:
    notes = [s.result["data"]["note"] for s in steps
             if s.tool_name == "write_note" and s.result["ok"]]
    return notes[-1] if notes else ""


def _materials(citations: list[dict[str, Any]], computations: list[str]) -> str:
    """编号好的引用和计算结果。"""
    lines = ["引用："]
    for c in citations:
        section = f"（章节：{c['section']}）" if c["section"] else ""
        lines.append(f"[{c['no']}] {c['doc_id']} · {c['block_id']}{section}："
                     f"…{c['before']}【{c['match']}】{c['after']}…")
    if not citations:
        lines.append("（无）")
    return "\n".join([*lines, "", "计算：", *(computations or ["（无）"])])


def render(question: str, final: dict[str, Any], citations: list[dict[str, Any]],
           computations: list[str], note: str) -> str:
    """自训模型另开对话写回答时的输入（和实验 E2 的格式相同）。"""
    if final["name"] == "escalate":
        submitted = f"放弃作答（escalate）：{final['reason_code']}，{final['detail']}"
    else:
        submitted = "、".join(final["submitted"])
    return "\n".join([
        f"问题：{question}", f"提交结果：{submitted}", "", _materials(citations, computations), "",
        f"工作笔记（模型自己写的中间记录，不是证据）：{note or '（无）'}"])


def plain_number(number: str) -> str:
    """去掉千分位，统一负号的写法。"""
    for sign in ("−", "–", "－"):
        number = number.replace(sign, "-")
    return number.replace(",", "").replace("，", "")


def _grounded_numbers(sources: list[str]) -> set[tuple[Decimal, str]]:
    """保留数值和单位的对应关系，防止同一金额随意放大、百分比给金额作证。"""
    values = set()
    for src in sources:
        for raw, unit in NUMBER.findall(src):
            val = Decimal(plain_number(raw))
            unit = unit.replace("％", "%")
            # 流水号可能超过 Decimal 默认的 28 位。局部留出换算及两位小数的空间。
            with localcontext() as ctx:
                ctx.prec = max(ctx.prec, len(raw) + 8 + 2)
                candidates = {unit: val}
                if unit in MONEY_PLACES:
                    for target, places in MONEY_PLACES.items():
                        candidates[target] = val.scaleb(MONEY_PLACES[unit] - places)
                elif not unit and abs(val) <= 1:
                    candidates["%"] = val * 100
                for target, amount in candidates.items():
                    values.add((amount, target))
                    for digits in (0, 1, 2):
                        rounded = round_half_up(amount, digits)
                        if rounded != 0:
                            values.add((rounded, target))
    return values


def plain_dates(text: str) -> str:
    """2024.12.31、2024-12-31 都写成 2024年12月31日。"""
    return ISO_DATE.sub(r"\1年\2月\3日", text)


def drop_invalid(text: str, total: int) -> str:
    """删掉不存在的引用编号：点了没有反应。模型有时把算出来的数标成“[计算]”，也去掉。"""
    invalid = {n for n in CITE.findall(text) if not 1 <= int(n) <= total}
    if invalid:
        log.warning("有不存在的引用编号 %s，已删除", sorted(invalid, key=int))
    text = text.replace("[计算]", "")
    return CITE.sub(lambda m: "" if m.group(1) in invalid else m.group(0), text)


def check(text: str, question: str, final: dict[str, Any], citations: list[dict[str, Any]],
          computations: list[str]) -> dict[str, Any]:
    """校验回答：删掉不存在的 [n]，找出没有出处的数字。返回存库的 {text, citations, unverified}。"""
    del final  # 短答案本身是待解释结论，不作为核验数字出处的客观证据源
    text = drop_invalid(text, len(citations))

    # 出处只认客观材料：问题、引用原文和前后文、确定性计算结果。去掉千分位逗号再按完整数值比对
    sources = [question, *computations]
    for c in citations:
        # 引文可能刚好在数字后结束，紧邻的单位仍属于同一个数值。
        sources.append(c["before"] + c["match"] + c["after"])
    # 表头常写 2024.12.31，回答写“2024 年 12 月 31 日”，都统一成年月日再比。不能只拆成光秃秃的数：
    # 留下一个 31，回答里编出来的“31 亿元”也会当成有出处
    grounded = _grounded_numbers([plain_dates(source) for source in sources])
    unverified = set()
    answer = plain_dates(CITE.sub("", text))
    for match in NUMBER.finditer(answer):
        plain, unit = plain_number(match[1]), match[2] or ""
        value = Decimal(plain)
        if POINTS.match(answer, match.end()):  # 表里的变动一列常写“0.34%”，指的就是 0.34 个百分点
            unit = "%"
        # 表格和计算结果常没有单位，只允许原数值直接核对。
        if (value, unit.replace("％", "%")) not in grounded and (value, "") not in grounded:
            unverified.add(plain)
    return {
        "text": text.strip(),
        "citations": sorted({int(n) for n in CITE.findall(text)}),
        "unverified": sorted(unverified),
    }


def compose(llm: ChatModel, question: str, final: dict[str, Any], steps: list[Step],
            corpus: Corpus, on_text: Callable[[str], None] | None = None,
            dialogue: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
            ) -> dict[str, Any]:
    """写回答。on_text：正文片段一到就回调（worker 用它把片段推给前端逐字显示）。

    dialogue：（到交卷为止的整个对话，工具说明）。传了就接着它写，不传就另开一次对话。
    核对数字时只认这一轮的引用和计算，前面几轮的不算出处：上一轮说的“合并收入 80 亿元”，
    不能给这一轮的“母公司收入 80 亿元”作证。
    """
    citations = citations_of(steps, corpus)
    computations = computations_of(steps)

    def forward(kind: str, text: str) -> None:
        if kind == "content" and on_text is not None:  # 思考片段不推：页面只显示回答正文
            on_text(text)

    try:
        if dialogue is not None:
            messages, schemas = dialogue
            request = {"role": "user", "content":
                       f"{ANSWER_REQUEST}\n{_materials(citations, computations)}"}
            # 工具说明排在对话最前面，少了它前面的缓存全部作废。实测 DeepSeek 收到 none 就会去掉它，
            # 所以先用 auto、靠提示词说明不要再查；还想调用工具的，才用 none 再问一次
            for tool_choice in ("auto", "none"):
                response = llm.chat([*messages, request], schemas, MAX_TOKENS, tool_choice,
                                    on_delta=forward)
                if not response.tool_calls:
                    break
        else:
            content = render(question, final, citations, computations, latest_note(steps))
            response = llm.complete([{"role": "system", "content": PROMPT},
                                     {"role": "user", "content": content}],
                                    MAX_TOKENS, on_delta=forward)
    except (
        LeaseLost,
        AttemptDeadlineExceeded,
        LLMCallAborted,
        SlotWaitCancelled,
        redis.RedisError,
        OperationalError,
    ):
        # 租约已丢或治理 Redis / PG 复核故障必须直达 worker，不能伪装成“没写成回答”把任务标为成功
        raise
    except Exception as exc:  # 外部模型报错或超时：退回短答案，不影响这道题
        log.warning("撰写回答失败：%s", describe_error(exc))
        return {"error": describe_error(exc)}
    reply = response.content or ""
    if not reply.strip() or response.finish_reason == "length":
        # 思考型模型偶尔把 max_tokens 用在思考上，正文是空的，或者写到一半就断了。半截的不如短答案
        log.warning("撰写回答失败：没有写完（正文 %s 字，finish_reason=%s）",
                    len(reply), response.finish_reason)
        return {"error": "unfinished_reply"}
    return check(reply, question, final, citations, computations)
