r"""把公共语料（段落 JSONL + 文档清单）导入 PostgreSQL 的 documents 和 blocks 表。

用法（先执行迁移，再导入向量 scripts/import_vectors.py）：
    conda run -n margin --no-capture-output python scripts/import_corpus.py \
        <blocks.jsonl> <manifest.json>

向量不重新计算，按段落编号从旧表 block_vectors 拷贝过来。
库里已有的文档直接跳过，所以可以重复运行；也绝不清空整张表，否则会把用户上传的文件一起删掉。
导入完顺便建好 BM25 索引的缓存（几分钟），worker 启动时直接加载。
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from psycopg.types.json import Jsonb
from sqlalchemy import Engine, text

from margin.assembly import build_retriever
from margin.db import get_engine
from margin.settings import get_settings


def import_corpus(engine: Engine, blocks_path: Path, manifest_path: Path) -> dict[str, int]:
    """返回新导入了几份文档 documents、几段 blocks，以及库里还有几段没有向量 without_vector。"""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))["documents"]["items"]
    # 标题 = 原文件名（不含扩展名）。它参与 BM25 打分，要和自训模型训练时的语料一致
    titles = {doc_key: Path(item["path"]).stem for doc_key, item in manifest.items()}

    # 全部放在一个事务里：中途出错整体回滚，不会留下只有一半段落的文档
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TEMP TABLE incoming (file_row int, doc_key text, title text, block_id text,"
            " ordinal int, body text, section_id text, section_path jsonb, has_table boolean)"
            " ON COMMIT DROP"))
        cursor = conn.connection.cursor()  # 批量导入协议 COPY 只有 psycopg 的游标支持
        ordinals: dict[str, int] = {}
        with (
            blocks_path.open(encoding="utf-8") as lines,
            cursor.copy("COPY incoming FROM STDIN") as copy,
        ):
            for file_row, line in enumerate(lines):
                block = json.loads(line)
                doc_key = block["doc_id"]
                # 文件里的先后就是原文顺序（个别文档的 char_start 有重复，不能拿来排序）
                ordinals[doc_key] = ordinals.get(doc_key, -1) + 1
                # 清单里没有这份文档时 titles 报 KeyError，整体回滚：说明两个文件不配套
                copy.write_row((
                    file_row, doc_key, titles[doc_key], block["block_id"], ordinals[doc_key],
                    block["text"], block["section_id"], Jsonb(block["section_path"]),
                    block["has_table"]))

        # 文档编号按文件里的先后分配：语料按它排序，决定了 BM25 分数相同时谁排在前面
        conn.execute(text(
            "CREATE TEMP TABLE fresh ON COMMIT DROP AS"
            " SELECT doc_key, title, min(file_row) AS first_row FROM incoming i"
            " WHERE NOT EXISTS (SELECT 1 FROM documents d"
            "   WHERE d.owner_id IS NULL AND d.doc_key = i.doc_key)"
            " GROUP BY doc_key, title"))
        documents = conn.execute(text(
            "INSERT INTO documents (doc_key, version, is_active, title, scope, status)"
            " SELECT doc_key, 1, true, title, 'public', 'ready' FROM fresh ORDER BY first_row"
        )).rowcount
        blocks = conn.execute(text(
            "INSERT INTO blocks (document_id, block_id, ordinal, text, section_id, section_path,"
            "   has_table)"
            " SELECT d.id, i.block_id, i.ordinal, i.body, i.section_id, i.section_path, i.has_table"
            " FROM incoming i JOIN fresh USING (doc_key)"
            " JOIN documents d ON d.doc_key = i.doc_key AND d.owner_id IS NULL"
        )).rowcount
        # 旧表的向量是按第 1 版的段落算的，只能补给第 1 版。
        # 先导入文档、后导入向量也没关系：重跑一次就补上
        old_public = "d.id = b.document_id AND d.owner_id IS NULL AND d.version = 1"
        conn.execute(text(
            "UPDATE blocks b SET embedding = v.embedding FROM documents d, block_vectors v"
            f" WHERE {old_public} AND b.embedding IS NULL AND v.block_id = b.block_id"))
        without_vector = conn.scalar(text(
            "SELECT count(*) FROM blocks b, documents d"
            f" WHERE {old_public} AND b.embedding IS NULL"))
    return {"documents": documents, "blocks": blocks, "without_vector": without_vector}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("blocks_path", type=Path, help="段落 JSONL，一行一段")
    parser.add_argument("manifest_path", type=Path, help="文档清单 manifest.json")
    args = parser.parse_args()

    started = time.monotonic()
    counts = import_corpus(get_engine(), args.blocks_path, args.manifest_path)
    print(f"导入 {counts['documents']} 份文档、{counts['blocks']} 段，"
          f"耗时 {time.monotonic() - started:.1f}s")
    if counts["without_vector"]:
        print(f"注意：{counts['without_vector']} 段没有向量，只能用关键词搜到")
    started = time.monotonic()
    build_retriever(get_settings())
    print(f"BM25 索引缓存就绪，耗时 {time.monotonic() - started:.1f}s")


if __name__ == "__main__":
    main()
