"""深度调研测试用的剧本：一份小文档，两项调研，其中一项只找到一部分。

几个子 Agent 同时在跑，不能像 FakeLLM 那样按先后顺序给回复。这里按“在问哪一项、已经说过几轮”
决定回复，所以谁先谁后、中途换了 Worker 接着跑，结果都一样。
"""

import json

from fakes import call
from sqlalchemy import insert, select

from margin.llm import LLMResponse
from margin.models import Document
from margin.research.skill import RULES, prompt
from margin.retrieval import Corpus, HybridRetriever
from margin.worker import execute

OWNER = 1
QUESTION = "写一份甲公司的调研初稿"
DOC = "jia_bond"
RATIOS, CASH = f"{DOC}_b0001", f"{DOC}_b0002"
BLOCKS = [
    {"doc_id": DOC, "block_id": RATIOS, "section_path": ["五、主要财务指标"], "has_table": True,
     "from_scan": False,
     "text": "| 项目 | 2025.6.30 | 2024.12.31 |\n| --- | --- | --- |\n"
             "| 流动比率(倍) | 1.70 | 1.74 |\n| 速动比率(倍) | 1.60 | 1.65 |\n"
             "| 应收账款周转率(次) | 1.70 | 4.44 |\n"
             "| 资产负债率(合并) | 32.72% | 31.34% |"},
    {"doc_id": DOC, "block_id": CASH, "section_path": ["六、现金流量分析"], "has_table": True,
     "from_scan": False,
     "text": "单位:万元\n| 项目 | 2025年1-6月 | 2024年度 |\n| --- | --- | --- |\n"
             "| 经营活动产生的现金流量净额 | -4,552.41 | 4,992.60 |"},
    # 段落太少时 BM25 给的分都是 0，什么也搜不到，所以多放两段不相干的
    *({"doc_id": DOC, "block_id": f"{DOC}_b000{n}", "section_path": ["一、释义"],
       "has_table": False, "text": body, "from_scan": False}
      for n, body in ((3, "本公司、发行人指甲公司。"), (4, "保荐机构指乙证券。"))),
]
ITEMS = [{"name": "偿债能力"}, {"name": "现金流"}]
PLAN = {"title": "甲公司调研初稿", "documents": [1], "items": ["盈利能力", "现金流"],
        "own": [{"name": "负债率", "metrics": ["2025 年 6 月末的资产负债率"]}],
        "company": "甲公司", "doc_type": "募集说明书", "period": "2025 年 1-6 月",
        "period_end": "2025 年 6 月末", "last_year": 2024}


def fact(block_id: str, metric_no: int | None, metric: str, value: str, unit: str | None,
         row: str, column: str) -> dict:
    return {"doc_id": DOC, "block_id": block_id, "metric_no": metric_no, "subject": "甲公司",
            "metric": metric, "value": value, "unit": unit, "period": column, "basis": "合并",
            "row_label": row, "column_label": column, "quote": None}


RATIO_FACTS = [
    fact(RATIOS, 1, "资产负债率", "32.72%", None, "资产负债率(合并)", "2025.6.30"),
    fact(RATIOS, None, "资产负债率", "31.34%", None, "资产负债率(合并)", "2024.12.31"),
    fact(RATIOS, 2, "流动比率", "1.70", "倍", "流动比率(倍)", "2025.6.30"),
    fact(RATIOS, 3, "速动比率", "1.60", "倍", "速动比率(倍)", "2025.6.30"),
]
CASH_FACTS = [
    fact(CASH, 1, "经营活动产生的现金流量净额", "-4,552.41", "万元", "经营活动产生的现金流量净额",
         "2025年1-6月"),
    fact(CASH, 2, "经营活动产生的现金流量净额", "4,992.60", "万元", "经营活动产生的现金流量净额",
         "2024年度"),
]
DRAFT = ("甲公司 2025 年 6 月末资产负债率 32.72%[1]。\n\n## 偿债能力\n流动比率 1.70 倍[2]。\n\n"
         "## 现金流\n2025 年上半年经营活动产生的现金流量净额为 -4,552.41 万元[4]。")


def corpus(document_id: int) -> Corpus:
    return Corpus(BLOCKS, {DOC: DOC}, {DOC: "甲公司募集说明书"}, {DOC: document_id})


class ResearchLLM:
    """主模型和辅助模型都用它。requests 记下每次 chat 问的是哪一项、第几轮。"""

    def __init__(self) -> None:
        self.requests: list[tuple[str, int]] = []
        self.questions: list[str] = []
        self.completions: list[str] = []
        self.inputs: list[str] = []
        self.dialogues: list[list[dict]] = []

    def chat(self, messages, _tools, _max_tokens, _tool_choice, on_delta=None) -> LLMResponse:
        question = messages[1]["content"]
        turn = sum(m["role"] == "assistant" for m in messages)
        assert turn < 4, messages[-1]["content"]  # finish 被退回了，看退回的原因
        item = "偿债能力" if "资产负债率" in question else "现金流"
        self.requests.append((item, turn))
        self.questions.append(question)
        block = RATIOS if item == "偿债能力" else CASH
        return [
            call("search_in_document", doc_id=DOC, query=item),
            call("read_section", doc_id=DOC, block_id=block),
            self.save(question),
            call("finish", not_found=self.absent(question)),
        ][turn]

    def save(self, question: str) -> LLMResponse:
        """存证据，偿债能力那一项同一轮里再算一个数。"""
        if "这一项：偿债能力" in question:
            both = call("save_evidence", evidence=RATIO_FACTS)
            both.tool_calls += call("save_calculation", metric="资产负债率比上年末上升",
                                    metric_no=None, expression="E1 - E2",
                                    unit="个百分点").tool_calls
            return both
        if "这一项：负债率" in question:
            return call("save_evidence", evidence=RATIO_FACTS[:1])
        # 现金流：第一次漏了 2024 年度和 2023 年度，审核要求补查时找到 2024 年度
        return call("save_evidence", evidence=(
            [{**CASH_FACTS[1], "metric_no": 1}] if "初稿写好以后" in question
            else CASH_FACTS[:1]))

    def absent(self, question: str) -> list[dict]:
        if "这一项：现金流" not in question or "初稿写好以后" in question:
            return []
        return [{"metric_no": no, "reason": "现金流量表里只有两期"} for no in (2, 3)]

    def complete(self, messages, _max_tokens, on_delta=None) -> LLMResponse:
        content = told = messages[-1]["content"]  # 提示词写在最后一句的开头
        assert messages[0]["content"] == RULES
        [step] = [name for name in ("plan", "write", "review", "review_again", "answer")
                  if prompt(name) in told]
        step = step.removesuffix("_again")
        self.dialogues.append(messages)
        self.completions.append(step)
        self.inputs.append(content)
        text = self.reply(step, content)
        on_delta("content", text)
        return LLMResponse(content=text, reasoning=None, tool_calls=[],
                           usage={"prompt_tokens": 1000, "completion_tokens": 200})

    def reply(self, step: str, content: str) -> str:
        if step == "plan":
            return json.dumps(PLAN)
        if step == "write":
            return DRAFT
        return json.dumps({"issues": []})


class Reviewed(ResearchLLM):
    """审核提三条意见：第 1 句改写成两句，第 2 句不同意，第 3 句要补查；第 2 句两轮都没谈拢。

    第几轮看对话里已经说过几次，不看自己被调用过几次：换了 Worker 就从头数了。
    """

    def reply(self, step, content):
        said = sum(m["role"] == "assistant" for m in self.dialogues[-1])
        if step == "review":
            problems = {1: "没写口径", 2: "应为 1.60 倍", 3: "只有半年的数"} if said == 0 else {
                2: "应为 1.60 倍"}
            return json.dumps({"issues": [
                {"sentence": no, "problem": problem} for no, problem in problems.items()]})
        if step == "answer" and said == 2:  # 前面说过的是清单和初稿
            return json.dumps({"replies": [
                {"issue": 1, "action": "rewrite", "reason": "补上口径",
                 "text": "甲公司 2025 年 6 月末合并资产负债率 32.72%[1]。\n上年末为 31.34%[1]。"},
                {"issue": 2, "action": "rebut", "reason": "[2] 就是 1.70"},
                {"issue": 3, "action": "search", "question": "2024 年度的经营现金流", "reason": ""},
            ]})
        if step == "answer" and said == 3:  # 补查回来，只剩那一条
            return json.dumps({"replies": [{"issue": 1, "action": "rewrite", "reason": "查到了",
                                            "text": "2024 年度为 4,992.60 万元[4]。"}]})
        if step == "answer":
            return json.dumps({"replies": [
                {"issue": 1, "action": "rebut", "reason": "[2] 就是 1.70"}]})
        return super().reply(step, content)


def add_document(engine) -> int:
    with engine.begin() as conn:
        return conn.scalar(insert(Document).values(
            doc_key=DOC, title="甲公司募集说明书", scope="public", status="ready", is_active=True)
            .returning(Document.id))


def run_worker(engine, redis, llm=None, *, sub=None, worker="worker", **options) -> ResearchLLM:
    """执行一次深度调研的 attempt 1。sub：辅助模型；不传就都用同一个。"""
    llm = llm or ResearchLLM()
    with engine.connect() as conn:
        loaded = corpus(conn.scalar(select(Document.id).where(Document.doc_key == DOC)))
    execute(engine, lambda: (loaded, HybridRetriever.create(loaded)),
            lambda model: sub if sub and model == "C3" else llm, redis, 1, worker,
            research_sub_model="C3", **options)
    return llm
