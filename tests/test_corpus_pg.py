"""语料导入和加载的集成测试（真实 PostgreSQL）。"""

import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest
from conftest import BLOCKS, TITLES
from sqlalchemy import insert, select, text, update

from margin.models import Block, BlockVector, Document, User
from margin.retrieval import Corpus

pytestmark = pytest.mark.integration

_spec = importlib.util.spec_from_file_location(
    "import_corpus", Path(__file__).parents[1] / "scripts" / "import_corpus.py")
import_corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(import_corpus)


@pytest.fixture
def corpus_files(tmp_path):
    """和真实语料同样格式的两个文件：段落 JSONL 和文档清单。"""
    blocks = tmp_path / "blocks.jsonl"
    blocks.write_text(
        "".join(json.dumps(b | {"section_id": "s001"}, ensure_ascii=False) + "\n" for b in BLOCKS),
        encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"documents": {"items": {
        key: {"path": f"data/markdown/{title}.md"} for key, title in TITLES.items()}}}),
        encoding="utf-8")
    return blocks, manifest


def test_import_again_keeps_uploads_and_copies_vectors(db, corpus_files):
    """重复运行导入脚本：公共文档不会多出一份，缺的向量会补上，用户上传的文件不会被清掉。"""
    vector = np.eye(1024, dtype=np.float32)[0]
    with db.begin() as conn:
        conn.execute(text("DELETE FROM block_vectors"))
        conn.execute(insert(BlockVector), [
            {"block_id": b["block_id"], "doc_id": b["doc_id"], "embedding": vector}
            for b in BLOCKS[1:]])
        conn.execute(insert(Document).values(
            owner_id=1, doc_key="u1", title="我的文件", scope="library", status="ready"))

    first = import_corpus.import_corpus(db, *corpus_files)
    with db.begin() as conn:  # 第一次导入时缺的那条向量，后来补上了
        conn.execute(insert(BlockVector).values(
            block_id=BLOCKS[0]["block_id"], doc_id=BLOCKS[0]["doc_id"], embedding=vector))
    second = import_corpus.import_corpus(db, *corpus_files)

    assert first == {"documents": 3, "blocks": 4, "without_vector": 1}
    assert second == {"documents": 0, "blocks": 0, "without_vector": 0}
    with db.connect() as conn:
        assert conn.scalar(select(Document.title).where(Document.owner_id == 1)) == "我的文件"


def test_corpus_loads_only_the_public_version_in_use(db, corpus_files):
    """库里同时有没启用的新版和用户上传的文件：worker 只加载正在用的公共版本，
    内容和直接读 JSONL 一样；启用新版后换一个索引缓存目录，不会拿旧索引配新段落。"""
    import_corpus.import_corpus(db, *corpus_files)
    with db.begin() as conn:
        new_id = conn.scalar(insert(Document).values(
            doc_key="yi_bond", version=2, title="新版", scope="public", status="ready",
        ).returning(Document.id))
        other = conn.scalar(insert(User).values(username="other").returning(User.id))
        upload_id = conn.scalar(insert(Document).values(
            owner_id=other, doc_key="u9", is_active=True, title="别人的文件",
            scope="library", status="ready").returning(Document.id))
        conn.execute(insert(Block), [
            {"document_id": new_id, "block_id": "yi_bond_b0001", "ordinal": 0, "text": "新版原文"},
            {"document_id": upload_id, "block_id": "u9_b0001", "ordinal": 0, "text": "私人内容"}])

    corpus = Corpus.load(db)

    fields = ["doc_id", "block_id", "text", "section_path", "has_table"]
    assert [[b[f] for f in fields] for b in corpus.blocks] == [[b[f] for f in fields]
                                                               for b in BLOCKS]
    assert corpus.titles == TITLES

    with db.begin() as conn:  # 切换：先关旧版，再开新版
        conn.execute(update(Document).where(Document.id == corpus.document_ids["yi_bond"])
                     .values(is_active=False))
        conn.execute(update(Document).where(Document.id == new_id).values(is_active=True))
    switched = Corpus.load(db)
    assert switched.by_id["yi_bond_b0001"]["text"] == "新版原文"
    assert switched.fingerprint != corpus.fingerprint
