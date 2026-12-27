"""把用户上传的文件加进检索：只在这道题选了它们时才加，别人的题看不到。

公共语料的索引常驻内存，不为每个用户重建。选了上传文件的题，另外拼一套小的：
选中的公共文档从大索引里抽出对应的行，上传文件的段落现场分词，两边用同一套词频统计打分，
分数可以直接比较。向量在数据库里，按文档编号查，不用另外处理。
"""

from __future__ import annotations

import numpy as np
from sqlalchemy import Engine, select

from ..documents import searchable
from ..models import Block, Document
from .corpus import BLOCK_COLUMNS, Corpus
from .dense import DenseSearcher
from .hybrid import HybridRetriever, block_search_text


class DocumentsGone(Exception):
    """选中的文档现在用不了：上传的文件到期或删除了，或者公共文档换了新版。"""

    error_code = "documents_gone"


def load_uploads(engine: Engine, owner_id: int, document_ids: list[int]) -> Corpus:
    """读入这个用户上传的这几份。有一份不是他的、到期了或删除了，就抛 DocumentsGone。"""
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        documents = conn.execute(
            select(Document.id, Document.doc_key, Document.title)
            .where(Document.id.in_(document_ids), Document.owner_id == owner_id, searchable())
            .order_by(Document.id)
        ).all()
        if len(documents) < len(document_ids):
            raise DocumentsGone
        rows = conn.execute(
            select(*BLOCK_COLUMNS).join(Document, Document.id == Block.document_id)
            .where(Document.id.in_(document_ids)).order_by(Block.document_id, Block.ordinal)
        ).mappings().all()
    return Corpus([dict(row) for row in rows],
                  titles={d.doc_key: d.title for d in documents},
                  names={d.doc_key: d.title for d in documents},
                  document_ids={d.doc_key: d.id for d in documents})


def with_uploads(
    public: HybridRetriever, doc_keys: list[str], uploads: Corpus
) -> tuple[Corpus, HybridRetriever]:
    """选中的公共文档 + 上传的文件，拼成一套只有这些文档的语料和检索器。"""
    chosen = set(doc_keys)
    rows = np.asarray([row for row, block in enumerate(public.corpus.blocks)
                       if block["doc_id"] in chosen], dtype=np.int64)
    ids = {key: public.corpus.document_ids[key] for key in doc_keys} | uploads.document_ids
    corpus = Corpus(
        [public.corpus.blocks[row] for row in rows] + uploads.blocks,
        titles=public.corpus.titles | uploads.titles,
        names=public.corpus.names | uploads.names,
        document_ids=ids,
        # 只看公共语料换没换版本：上传的文件解析好以后不会变，删掉了会在 load_uploads 报错。
        # 也不能把文档编号算进去：确认清单时可以增减文档，前后不一样会被当成语料换了版本
        fingerprint=public.corpus.fingerprint,
    )
    bm25 = public.bm25.with_texts(rows, [block_search_text(corpus, b) for b in uploads.blocks])
    dense = public.dense and DenseSearcher(public.dense.engine, public.dense.embedder, ids,
                                           timeout=public.dense.timeout)
    retriever = HybridRetriever(corpus, bm25, public.aliases, dense)
    retriever.dense_optional = True
    return corpus, retriever.scoped([*doc_keys, *uploads.titles])
