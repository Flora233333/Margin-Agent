"""深度调研的节点（图在 graph.py）。

    plan → confirm（停下等用户）→ prepare → 每项一个 search_item（最多同时 3 个）→ collect
         → 有缺项的再各派一次 search_item → collect → write

search_item 里面是一张小图：子 Agent 查资料（和普通问答同样的节点），查完马上整理这一项的证据。
子 Agent 用自训的检索模型，提示词、10 个工具、一轮一个工具都和训练时一样；其余几步用主模型。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from operator import add
from typing import Annotated, Any, TypedDict

from langgraph.types import interrupt

from ..graph.build import build_item_graph
from ..graph.nodes import EpisodeNodes
from ..graph.state import EpisodeGraphState
from ..harness import Step
from ..harness.tools import ToolRegistry
from ..llm import ChatModel, LLMResponse, OnDelta, is_retryable_for_attempt, llm_call_scope
from ..retrieval import Corpus, HybridRetriever
from . import plan as planning
from .evidence import extract, shown
from .write import number_citations, summarize, write_draft

ASK_AGAIN = 4  # 补查时一次最多问几个指标（finalize 最多交 4 个答案）


class ResearchState(TypedDict, total=False):
    """一次深度调研的进度。用户确认的内容不在这里，在 runs 表。"""

    corpus: str  # 语料的标识，和普通问答的 corpus 一样用来发现文档换过版本
    company: str
    items: list[dict[str, Any]]  # 每一项的编号、名字、问题、应该找到的指标
    # 每查完一项（或补查完一项）追加一条。几个子 Agent 同时写，所以用“追加”，不能整体覆盖
    results: Annotated[list[dict[str, Any]], add]
    final: dict[str, Any]
    written: dict[str, Any]


class SearchJob(TypedDict):
    """派给一个子 Agent 的活。"""

    item: dict[str, Any]
    items: int  # 一共几项
    round: int  # 0 第一次查，1 补查
    first_step: int  # 步骤从几号开始记：补查接着排，不能盖掉第一次的


class SubAgentModel:
    """子 Agent 的模型：先用辅助模型（自训的检索模型），它连不上就改用主模型，这次执行里不再换回来。

    改用主模型后规则不变，仍是一轮一个工具（提示词是按这个写的），多给的调用去掉。
    """

    def __init__(self, sub: ChatModel | None, main: ChatModel) -> None:
        self.sub = sub
        self.main = main

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int,
             tool_choice: str, on_delta: OnDelta | None = None) -> LLMResponse:
        if self.sub is not None:
            try:
                return self.sub.chat(messages, tools, max_tokens, tool_choice, on_delta)
            except Exception as exc:
                if not is_retryable_for_attempt(exc):
                    raise
                self.sub = None
        response = self.main.chat(messages, tools, max_tokens, tool_choice, on_delta)
        response.tool_calls = response.tool_calls[:1]
        return response


@dataclass
class ResearchNodes:
    """属性是执行时要用的东西，进度全部在图的状态里（和 EpisodeNodes 一样）。"""

    question: str
    main_llm: ChatModel
    sub_llm: ChatModel
    corpus: Corpus
    retriever: HybridRetriever  # 确认以后只查得到用户选的文档
    make_registry: Callable[[dict[str, Any]], ToolRegistry]  # 给一个子 Agent 建一套自己的工具
    harness_version: str  # 子 Agent 用哪版提示词
    read_checklist: Callable[[], dict[str, Any] | None]  # 读 runs.checklist
    propose: Callable[[dict[str, Any]], None]  # 存下列好的清单，通知页面
    save_step: Callable[[Step], None]
    emit: Callable[[str, dict[str, Any]], None]  # 发一条进度事件
    on_failure: Callable[[Exception], None]  # 一个子 Agent 出了严重错误：让其他线程马上停
    on_text: Callable[[str], None]  # 初稿的片段，给前端逐字显示
    should_stop: Callable[[], Any]
    prior_steps: dict[tuple[int, int], Step]  # 接管时库里已有的步骤：(第几项, 步骤号) -> 步骤

    # -------------------------------------------------------------- 列清单、等确认

    def plan(self, _state: ResearchState) -> ResearchState:
        checklist = self._saved(step_no=0)
        if checklist is None:
            doc_ids = planning.candidates(self.corpus, self.retriever, self.question)
            with llm_call_scope("plan"):
                checklist = planning.make_plan(self.main_llm, self.corpus, self.question, doc_ids)
            self._save("plan", {"question": self.question}, checklist, step_no=0)
        self.propose(checklist)
        return {}

    def confirm(self, _state: ResearchState) -> ResearchState:
        """停在这里等用户确认。确认的内容自己去表里读，不靠唤醒时传进来：重复唤醒也不会错。"""
        while "confirmed" not in (self.read_checklist() or {}):
            interrupt("等用户确认清单")
        return {}

    def prepare(self, _state: ResearchState) -> ResearchState:
        """按用户最后确认的文档和清单，写出每个子 Agent 的问题。"""
        checklist = self.read_checklist()
        # 不能记成 plan：确认以后预算已经换成正式的，plan 的调用不会往里退钱（budget.py）
        with llm_call_scope("subject"):
            subject = planning.subject_of(self.main_llm, self.corpus, self.question,
                                          list(self.retriever.doc_rows))
        return {"company": subject.company,
                "items": planning.confirmed_items(checklist, subject)}

    def first_jobs(self, state: ResearchState) -> list[SearchJob]:
        items = state["items"]
        return [{"item": item, "items": len(items), "round": 0, "first_step": 0}
                for item in items]

    # -------------------------------------------------------------- 查找和整理

    def search_item(self, job: SearchJob) -> ResearchState:
        """一个子 Agent 查一项。在自己的线程里执行，几项同时进行。"""
        item = job["item"]
        try:
            self.emit("item_started", {"item_no": item["no"], "round": job["round"]})
            nodes = self._sub_agent(item)
            state: EpisodeGraphState = build_item_graph(
                nodes, lambda state: self._extract(job, state)
            ).invoke({**nodes.first_state(), "step_no": job["first_step"]},
                     {"recursion_limit": nodes.recursion_limit})
            result = state["result"]
            self.emit("item_finished", {
                "item_no": item["no"], "round": job["round"], "violation": result["violation"],
                "evidence": len(result["evidence"]), "missing": result["missing"]})
        except Exception as exc:
            self.on_failure(exc)
            raise
        return {"results": [result]}

    def _sub_agent(self, item: dict[str, Any]) -> EpisodeNodes:
        task = {"question": item["question"], "options": None, "answer_format": "text",
                "require_citation": True}

        def on_step(step: Step) -> None:
            step.item_no = item["no"]
            self.save_step(step)

        return EpisodeNodes(
            task, self.sub_llm, self.make_registry(task), self.harness_version,
            item_no=item["no"],
            on_delta=lambda *_: None,  # 走流式才能及时发现卡住；子 Agent 的思考不逐字推给页面
            on_step=on_step, should_stop=self.should_stop,
        )

    def _extract(self, job: SearchJob, state: EpisodeGraphState) -> EpisodeGraphState:
        """子 Agent 停下以后（交卷、放弃、轮数或额度用完都一样），整理它读过的原文。"""
        item = job["item"]
        result = self._saved(step_no=state["step_no"], item_no=item["no"])
        if result is None:
            with llm_call_scope("evidence", item_no=item["no"]):
                found = extract(self.main_llm, self.corpus, item, state["episode"], job["items"])
            result = {"item_no": item["no"], "round": job["round"],
                      "violation": state["violation"], **found}
            self._save("evidence", {"round": job["round"]}, result, step_no=state["step_no"],
                       item_no=item["no"])
        return {"result": {**result, "next_step": state["step_no"] + 1,
                           "episode": state["episode"]}}

    def missing_jobs(self, state: ResearchState) -> list[SearchJob]:
        """还缺指标的项，各补查一次。已经补查过、或者查到一半额度就不够的，不再查。"""
        results = state["results"]
        if any(r["round"] == 1 for r in results):
            return []
        by_no = {r["item_no"]: r for r in results}
        jobs: list[SearchJob] = []
        for item in state["items"]:
            result = by_no[item["no"]]
            if not result["missing"] or result["violation"] == "out_of_budget":
                continue
            metrics = [m for m in item["metrics"] if shown(m) in result["missing"]]
            question = (f"根据{state['company']}披露的文件，找出下面的内容，并引用原文："
                        f"{'；'.join(metrics[:ASK_AGAIN])}。\n原来的问题：{item['question']}")
            # 同样的问题多半会搜到同一段：上次读错了的要点名避开
            question += "".join(f"\n{n['block_id']} 已经看过，不能用：{n['reason']}。"
                                for n in result["not_usable"])
            jobs.append({"item": {**item, "question": question, "metrics": metrics},
                         "items": len(state["items"]), "round": 1,
                         "first_step": result["next_step"]})
        return jobs

    # -------------------------------------------------------------- 写初稿

    def write(self, state: ResearchState) -> ResearchState:
        results = copy.deepcopy(state["results"])
        citations = number_citations(results)
        summary = summarize(state["items"], results)
        written = self._saved(step_no=1)
        if written is None:
            with llm_call_scope("write"):
                written = write_draft(self.main_llm, self.question, state["company"], summary,
                                      citations, self.on_text)
            self._save("draft", {}, written, step_no=1)
        final = {"name": "research", "company": state["company"], "items": summary,
                 "sources": citations}
        return {"final": final, "written": written}

    def _saved(self, *, step_no: int, item_no: int = 0) -> dict[str, Any] | None:
        """库里已经有这一步的结果就直接用：步骤写完、断点还没存时 Worker 死了，不用再问一次模型。"""
        step = self.prior_steps.get((item_no, step_no))
        return step.result["data"] if step else None

    def _save(self, name: str, arguments: dict[str, Any], data: dict[str, Any], *, step_no: int,
              item_no: int = 0) -> None:
        """主流程的一步也写进步骤表，和工具调用放在一起，详情页能看到每一步的结果。"""
        self.save_step(Step(step_no, step_no, None, name, json.dumps(arguments, ensure_ascii=False),
                            {"ok": "error" not in data, "data": data}, item_no=item_no))
