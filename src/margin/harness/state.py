"""一次 episode（解一道题的完整过程）里，工具之间共享的状态。

每道题新建一个 EpisodeState，不同用户、不同题目的笔记和证据互不干扰。
工具通过它实现几条“规矩”，例如：
    - 先 search_docs，才能 search_in_document / read_section
    - 只能读搜索结果里出现过的 (doc_id, block_id)
    - cite 的原文必须是之前读到过的（visible_texts）
    - 写完笔记后，必须先调用一次别的工具，才能再写笔记
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any


@dataclass
class EpisodeState:
    # 题目：question / options / answer_format（finalize 按它规范化答案）
    #       / require_citation（产品模式：没有引用就交答案时提醒一次）
    task: dict[str, Any]

    # ---- 检索与阅读的进度 ----
    searched: bool = False  # 是否成功调用过 search_docs
    searched_doc_ids: set[str] = field(default_factory=set)  # 搜索结果里出现过的文档
    located_pairs: set[tuple[str, str]] = field(default_factory=set)  # 可读取的 (doc, block)
    visible_texts: dict[tuple[str, str], list[str]] = field(default_factory=dict)  # 读过的原文
    citations: list[dict[str, Any]] = field(default_factory=list)  # 成功的引用
    citation_reminded: bool = False  # 产品模式：已经因为没有引用被 finalize 拒过一次
    reminded: list[str] = field(default_factory=list)  # 交卷前提醒过哪几种（tools/remind.py）

    # ---- 工作笔记（RC6-C 的核心：写笔记 = 压缩上下文）----
    note: str | None = None
    note_revision: int = 0
    note_allowed: bool = False  # 上次写笔记之后，是否又有非 write_note 工具成功返回

    # ---- 深度调研的子 Agent 存下的证据（research/tools.py）----
    evidence: list[dict[str, Any]] = field(default_factory=list)
    evidence_no: int = 0  # 证据编号用到了几，退回的也占一个
    derived: list[dict[str, Any]] = field(default_factory=list)  # 用证据算出来的数
    not_found: list[dict[str, Any]] = field(default_factory=list)  # 说明了文件里没有的指标

    # ---- 终止 ----
    terminal: str | None = None  # "finalize" / "escalate" / "finish"
    final_answers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """序列化成可直接存入 PostgreSQL JSONB 的纯 JSON 字典（M4-1 断点存档）。

        Python 的 set 与 tuple 键字典无法直接转成 JSON：
        这里显式转换成排序后的列表，既避免序列化报错，也让同一状态生成的结构顺序稳定、易于排查。
        task（题目内容）已存在 runs 表各列里，不在每一步断点中重复存储。
        """
        return {
            "searched": self.searched,
            "searched_doc_ids": sorted(self.searched_doc_ids),
            "located_pairs": [list(pair) for pair in sorted(self.located_pairs)],
            "visible_texts": [
                [doc_id, block_id, list(texts)]
                for (doc_id, block_id), texts in self.visible_texts.items()
            ],
            "citations": copy.deepcopy(self.citations),
            "citation_reminded": self.citation_reminded,
            "reminded": list(self.reminded),
            "note": self.note,
            "note_revision": self.note_revision,
            "note_allowed": self.note_allowed,
            "evidence": copy.deepcopy(self.evidence),
            "evidence_no": self.evidence_no,
            "derived": copy.deepcopy(self.derived),
            "not_found": copy.deepcopy(self.not_found),
            "terminal": self.terminal,
            "final_answers": list(self.final_answers),
        }

    @classmethod
    def from_dict(cls, task: dict[str, Any], data: dict[str, Any]) -> EpisodeState:
        """从 JSONB 断点还原完整的工具共享状态，让接管的新 worker 无缝延续之前的检索与笔记门控。"""
        return cls(
            task=copy.deepcopy(task),
            searched=bool(data["searched"]),
            searched_doc_ids=set(data["searched_doc_ids"]),
            located_pairs={(doc_id, block_id) for doc_id, block_id in data["located_pairs"]},
            visible_texts={
                (doc_id, block_id): list(texts)
                for doc_id, block_id, texts in data["visible_texts"]
            },
            citations=copy.deepcopy(data["citations"]),
            citation_reminded=bool(data["citation_reminded"]),
            reminded=list(data.get("reminded", [])),  # 加这个字段之前存的对话里没有
            note=data["note"],
            note_revision=int(data["note_revision"]),
            note_allowed=bool(data["note_allowed"]),
            evidence=copy.deepcopy(data.get("evidence", [])),  # 这四项也是后来加的
            evidence_no=int(data.get("evidence_no", 0)),
            derived=copy.deepcopy(data.get("derived", [])),
            not_found=copy.deepcopy(data.get("not_found", [])),
            terminal=data["terminal"],
            final_answers=list(data["final_answers"]),
        )
