"""向量检索（可选的第三路）：把查询变成向量，在 PostgreSQL（pgvector）里找语义最接近的 block。

BM25 只认字面，"营收增长" 和 "营业收入同比增加" 字面重合少；向量检索能补上这类语义相近的情况。

需要两样东西：
    1. embedding 服务：llama.cpp llama-server 的 /v1/embeddings（OpenAI 兼容）。搜索时给查询算向量，
       重建或上传文档时给段落算向量（embed_documents）
    2. PG 里 blocks 表的 embedding 列：每个 block 一个向量。第 1 版语料直接用 RC6-C 的索引
       rc6-local-qwen3emb06b-q8_0-v2，以后的版本用同一个模型现算
查询向量必须和建索引时同一套配置：同一个 Q8_0 GGUF、last-token 池化、L2 归一化，
查询格式见 embed_query。
没有配置时，HybridRetriever 会自动跳过这一路。

为什么用精确检索、不建 HNSW 索引（D15）：
    1.76 万条向量，PG 顺序扫一遍算余弦距离约 40ms，比一次模型调用（秒级）小两个数量级。
    HNSW 是近似检索，ef_search 设小了会漏结果（pgvector 默认 40，而我们一次要 256 条）。
    精确检索没有参数要调，结果也最稳定；语料到几十万块时再加索引。
"""

from __future__ import annotations

import copy
import math
import time

import httpx
import psycopg
from sqlalchemy import Engine, any_, select, text
from sqlalchemy.exc import DBAPIError

from ..llm.client import LLMTimeout, _install_deadline_backend, call_deadline
from ..models import Block

# 向量检索（算查询向量 + PG pgvector 精确扫描）共享同一个 30 秒端到端截止时间（PLAN §5.2，M4-3）
RETRIEVAL_TIMEOUT_SECONDS = 30.0


# embedding 服务只有临时网络/超时或网关忙（408/429/5xx）才转成 tool_timeout；401/404 配置错原样暴露
RETRYABLE_EMBED_STATUS = {408, 429, 500, 502, 503, 504}


class RetrievalTimeout(Exception):
    """向量检索（embedding 服务或 PG 向量扫描）超过 30 秒预算，交由上层工具转成可重试错误。"""

# Qwen3-Embedding 要求查询带指令前缀（文档侧不带），否则召回质量明显下降。
# 拼接方式照抄 RC6-C（afacpt.harness.local_embedding）：指令 + 一个空格 + 查询。
# 少一个空格，token 序列就不同，向量会和训练环境有细微偏差。
QUERY_INSTRUCTION = (
    "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
)


class EmbeddingClient:
    def __init__(
        self, base_url: str, model: str, timeout: float = RETRIEVAL_TIMEOUT_SECONDS
    ) -> None:
        self.model = model
        self.timeout = timeout
        self.http = httpx.Client(
            base_url=base_url, timeout=httpx.Timeout(timeout, connect=min(10.0, timeout))
        )
        # 挂上 _DeadlineBackend：建连、滴水响应和外部 call_abort 均按统一截止时间与 0.5s 分片受控
        _install_deadline_backend(self.http)

    def embed_query(self, query: str) -> list[float]:
        return self._embed([f"{QUERY_INSTRUCTION} {query}"])[0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """给段落算向量（重建或上传文档时用）。段落只用正文，不带指令前缀，和旧索引一致。"""
        return self._embed(texts)

    def _embed(self, inputs: list[str]) -> list[list[float]]:
        response = self.http.post("/embeddings", json={"model": self.model, "input": inputs})
        response.raise_for_status()
        return [item["embedding"] for item in response.json()["data"]]


class DenseSearcher:
    def __init__(
        self,
        engine: Engine,
        embedder: EmbeddingClient,
        document_ids: dict[str, int],
        *,
        timeout: float = RETRIEVAL_TIMEOUT_SECONDS,
    ) -> None:
        self.engine = engine  # 连接从 Engine 的连接池里借，用完归还
        self.embedder = embedder
        # 只在内存语料加载的这些文档里找（见 Corpus.document_ids）；查到的编号换回文档名
        self.doc_keys = {document_id: key for key, document_id in document_ids.items()}
        self.timeout = timeout

    def scoped(self, doc_ids: set[str]) -> DenseSearcher:
        """只在这些文档里找。"""
        view = copy.copy(self)
        view.doc_keys = {id_: key for id_, key in self.doc_keys.items() if key in doc_ids}
        return view

    def search(self, query: str, limit: int) -> list[tuple[str, str, float]]:
        """返回 [(doc_id, block_id, 相似度), ...]，按相似度从高到低。

        cosine_distance 对应 pgvector 的 `<=>` 余弦距离（0 = 方向完全相同），相似度 = 1 - 距离。
        算查询向量与 PG 扫描共享同一个 30 秒预算：无论卡在 embedding 服务还是 PG 扫描，超时一律抛出
        RetrievalTimeout，由 ToolRegistry 转成可重试的 tool_timeout 返回给模型，不炸垮整次执行。
        """
        deadline = time.monotonic() + self.timeout
        try:
            with call_deadline(deadline, self.timeout):
                vector = self.embedder.embed_query(query)
            distance = Block.embedding.cosine_distance(vector)
            stmt = (
                select(Block.document_id, Block.block_id, 1 - distance)
                # = ANY(数组) 只占一个参数；IN 会按文档数展开成几百个参数
                .where(Block.document_id == any_(list(self.doc_keys)),
                       Block.embedding.is_not(None))
                .order_by(distance)
                .limit(limit)
            )
            with self.engine.begin() as conn:
                # 在借出连接并通过 pre_ping 之后重算剩余毫秒，把借连接耗时一并纳进总 30 秒预算
                remaining_ms = math.ceil((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise RetrievalTimeout(f"dense retrieval exceeded {self.timeout}s budget")
                # SET LOCAL 只作用于当前短事务，结束归还连接池时自动恢复默认超时，不污染后续连接
                conn.execute(text(f"SET LOCAL statement_timeout = {int(remaining_ms)}"))
                rows = conn.execute(stmt).all()
        except (
            LLMTimeout,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ) as exc:
            raise RetrievalTimeout(
                f"embedding service timed out or unreachable ({type(exc).__name__})"
            ) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in RETRYABLE_EMBED_STATUS:
                raise RetrievalTimeout(
                    f"embedding service returned HTTP {exc.response.status_code}"
                ) from exc
            raise
        except DBAPIError as exc:
            if isinstance(exc.orig, psycopg.errors.QueryCanceled):
                raise RetrievalTimeout(f"vector search timed out after {self.timeout}s") from exc
            raise
        return [(self.doc_keys[document_id], block_id, float(similarity))
                for document_id, block_id, similarity in rows]
