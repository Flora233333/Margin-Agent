"""语料：把正在使用的公共文档从数据库读进内存，按 block_id / doc_id 建索引。

一个 block 是文档里的一段连续原文（一般是一个小节或一张表），字段示例：
    {
      "doc_id": "annual_某公司_2023_report",      # documents.doc_key，模型看到的文档名
      "block_id": "annual_某公司_2023_report_b0042",
      "text": "……原文……",
      "section_path": ["第三节 管理层讨论与分析", "一、经营情况"],
      "section_id": "s012",
      "has_table": true
    }
Agent 的检索、阅读、引用都以 (doc_id, block_id) 为定位单位。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine, select

from ..models import Block, Document

# 读段落时要的列。from_scan、regions 不给模型看，写初稿和点引用时用
BLOCK_COLUMNS = (Document.doc_key.label("doc_id"), Block.block_id, Block.text, Block.section_id,
                 Block.section_path, Block.has_table, Block.regions, Block.from_scan)


@dataclass
class Corpus:
    blocks: list[dict[str, Any]]  # 同一文档的 block 按原文顺序排列
    # doc_id -> 文档标题，参与 BM25 打分，让“公司名 + 年报”这类查询能命中
    titles: dict[str, str] = field(default_factory=dict)
    # doc_id -> 给人看的名字，例如“鼎捷数智可转债募集说明书（2025 年 9 月）”。
    # 没起名字的不在里面。不能写进 titles：标题参与搜索，也会给自训模型看
    names: dict[str, str] = field(default_factory=dict)
    # doc_id -> documents.id。向量检索只查这些行：别处切换了新版文档时，
    # 本进程内存里还是旧版，按编号查才不会拿到内存里没有的段落
    document_ids: dict[str, int] = field(default_factory=dict)
    # 这批文档的标识，用作 BM25 缓存的目录名：文档换了版本就是另一个目录，不会误用旧索引
    fingerprint: str = ""
    by_id: dict[str, dict[str, Any]] = field(init=False)
    by_doc: dict[str, list[dict[str, Any]]] = field(init=False)

    def __post_init__(self) -> None:
        self.by_id = {str(b["block_id"]): b for b in self.blocks}
        self.by_doc = {}
        for block in self.blocks:
            self.by_doc.setdefault(str(block["doc_id"]), []).append(block)

    def name_of(self, doc_id: str) -> str:
        """给用户和主模型看的文档名。"""
        return self.names.get(doc_id) or self.titles.get(doc_id, doc_id)

    def block(self, doc_id: str, block_id: str) -> dict[str, Any] | None:
        """按 (doc_id, block_id) 取 block；两者不配套时返回 None。"""
        block = self.by_id.get(block_id)
        if block is None or str(block["doc_id"]) != doc_id:
            return None
        return block

    def source_of(self, doc_id: str, block_id: str) -> dict[str, Any]:
        """这一段在哪份文件的哪几页（点引用时翻到原页）。旧版语料没有名字和页码，都是空的。"""
        return {"document_id": self.document_ids.get(doc_id), "name": self.names.get(doc_id),
                "regions": self.by_id[block_id].get("regions")}

    @classmethod
    def load(cls, engine: Engine) -> Corpus:
        """读入正在使用的公共文档。两次查询放在同一个快照里，中间切换版本也不会读到一半新一半旧。"""
        in_use = Document.owner_id.is_(None) & Document.is_active
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            documents = conn.execute(
                select(Document.id, Document.doc_key, Document.version, Document.title,
                       Document.name)
                .where(in_use).order_by(Document.id)
            ).all()
            # 顺序就是 BM25 矩阵的行号：分数相同时按行号排，所以必须固定
            rows = conn.execute(
                select(*BLOCK_COLUMNS).join(Document, Document.id == Block.document_id)
                .where(in_use).order_by(Block.document_id, Block.ordinal)
            ).mappings().all()
        if not rows:
            raise RuntimeError("库里没有文档，先运行 scripts/import_corpus.py")
        versions = ",".join(f"{d.id}:{d.doc_key}:{d.version}" for d in documents)
        return cls(
            [dict(row) for row in rows],
            titles={d.doc_key: d.title for d in documents},
            names={d.doc_key: d.name for d in documents if d.name},
            document_ids={d.doc_key: d.id for d in documents},
            fingerprint=hashlib.sha256(versions.encode()).hexdigest()[:16],
        )
