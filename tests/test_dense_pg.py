"""向量检索的集成测试：连真实 PostgreSQL + pgvector（先 docker compose up -d postgres）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

import socket
import threading

import numpy as np
import pytest
from sqlalchemy import insert, text

from margin.harness import build_registry
from margin.models import Block, Document
from margin.retrieval import HybridRetriever
from margin.retrieval.dense import DenseSearcher, EmbeddingClient, RetrievalTimeout

pytestmark = pytest.mark.integration


def unit(*values: float) -> np.ndarray:
    """构造一个 1024 维向量：前几维给定，其余为 0，再归一化成单位长度。"""
    vector = np.zeros(1024, dtype=np.float32)
    vector[: len(values)] = values
    return vector / np.linalg.norm(vector)


class FakeEmbedder:
    def __init__(self, vector: np.ndarray) -> None:
        self.vector = vector

    def embed_query(self, query: str) -> list[float]:
        return self.vector.tolist()


def add_document(db, doc_key, vectors, *, version=1, is_active=True) -> int:
    """写一份公共文档，每个向量一段（None = 向量还没补上），返回文档编号。"""
    with db.begin() as conn:
        document_id = conn.scalar(insert(Document).values(
            doc_key=doc_key, version=version, is_active=is_active, title=doc_key,
            scope="public", status="ready").returning(Document.id))
        conn.execute(insert(Block), [
            {"document_id": document_id, "block_id": f"{doc_key}_b{n}", "ordinal": n,
             "text": "原文", "embedding": vector}
            for n, vector in enumerate(vectors, 1)])
    return document_id


def test_dense_search_ranks_blocks_by_cosine_similarity(db):
    document_ids = {"a": add_document(db, "a", [unit(1, 0), unit(1, 1)]),
                    "b": add_document(db, "b", [unit(0, 1)])}

    results = DenseSearcher(db, FakeEmbedder(unit(1, 0.1)), document_ids).search(
        "营业收入", limit=2)

    assert [(doc_id, block_id) for doc_id, block_id, _ in results] == [
        ("a", "a_b1"), ("a", "a_b2")]
    assert results[0][2] == pytest.approx(float(unit(1, 0.1) @ unit(1, 0)), abs=1e-6)


def test_dense_search_limited_to_chosen_documents(db):
    """用户限定了文档：范围外的段落再像也不能出现。"""
    document_ids = {"a": add_document(db, "a", [unit(1, 0)]),
                    "b": add_document(db, "b", [unit(0, 1)])}
    searcher = DenseSearcher(db, FakeEmbedder(unit(1, 0)), document_ids).scoped({"b"})
    assert [doc_id for doc_id, _, _ in searcher.search("营业收入", limit=5)] == ["b"]


def test_dense_search_ignores_versions_not_in_memory_and_blocks_without_vector(db):
    """库里已经写入新版文档、还有一段没补上向量：只能返回本进程内存里那一版、而且有向量的段落，
    否则会拿到内存里没有的段落编号，或者在没有向量的行上报错。"""
    old = add_document(db, "a", [unit(1, 1), None])
    add_document(db, "a", [unit(1, 0)], version=2, is_active=False)

    results = DenseSearcher(db, FakeEmbedder(unit(1, 0)), {"a": old}).search("营业收入", limit=5)

    assert [(doc_id, block_id) for doc_id, block_id, _ in results] == [("a", "a_b1")]
    assert results[0][2] == pytest.approx(2 ** -0.5, abs=1e-6)


def test_dense_search_timeout_in_embedding_or_pg_becomes_retryable_tool_timeout(
    db, corpus, monkeypatch
):
    """检索 30 秒端到端截止（M4-3）：
    1. embedding 服务挂住超时 -> 转成可重试 tool_timeout，经 ToolRegistry 返回给模型；
    2. embedding 成功但 PG 查询超剩余预算 -> SET LOCAL statement_timeout 取消查询并转为
       RetrievalTimeout / tool_timeout，且事务结束后连接池默认 statement_timeout（30s）不被污染。"""
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"
    ):
        monkeypatch.delenv(name, raising=False)

    stop_srv = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def hang_embedding() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.recv(2048)
                stop_srv.wait(2.0)
        finally:
            srv.close()

    t = threading.Thread(target=hang_embedding, daemon=True)
    t.start()
    embedder = EmbeddingClient(f"http://127.0.0.1:{port}/v1", "qwen3-emb", timeout=0.15)
    try:
        dense = DenseSearcher(db, embedder, {"a": 1}, timeout=0.15)
        retriever = HybridRetriever.create(corpus, dense=dense)
        task = {"question": "甲公司营业收入", "answer_format": "num"}
        reg = build_registry(task, corpus, retriever)
        out = reg.execute("search_docs", '{"query": "甲公司 营业收入"}')
        assert (out["ok"], out["error"], out["retryable"]) == (False, "tool_timeout", True)
    finally:
        stop_srv.set()
        embedder.http.close()
        t.join(timeout=2.0)

    # 场景 2：pgvector 查询被表锁阻塞超预算 -> SET LOCAL statement_timeout 触发 QueryCanceled，
    # 转成 RetrievalTimeout / tool_timeout，且归还连接池后默认 statement_timeout（30s）不被污染
    document_id = add_document(db, "a", [unit(1, 0)])

    locked = threading.Event()
    release = threading.Event()

    def hold_table_lock() -> None:
        with db.begin() as conn:
            conn.execute(text("LOCK TABLE blocks IN ACCESS EXCLUSIVE MODE"))
            locked.set()
            release.wait(timeout=2.0)

    locker = threading.Thread(target=hold_table_lock, daemon=True)
    locker.start()
    assert locked.wait(timeout=1.0)
    try:
        slow_searcher = DenseSearcher(
            db, FakeEmbedder(unit(1, 0)), {"a": document_id}, timeout=0.12)
        with pytest.raises(RetrievalTimeout):
            slow_searcher.search("营业收入", limit=2)
    finally:
        release.set()
        locker.join(timeout=2.0)

    with db.connect() as conn:
        restored_timeout = conn.scalar(text("SHOW statement_timeout"))
    assert restored_timeout == "30s"
