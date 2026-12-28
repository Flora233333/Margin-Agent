"""子 Agent 查资料用的工具。和普通问答共用搜索、阅读，交卷的方式不同：

    search_docs / search_in_document / read_section / find_in_block   搜索和阅读（harness/tools）
    save_evidence      找到一条存一条，程序当场和原文核对，对不上的退回那一条
    save_calculation   用存下的证据写算式，结果由程序算
    write_note         读得太多时压缩上下文，存下的证据不受影响
    finish             每个要找的内容都有着落了，结束

存下的证据在 EpisodeState 里，跟着断点走；不管最后怎么停下的，已经存的都算数。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from ..harness.state import EpisodeState
from ..harness.tools.actions import write_note
from ..harness.tools.args import (
    Args,
    FindInBlockArgs,
    Id,
    ReadSectionArgs,
    SearchDocsArgs,
    SearchInDocumentArgs,
    WriteNoteArgs,
)
from ..harness.tools.base import ToolContext, ToolError, ToolFn, ToolRegistry
from ..harness.tools.reading import find_in_block, read_section
from ..harness.tools.search import search_docs, search_in_document
from ..retrieval import Corpus, HybridRetriever
from .evidence import Evidence, Rejected, calculate, check, found_metrics, shown


class ReadArgs(Args):
    doc_id: Id
    block_id: Id
    row_offset: int = Field(default=0, ge=0, description="从第几行读起，接着读长段时用")


class SaveEvidenceArgs(Args):
    # 先按普通字典收下、再逐条检查：一条写得不对，不连累其他的。发给模型的说明用下面那个
    evidence: list[dict[str, Any]] = Field(min_length=1)


class SaveEvidenceSchema(Args):
    evidence: list[Evidence]


class SaveCalculationArgs(Args):
    metric: str = Field(description="算的是什么，例如：2025 年 6 月末资产负债率比 2024 年末上升")
    metric_no: int | None = Field(
        description="算出来的就是“要找的内容”里的第几个，写编号；不在其中的写 null")
    expression: str = Field(description="用证据编号写的算式，例如 (E1 - E2) / E2 * 100")
    unit: str = Field(description="结果的单位，例如 %、个百分点、万元、倍")


class NotFound(Args):
    metric_no: int = Field(description="要找的内容里的第几个")
    reason: str = Field(max_length=300, description="查过哪里、为什么认为没有披露")


class FinishArgs(Args):
    not_found: list[NotFound] = Field(description="文件里确实没有的；都找到了给空数组")


def _any_block(tool: ToolFn) -> ToolFn:
    """选中的文件里哪一段都可以读，不用先搜到：表格的解释常常就在后面一段。"""
    def located(ctx: ToolContext, args: Any) -> dict[str, Any]:
        if args.doc_id not in ctx.state.searched_doc_ids \
                or ctx.corpus.block(args.doc_id, args.block_id) is None:
            raise ToolError("block_not_found", f"{args.doc_id}/{args.block_id}",
                            "没有这一段，看搜索结果里的 doc_id 和 block_id")
        ctx.state.located_pairs.add((args.doc_id, args.block_id))
        return tool(ctx, args)

    return located


def _read(ctx: ToolContext, args: ReadArgs) -> dict[str, Any]:
    return read_section(ctx, ReadSectionArgs(**args.model_dump(), max_chars=6000))


def _undecided(state: EpisodeState, declared: set[int]) -> list[str]:
    """还没有着落的：没有查到，也没有说明是文件里没有。"""
    found = found_metrics(state.evidence, state.derived)
    return [f"{no}. {metric}" for no, metric in enumerate(state.task["metrics"], 1)
            if no not in found | declared]


def save_evidence(ctx: ToolContext, args: SaveEvidenceArgs) -> dict[str, Any]:
    """逐条核对，对的存下、给编号，错的退回并写明原因。

    提交一条就占一个编号，退回的也占：模型常在同一轮里接着用猜的编号写算式，后面的编号要是
    往前移了，算式照样算得出来，用的却是别的数。
    """
    state = ctx.state
    saved, rejected = [], []
    for index, raw in enumerate(args.evidence, 1):
        state.evidence_no += 1
        new_id = f"E{state.evidence_no}"
        refused = {"index": index, "id": f"{new_id} 作废"}
        try:
            evidence = Evidence.model_validate(raw)
            if (evidence.doc_id, evidence.block_id) not in state.visible_texts:
                raise Rejected("这一段还没有读过，先用 read_section 读，再照着原文写")
            block = ctx.corpus.by_id[evidence.block_id]
            entry = check(evidence, state.task, block, ctx.corpus)
        except ValidationError as exc:
            fields = "；".join(f"{'.'.join(map(str, e['loc']))}：{e['msg']}" for e in exc.errors())
            rejected.append({**refused, "reason": f"格式不对：{fields}"})
            continue
        except Rejected as exc:
            rejected.append({**refused, "reason": str(exc)})
            continue
        # 同一格、同一句存过了就用原来的编号：可能是忘了存过，也可能是来补上“对应第几个”、改对单位
        same = next((e for e in state.evidence
                     if all(e[k] == entry[k] for k in ("match", "block_id", "value", "period"))
                     and (None in (e["metric_no"], entry["metric_no"])
                          or e["metric_no"] == entry["metric_no"])), None)
        if same is None:
            same = {"id": new_id, **entry}
            state.evidence.append(same)
        for key in ("metric_no", "unit"):
            if same[key] is None:
                same[key] = entry[key]
        report = {key: same[key]
                  for key in ("id", "metric_no", "metric", "period", "value", "unit")}
        if evidence.unit and same["unit"] is None:
            report["notice"] = f"原文没有写单位“{evidence.unit}”，已经去掉"
        if same["opposite"]:
            report["notice"] = f"负数，实际是{same['opposite']}"
        saved.append(report)
    return {"saved": saved, "rejected": rejected, "still_needed": _undecided(state, set())}


def save_calculation(ctx: ToolContext, args: SaveCalculationArgs) -> dict[str, Any]:
    state = ctx.state
    try:
        result = calculate(args.metric, args.expression, args.unit, state.evidence)
    except (SyntaxError, ValueError, ArithmeticError) as exc:
        raise ToolError("calculation_invalid", str(exc),
                        "用存下的证据编号改写算式；单位写算式得出来的那个") from exc
    in_list = args.metric_no in range(1, len(state.task["metrics"]) + 1)
    result["metric_no"] = args.metric_no if in_list else None
    if result not in state.derived:
        state.derived.append(result)
    return {key: result[key] for key in ("metric_no", "metric", "formula", "result", "unit")}


def finish(ctx: ToolContext, args: FinishArgs) -> dict[str, Any]:
    """每个要找的内容要么查到了、要么说明没有，才能结束。

    漏掉的要点名退回：不然存证据时被退回的那一条，会悄悄变成“文件里没有”。
    """
    state = ctx.state
    left = _undecided(state, {n.metric_no for n in args.not_found})
    if left:
        raise ToolError("undecided", left,
                        "这几个还没有着落：找到了的用 save_evidence 存下，要算的用 "
                        "save_calculation，metric_no 写这个编号；"
                        "确实没有的写进 not_found 并说明查过哪里")
    metrics = state.task["metrics"]
    found = found_metrics(state.evidence, state.derived)
    state.not_found = [{"metric": shown(metrics[n.metric_no - 1]), "reason": n.reason}
                       for n in args.not_found
                       if 1 <= n.metric_no <= len(metrics) and n.metric_no not in found]
    state.terminal = "finish"
    return {"evidence": len(state.evidence), "not_found": state.not_found}


# 工具名 -> (给模型看的说明, 实现函数, 参数模型, 发给模型的参数说明用哪个模型)
_TOOLS: dict[str, tuple[str, Callable[..., dict[str, Any]], type[BaseModel], type[BaseModel]]] = {
    "search_docs": (
        "在能查的几份文件里一起搜，关键词和意思都能匹配，每份返回最相关的一段。",
        search_docs, SearchDocsArgs, SearchDocsArgs),
    "search_in_document": (
        "在一份文件里按关键词搜，返回最相关的几段和预览。query 写一个问法，"
        "或者 queries 一次给 2 到 4 个不同的问法，二选一。",
        search_in_document, SearchInDocumentArgs, SearchInDocumentArgs),
    "read_section": (
        "读一段原文。编号相邻的段落在原文里也相邻，可以直接读前一段、后一段。",
        _any_block(_read), ReadArgs, ReadArgs),
    "find_in_block": (
        "在很长的一段里找关键词，返回前后的原文。", _any_block(find_in_block), FindInBlockArgs,
        FindInBlockArgs),
    "save_evidence": (
        "存下找到的证据，一次可以存几条。程序逐条和原文核对，对得上的给编号（E1、E2……），"
        "对不上的说明原因，改好再存那一条。", save_evidence, SaveEvidenceArgs, SaveEvidenceSchema),
    "save_calculation": (
        "原文没有直接写、要用几条证据算出来的数（变动、占比、合计）。只写算式，结果由程序算。",
        save_calculation, SaveCalculationArgs, SaveCalculationArgs),
    "write_note": (
        "写下进展并清掉前面的搜索和原文，上下文太长时用。已经存下的证据不受影响。",
        write_note, WriteNoteArgs, WriteNoteArgs),
    "finish": (
        "这一项查完了。每个要找的内容都要有着落：存了证据，或者在 not_found 里说明文件里没有。",
        finish, FinishArgs, FinishArgs),
}
TOOLS = {name: (fn, args) for name, (_, fn, args, _) in _TOOLS.items()}
SCHEMAS = [{"type": "function", "function": {
    "name": name, "description": told, "parameters": schema.model_json_schema()}}
    for name, (told, _, _, schema) in _TOOLS.items()]


def build_item_registry(
    item: dict[str, Any], corpus: Corpus, retriever: HybridRetriever
) -> ToolRegistry:
    """一个子 Agent 的工具。只查得到用户选的文件，所以不用先搜文档就能在里面查。"""
    state = EpisodeState(item, searched=True, searched_doc_ids=set(retriever.doc_rows))
    return ToolRegistry(ToolContext(corpus, retriever, state), TOOLS, SCHEMAS)
