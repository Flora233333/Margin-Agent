"""深度调研的节点（图在 graph.py）。

    plan → confirm（停下等用户）→ prepare → 每项一个 search_item（最多同时 3 个）→ collect
         → write → review
    review → 没有问题：finish；没审成、又有反驳等着判断：直接再审一轮
           → 有问题：reply（主模型逐条处理）→ review，最多打回两次。
             reply 里要求补查的，先派 search_item，查完再回到 reply

search_item 里面是一张小图：子 Agent 查资料（和普通问答同样的节点），查完马上整理这一项的证据。
子 Agent 用自训的检索模型，提示词、10 个工具、一轮一个工具都和训练时一样。

一共四种对话，互相看不到：
    主模型    从头到尾一个对话：列清单、写初稿、处理审核意见（状态里的 chat）
    子 Agent  每一项一个，只看得到自己那一项的问题
    整理证据  每一项一次，读子 Agent 读过的原文。原文长，几项又同时进行，不放进主模型的对话
    审核      几轮是同一个对话（状态里的 review_chat），只看初稿、证据和意见是怎么处理的
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from operator import add
from typing import Annotated, Any, TypedDict

from langgraph.types import interrupt

from ..compose import CITE, drop_invalid
from ..graph.build import build_item_graph
from ..graph.nodes import EpisodeNodes
from ..graph.state import EpisodeGraphState
from ..harness import Step
from ..harness.tools import ToolRegistry
from ..llm import ChatModel, LLMResponse, OnDelta, is_retryable_for_attempt, llm_call_scope
from ..retrieval import Corpus, HybridRetriever
from . import plan as planning
from . import review as reviewing
from .evidence import extract
from .skill import Message
from .write import (
    draft_request,
    new_evidence_text,
    number_citations,
    summarize,
    write_draft,
)

ASK_AGAIN = 4  # 补查时一次最多问几个指标（finalize 最多交 4 个答案）


class ResearchState(TypedDict, total=False):
    """一次深度调研的进度。用户确认的内容不在这里，在 runs 表。"""

    corpus: str  # 语料的标识，和普通问答的 corpus 一样用来发现文档换过版本
    company: str
    chat: list[Message]  # 主模型的对话：列清单 → 写初稿 → 处理审核意见，每一步接着往下说
    items: list[dict[str, Any]]  # 每一项的编号、名字、问题、应该找到的指标
    # 每查完一项（审核时要求的补查也算）追加一条。几个子 Agent 同时写，所以用“追加”，不能整体覆盖
    results: Annotated[list[dict[str, Any]], add]
    draft: str  # 最初的初稿，一直不改；现在的样子由它和 handled 合出来（review.py 的 current_text）
    error: str | None  # 初稿没写成的原因
    next_step: int  # 主流程下一步的步骤号
    reviews: int  # 审过几轮
    review_failed: bool  # 最近一轮审核模型没给出能用的结果
    review_chat: list[Message]  # 审核模型的对话。没审成的那一轮不接进来，下次把没看过的一起给它
    handled_seen: int  # handled 里前几条审核模型已经看过
    results_seen: int  # results 里前几条审核模型已经看过
    issues: list[dict[str, Any]]  # 还没处理的意见
    unhandled: list[dict[str, Any]]  # 主模型没有处理的意见，下一轮接着要它处理
    handled: Annotated[list[dict[str, Any]], add]  # 每条意见和它的处理，按先后
    final: dict[str, Any]
    written: dict[str, Any]


class SearchJob(TypedDict):
    """派给一个子 Agent 的活。"""

    item: dict[str, Any]
    items: int  # 一共几项
    round: int  # 0 第一次查，2 审核时要求的补查（1 是以前的自动补查，旧记录里有）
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
    review_llm: ChatModel  # 审核初稿的模型，可以和主模型是同一个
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
        doc_ids = list(self.retriever.doc_rows)
        # 不能记成 plan：确认以后预算已经换成正式的，plan 的调用不会往里退钱（budget.py）
        with llm_call_scope("subject"):
            subject = planning.subject_of(self.main_llm, self.corpus, self.question, doc_ids,
                                          checklist)
        items = planning.confirmed_items(checklist, subject)
        return {"company": subject.company, "items": items,
                "chat": planning.conversation(self.corpus, self.question, doc_ids, items,
                                              subject)}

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

    # -------------------------------------------------------------- 写初稿、审核

    def _numbered(
        self, state: ResearchState
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """（每次查找的结果，编好号的原文）。每次从 results 重算，补查的证据自动接在后面。"""
        results = copy.deepcopy(state["results"])
        return results, number_citations(results)

    def write(self, state: ResearchState) -> ResearchState:
        results, citations = self._numbered(state)
        chat = [*state["chat"], draft_request(summarize(state["items"], results))]
        written = self._saved(step_no=1)
        if written is None:
            with llm_call_scope("write"):
                written = write_draft(self.main_llm, chat, citations, self.on_text)
            self._save("draft", {}, written, step_no=1)
        text = written.get("text", "")
        return {"draft": text, "error": written.get("error"), "next_step": 2,
                "chat": [*chat, {"role": "assistant", "content": text}],
                "reviews": 0, "review_failed": False, "review_chat": [], "handled_seen": 0,
                "results_seen": 0, "issues": [], "unhandled": [], "handled": []}

    def review(self, state: ResearchState) -> ResearchState:
        """审一轮。不由主模型决定要不要送审：写完就审，改过就再审。

        对话在“结果已经在步骤表里”和“刚问完模型”两种情况下都要接上，所以拼对话的代码放在外面。
        """
        step_no, handled = state["next_step"], state["handled"]
        results, _ = self._numbered(state)
        summary = summarize(state["items"], results)
        sentences = reviewing.current_sentences(state["draft"], handled)
        news, rebuttals = self._news(state), self.waiting(state)
        if state["review_chat"]:
            chat = [*state["review_chat"], reviewing.again_request(
                news, new_evidence_text(state["items"], results[state["results_seen"]:]))]
        else:
            chat = reviewing.first_request(state["company"], sentences, summary, rebuttals)
        found = self._saved(step_no=step_no)
        if found is None:
            with llm_call_scope("review"):
                found = reviewing.review(self.review_llm, chat, sentences, summary, rebuttals,
                                         state["unhandled"])
            self._save("review", {"round": state["reviews"] + 1}, found, step_no=step_no)
        done: ResearchState = {
            "next_step": step_no + 1, "reviews": state["reviews"] + 1,
            "issues": found["issues"], "review_failed": found["failed"]}
        if found["failed"]:
            return done
        return {**done, "review_chat": [*chat, reviewing.review_reply(found["issues"])],
                "handled_seen": len(handled), "results_seen": len(results)}

    def _news(self, state: ResearchState) -> list[dict[str, Any]]:
        return reviewing.news_of(state["handled"][state["handled_seen"]:])

    def waiting(self, state: ResearchState) -> list[dict[str, Any]]:
        """主模型不同意、还没有人判断过的意见。审核成功一次就清空了。"""
        return [r for r in self._news(state) if r["action"] == "rebut"]

    def reply(self, state: ResearchState) -> ResearchState:
        """主模型逐条处理意见。要求补查的留到补查以后再处理一次，其他的现在就改。"""
        step_no, issues = state["next_step"], state["issues"]
        results, _ = self._numbered(state)
        searched = [r for r in results if r["round"] == 2]  # 整个调研只补查一次
        back_from_search = any(issue.get("action") == "search" for issue in issues)
        new = new_evidence_text(state["items"], searched) if back_from_search else ""
        chat = [*state["chat"], reviewing.answer_request(issues, new, can_search=not searched)]
        saved = self._saved(step_no=step_no)
        if saved is None:
            with llm_call_scope("reply"):
                answers = reviewing.answer(self.main_llm, chat, len(issues),
                                           can_search=not searched)
            saved = {"replies": [{**issue, **a, "text": issue["text"], "new_text": a.get("text")}
                                 for issue, a in zip(issues, answers, strict=True)]}
            self._save("reply", {"round": state["reviews"]}, saved, step_no=step_no)
        replies = saved["replies"]
        done = [{"issue": no, "action": r["action"], "text": r["new_text"],
                 "question": r.get("question"), "reason": r["reason"]}
                for no, r in enumerate(replies, 1) if r["action"] != "none"]
        unhandled = [r for r in replies if r["action"] == "none"]
        if back_from_search:  # 这次只处理了要补查的那几条，补查之前留下的接着留
            unhandled += state["unhandled"]
        return {
            "chat": [*chat, {"role": "assistant",
                             "content": json.dumps({"replies": done}, ensure_ascii=False)}],
            "next_step": step_no + 1, "unhandled": unhandled,
            "issues": [r for r in replies if r["action"] == "search"],
            "handled": [r for r in replies if r["action"] not in ("search", "none")],
        }

    def requested_jobs(self, state: ResearchState) -> list[SearchJob]:
        """处理意见时要求的补查。同一项的几个问题合成一次；开头那一段不属于哪一项，算在第一项里。"""
        by_name = {item["name"]: item for item in state["items"]}
        wanted: dict[int, list[str]] = {}
        for issue in state["issues"]:
            item = by_name.get(issue["section"], state["items"][0])
            wanted.setdefault(item["no"], []).append(issue["question"])
        jobs: list[SearchJob] = []
        for item in state["items"]:
            if item["no"] not in wanted:
                continue
            questions = wanted[item["no"]][:ASK_AGAIN]
            question = planning.find_request(f"{state['company']}披露的文件", questions)
            jobs.append({
                # 要找的是一句话，不是报表项目：核对行名时用证据自己写的指标名
                "item": {**item, "question": question, "metrics": questions, "own_names": True},
                "items": len(state["items"]), "round": 2,
                "first_step": max(r["next_step"] for r in state["results"]
                                  if r["item_no"] == item["no"])})
        return jobs

    def finish(self, state: ResearchState) -> ResearchState:
        results, citations = self._numbered(state)
        summary = summarize(state["items"], results)
        final = {"name": "research", "company": state["company"], "items": summary,
                 "sources": citations}
        if state["error"]:
            return {"final": final, "written": {"error": state["error"]}}
        text = drop_invalid(reviewing.current_text(state["draft"], state["handled"]),
                            len(citations))
        # 最后一轮也没审成的，还没人判断过的反驳不能当成谈拢了
        unjudged = [{**r, "answer": r["reason"]} for r in self.waiting(state)]
        return {"final": final, "written": {
            "text": text,
            "citations": sorted({int(no) for no in CITE.findall(text)}),
            "unverified": [],
            "to_confirm": reviewing.to_confirm(text, summary, state["issues"] + unjudged),
            "review": {"rounds": state["reviews"],
                       "changed": sum(r["action"] != "rebut" for r in state["handled"]),
                       "failed": state["review_failed"]},
        }}

    def _saved(self, *, step_no: int, item_no: int = 0) -> dict[str, Any] | None:
        """库里已经有这一步的结果就直接用：步骤写完、断点还没存时 Worker 死了，不用再问一次模型。"""
        step = self.prior_steps.get((item_no, step_no))
        return step.result["data"] if step else None

    def _save(self, name: str, arguments: dict[str, Any], data: dict[str, Any], *, step_no: int,
              item_no: int = 0) -> None:
        """主流程的一步也写进步骤表，和工具调用放在一起，详情页能看到每一步的结果。"""
        self.save_step(Step(step_no, step_no, None, name, json.dumps(arguments, ensure_ascii=False),
                            {"ok": "error" not in data, "data": data}, item_no=item_no))
