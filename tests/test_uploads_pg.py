"""上传的文件参与检索、删除和到期的集成测试（真实 PostgreSQL）。"""

import os
from datetime import UTC, datetime, timedelta

import pytest
from conftest import BLOCKS, TITLES
from sqlalchemy import func, insert, select, update

from margin.harness.tools import build_registry
from margin.lease import cancel_unconfirmed
from margin.models import Attempt, Block, Document, Event, Run, Step, User
from margin.retrieval import Corpus, HybridRetriever
from margin.retrieval.dense import RetrievalTimeout
from margin.retrieval.uploads import DocumentsGone, load_uploads
from margin.runs import create_run
from margin.settings import get_settings
from margin.uploads import clean, clean_orphans
from margin.worker import _only

pytestmark = pytest.mark.integration


def add_upload(db, owner_id: int = 1, text: str = "星海科技营业收入 88.8 亿元", **values) -> int:
    with db.begin() as conn:
        document_id = conn.scalar(insert(Document).values(**{
            "owner_id": owner_id, "doc_key": f"upload_{owner_id}", "title": "星海科技募集说明书",
            "name": "星海科技募集说明书", "scope": "temp", "status": "embedding",
            "expires_at": datetime.now(UTC) + timedelta(days=7), **values}).returning(Document.id))
        conn.execute(insert(Block).values(
            document_id=document_id, block_id=f"upload_{owner_id}_b0001", ordinal=0, text=text,
            section_id="s001", section_path=["第一节"],
            regions=[{"page": 3, "bbox": [0, 0, 1, 1]}]))
    return document_id


@pytest.fixture
def public():
    corpus = Corpus([{**block} for block in BLOCKS], TITLES,
                    document_ids={key: -no for no, key in enumerate(TITLES, 1)}, fingerprint="f")
    return corpus, HybridRetriever.create(corpus)


def test_upload_is_searched_only_when_chosen(db, public):
    """选了上传的文件：搜得到、读得到，点引用能翻到原页；同时选的公共文档分数和平时一样。
    没选的公共文档读不到；大家共用的索引不能因此多出私人内容。"""
    corpus, retriever = public
    document_id = add_upload(db)
    key = next(iter(TITLES))

    mine, search = _only(db, 1, corpus, retriever, [document_id, corpus.document_ids[key]])

    [first] = [row for row in search.search_docs("星海科技的营业收入")["results"]
               if row["doc_id"] == "upload_1"]
    assert first["best_block_id"] == "upload_1_b0001"
    registry = build_registry({"question": "q", "answer_format": "text"}, mine, search)
    registry.execute("search_docs", '{"query": "星海科技营业收入"}')
    read = registry.execute("read_section",
                            '{"doc_id": "upload_1", "block_id": "upload_1_b0001"}')
    assert "88.8" in str(read)
    assert mine.source_of("upload_1", "upload_1_b0001")["document_id"] == document_id
    title = TITLES[key]
    assert (search.search_in_document(key, title)
            == retriever.scoped([key]).search_in_document(key, title))
    assert set(search.doc_rows) == {key, "upload_1"}
    assert set(retriever.doc_rows) == set(TITLES)
    assert not any("星海" in word for word in retriever.bm25.vocab)
    # 确认清单时可以加上一份上传的文件，前后算同一批语料，不能当成换了版本停下来
    assert mine.fingerprint == corpus.fingerprint


def test_upload_is_searchable_by_keyword_while_vector_service_is_down(db, public):
    """页面在补向量之前就说可以提问：向量服务连不上时要用关键词搜，不能整次搜索报错。"""
    class Down:
        engine, embedder, timeout = None, None, 30

    corpus, retriever = public
    retriever.dense = Down()
    document_id = add_upload(db)
    _, search = _only(db, 1, corpus, retriever, [document_id])

    def fail(*_):
        raise RetrievalTimeout("连不上")

    search.dense.search = fail
    [found] = search.search_docs("星海科技的营业收入")["results"]
    assert found["doc_id"] == "upload_1"


@pytest.mark.parametrize("case", ["别人的", "到期", "正在删除", "还没解析完"])
def test_unusable_upload_stops_the_run(db, public, case):
    """领取任务时再查一次：提交以后文件可能到期、被删，编号也可能是别人的。"""
    corpus, retriever = public
    owner = 1
    values = {}
    if case == "别人的":
        with db.begin() as conn:
            owner = conn.scalar(insert(User).values(username="other").returning(User.id))
    elif case == "到期":
        values = {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
    else:
        values = {"status": "deleting" if case == "正在删除" else "parsing"}
    document_id = add_upload(db, owner, **values)

    with pytest.raises(DocumentsGone):
        _only(db, 1, corpus, retriever, [document_id])
    if owner != 1:
        assert load_uploads(db, owner, [document_id]).blocks  # 本人可以


# ---------------------------------------------------------------- 删除和到期


@pytest.fixture
def uploads_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "upload_dir", tmp_path)
    (tmp_path / "1").mkdir()
    return tmp_path


def add_file(db, uploads_dir, **values) -> int:
    document_id = add_upload(db, file_path="1/a.pdf", **values)
    (uploads_dir / "1" / "a.pdf").write_bytes(b"%PDF-")
    return document_id


def finished_run(db, document_id: int, status: str = "completed") -> int:
    """一道读过上传文件的题：步骤、事件、上下文里都有原文；另外读过一份公共文档。"""
    run_id, _ = create_run(db, 1, f"key-{status}", "营业收入是多少？", None, None, "m",
                           document_ids=[document_id])
    mine = {"ok": True, "data": {"doc_id": "upload_1", "text": "星海科技营业收入 88.8 亿元"}}
    public = {"ok": True, "data": {"doc_id": "yi_bond", "text": "公开的原文"}}
    quote = {"ok": True, "data": {"doc_id": "upload_1", "matched_text": "营业收入 88.8 亿元"}}
    found = {"ok": True, "data": {"query": "收入", "results": [
        {"doc_id": "upload_1", "preview": "星海科技营业收入 88.8 亿元"},
        {"doc_id": "yi_bond", "preview": "公开的原文"}]}}
    # 模型把文档编号错写进搜索的参数里：报错的结果里也有这个编号
    wrong = {"ok": False, "error": "bad_args", "detail": 'doc_id="upload_1" 不是这个工具的参数',
             "doc_id": "upload_1"}
    evidence = {"evidence": [{"doc_id": "upload_1", "match": "营业收入 88.8 亿元",
                              "before": "前面一大段原文", "after": "后面一大段原文"}]}
    with db.begin() as conn:
        attempt_id = conn.scalar(update(Attempt).where(Attempt.run_id == run_id).values(
            status=status, context={"messages": ["星海科技营业收入 88.8 亿元"]},
            final={"name": "research", "items": [evidence], "sources": evidence["evidence"]})
            .returning(Attempt.id))
        conn.execute(update(Run).where(Run.id == run_id).values(status="completed"))
        for no, (tool, result) in enumerate([("read_section", mine), ("read_section", public),
                                             ("cite", quote), ("search_docs", found),
                                             ("search_docs", wrong),
                                             ("evidence", {"ok": True, "data": evidence})]):
            conn.execute(insert(Step).values(attempt_id=attempt_id, step_no=no, tool_name=tool,
                                             arguments="{}", result=result, turn=no,
                                             llm_ms=0, prompt_tokens=0, completion_tokens=0))
            conn.execute(insert(Event).values(
                run_id=run_id, seq=100 + no, type="step",
                payload={"step_no": no, "tool_name": tool, "result": result}))
        conn.execute(insert(Event).values(run_id=run_id, seq=200, type="attempt_finished",
                                          payload={"final": {"items": [evidence]}}))
    return run_id


def test_deleted_file_leaves_no_source_text_behind(db, client, uploads_dir):
    """用户删除文件：马上搜不到、打不开；清理以后文件、段落没了，任务里读到的整段原文、引用的前后文也没了。
    引用的短句和读公共文档的内容要留着，历史回答还能看。"""
    document_id = add_file(db, uploads_dir)
    run_id = finished_run(db, document_id)

    assert client.delete(f"/documents/{document_id}").status_code == 204
    assert client.get("/documents").json() == []
    assert client.get(f"/documents/{document_id}/file").status_code == 404
    clean(db, uploads_dir)

    assert list((uploads_dir / "1").iterdir()) == []
    with db.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Document)) == 0
        assert conn.scalar(select(func.count()).select_from(Block)) == 0
        steps = conn.execute(select(Step.result).order_by(Step.step_no)).scalars().all()
        events = conn.execute(select(Event.payload).where(Event.type == "step")
                              .order_by(Event.seq)).scalars().all()
        assert conn.scalar(select(Attempt.context)) is None
        final = conn.scalar(select(Attempt.final))
        finished = conn.scalar(select(Event.payload).where(Event.type == "attempt_finished"))
    for results in (steps, [e["result"] for e in events]):
        assert [r["ok"] for r in results] == [False, True, True, True, False, True]
        assert results[0]["error"] == "file_deleted"
        assert [r["doc_id"] for r in results[3]["data"]["results"]] == ["yi_bond"]
    assert [e["step_no"] for e in events] == [0, 1, 2, 3, 4, 5]
    for kept in (str(steps[5]), str(events[5]), str(final), str(finished)):
        assert "营业收入 88.8 亿元" in kept
        assert "一大段原文" not in kept
    assert client.get(f"/runs/{run_id}").json()["documents_gone"]  # 页面据此说明不能追问
    follow_up = client.post("/runs", json={"question": "那净利润呢？", "conversation_id": run_id},
                            headers={"Idempotency-Key": "again"})
    assert follow_up.status_code == 409
    assert "请新建对话" in follow_up.json()["detail"]


def test_file_in_use_or_of_others_cannot_be_deleted(db, client, make_client, uploads_dir):
    """任务正在读这份文件时不能删；别人的文件不能删，也不说它存在。"""
    document_id = add_file(db, uploads_dir)
    finished_run(db, document_id, status="waiting")

    assert client.delete(f"/documents/{document_id}").status_code == 409
    assert make_client("other").delete(f"/documents/{document_id}").status_code == 404
    assert client.get("/documents").json()[0]["id"] == document_id


def test_expired_file_is_cleaned_after_the_running_task_ends(db, uploads_dir):
    """到期时还有任务在跑：文件和段落先删，任务里的原文等它结束再抹。
    先抹的话，它接着写进来的步骤又会带上原文。"""
    document_id = add_file(db, uploads_dir)
    run_id = finished_run(db, document_id, status="running")
    with db.begin() as conn:
        conn.execute(update(Document).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))

    clean(db, uploads_dir)
    with db.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Block)) == 0
        assert conn.scalar(select(Document.status)) == "deleting"
        assert "88.8" in str(conn.scalar(select(Step.result).where(Step.step_no == 0)))
    with db.begin() as conn:
        conn.execute(update(Attempt).where(Attempt.run_id == run_id).values(status="completed"))
    clean(db, uploads_dir)

    with db.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Document)) == 0
        assert "88.8" not in str(conn.scalar(select(Step.result).where(Step.step_no == 0)))


def test_waiting_research_ends_when_its_file_expires(db, client, uploads_dir):
    """等确认清单时文件到期了：这份调研做不下去，要自动取消，不然它占着名额，不能再开新的。"""
    document_id = add_file(db, uploads_dir)
    run_id = finished_run(db, document_id, status="waiting")
    with db.begin() as conn:
        conn.execute(update(Attempt).values(deadline_at=datetime.now(UTC) + timedelta(hours=20)))
    assert cancel_unconfirmed(db) == []
    with db.begin() as conn:
        conn.execute(update(Document).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))

    clean(db, uploads_dir)
    assert len(cancel_unconfirmed(db)) == 1
    clean(db, uploads_dir)

    [attempt] = client.get(f"/runs/{run_id}").json()["attempts"]
    assert (attempt["status"], attempt["error"]) == ("cancelled", "documents_gone")
    with db.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Document)) == 0


def test_orphan_files_are_removed_but_not_a_fresh_upload(db, uploads_dir):
    """改名以后没提交成功会留下没有记录的文件，要清掉；刚传上来、还没提交的看着也没有记录，不能删。"""
    add_file(db, uploads_dir)
    for name in ("b.pdf", "c.tmp", "new.pdf"):
        (uploads_dir / "1" / name).write_bytes(b"%PDF-")
    (uploads_dir / "1" / "a.parts").mkdir()
    for name in ("a.pdf", "a.parts", "b.pdf", "c.tmp"):
        os.utime(uploads_dir / "1" / name, (0, 0))

    clean_orphans(db, uploads_dir)

    assert sorted(p.name for p in (uploads_dir / "1").iterdir()) == ["a.parts", "a.pdf", "new.pdf"]
