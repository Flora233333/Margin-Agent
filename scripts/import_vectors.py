"""把 RC6-C 的向量索引（Chroma）原样导入 PostgreSQL，写进第 1 版公共文档的段落里。只需运行一次。

用法（先运行 scripts/import_corpus.py，库里要已经有这些段落）：
    conda run -n margin --no-capture-output python scripts/import_vectors.py <chroma 目录>
    例：... scripts/import_vectors.py .cache/chroma/rc6-local-qwen3emb06b-q8_0-v2/chroma

为什么导入而不是重新计算：文档向量是 RC6-C 训练 / 评测时用的那一份（服务器 GPU 建库），
原样搬过来，检索结果才和训练环境一致；CPU 上重算 1.76 万块要几十个小时。
这些向量是按第 1 版的段落算的，以后重新切段的版本由 scripts/rebuild_documents.py 自己算。
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Iterable

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

from margin.settings import get_settings


def import_vectors(conn: psycopg.Connection, vectors: Iterable[tuple[str, np.ndarray]]) -> int:
    """按段落编号写进第 1 版公共文档，返回写了几段。重复运行结果一样。"""
    register_vector(conn)  # 让 psycopg 能把 numpy 数组按 vector 类型写入
    conn.execute("CREATE TEMP TABLE incoming (block_id text, embedding vector) ON COMMIT DROP")
    # COPY 是 PG 的批量导入协议，比逐行 INSERT 快一两个数量级
    with conn.cursor().copy(
        "COPY incoming (block_id, embedding) FROM STDIN WITH (FORMAT BINARY)"
    ) as copy:
        copy.set_types(["text", "vector"])
        for block_id, vector in vectors:
            copy.write_row((block_id, np.asarray(vector, dtype=np.float32)))
    return conn.execute(
        "UPDATE blocks b SET embedding = i.embedding FROM incoming i, documents d"
        " WHERE b.block_id = i.block_id AND d.id = b.document_id"
        "   AND d.owner_id IS NULL AND d.version = 1").rowcount


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("chroma_path", help="Chroma 持久化目录（里面有 chroma.sqlite3）")
    args = parser.parse_args()

    import chromadb  # 只有这里用到，装在可选的 dense 组里

    collection = chromadb.PersistentClient(path=args.chroma_path).get_collection(
        "afacpt_canonical_blocks_v1")
    data = collection.get(include=["embeddings"])
    print(f"从 Chroma 读出 {len(data['ids'])} 条向量")

    started = time.monotonic()
    # with 块正常结束时 psycopg 自动提交事务；中途出错则整体回滚
    with psycopg.connect(get_settings().database_url) as conn:
        count = import_vectors(conn, zip(data["ids"], data["embeddings"], strict=True))
    print(f"写进 {count} 段，耗时 {time.monotonic() - started:.1f}s")


if __name__ == "__main__":
    main()
