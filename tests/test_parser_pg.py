"""解析上传文件的集成测试（真实 PostgreSQL）。MinerU 和向量服务用假的，PDF 是测试里现拼的。"""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, insert, select, update

from margin.ingest import parser
from margin.models import Block, Document, User
from margin.settings import get_settings

pytestmark = pytest.mark.integration

TEXT = "This page has a real text layer."


def make_pdf(pages: list[str]) -> bytes:
    """最简单的 PDF，每页一行英文；空字符串就是没有文字层的扫描页。"""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Count {len(pages)} /Kids "
               f"[{' '.join(f'{4 + 2 * i} 0 R' for i in range(len(pages)))}] >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objects += [f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} "
                    "0 R /Resources << /Font << /F1 3 0 R >> >> >>",
                    f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"]
    body, offsets = "%PDF-1.4\n", []
    for no, content in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{no} 0 obj\n{content}\nendobj\n"
    table = "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    return (f"{body}xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}trailer\n"
            f"<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{len(body)}\n%%EOF").encode()


class FakeMinerU:
    """每页返回一段“第 n 页，金额 n00 元”。down：前几次调用当作服务连不上。"""

    def __init__(self, down: int = 0) -> None:
        self.down = down
        self.calls: list[tuple[int, int]] = []

    def parse(self, pdf, first, last, deadline):
        if self.down:
            self.down -= 1
            raise httpx.ConnectError("连不上")
        self.calls.append((first, last))
        return [{"page_idx": no - 1, "blocks": [
            {"type": "paragraph_title", "bbox": [0.1, 0.1, 0.9, 0.2],
             "content": [{"type": "text", "content": f"第{no}章 情况"}]},
            {"type": "text", "bbox": [0.1, 0.2, 0.9, 0.3],
             "content": [{"type": "text", "content": f"第 {no} 页，金额 {no}00 元。" * 40}]},
        ]} for no in range(first, last + 1)]


class FakeEmbedder:
    def embed_documents(self, texts):
        return [[1.0] + [0.0] * 1023 for _ in texts]


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "upload_dir", tmp_path)
    monkeypatch.setattr(get_settings(), "mineru_base_url", "http://mineru")
    monkeypatch.setattr(parser, "BATCH_PAGES", 2)
    return tmp_path


def upload(client, pages: list[str], name: str = "募集说明书.pdf") -> int:
    response = client.post("/documents", files={"file": (name, make_pdf(pages))})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def blocks_of(db, document_id: int):
    with db.connect() as conn:
        return conn.execute(select(Block).where(Block.document_id == document_id)
                            .order_by(Block.ordinal)).all()


def test_uploaded_pdf_becomes_searchable_and_scanned_numbers_are_marked(db, client, uploads):
    """上传 → 解析 → 可以选。扫描页上的数字只读了一遍，要标出来，不能当成可靠的写进初稿。"""
    document_id = upload(client, [TEXT, TEXT, "", TEXT, TEXT])
    mineru = FakeMinerU()

    parser.process(db, parser.claim(db, uploads), mineru, FakeEmbedder())

    [shown] = client.get("/documents").json()
    assert (shown["id"], shown["title"], shown["mine"]) == (document_id, "募集说明书", True)
    assert (shown["status"], shown["parsed_pages"], shown["pages"]) == ("ready", 5, 5)
    # 每批多带上前一页，MinerU 才看得出跨页的表；多带的那一页不能重复写进来
    assert mineru.calls == [(1, 2), (2, 4), (4, 5)]
    blocks = blocks_of(db, document_id)
    assert [b.regions[0]["page"] for b in blocks] == [1, 2, 3, 4, 5]
    assert [b.from_scan for b in blocks] == [False, False, True, False, False]
    assert blocks[0].block_id == f"upload_{document_id}_b0001"
    assert all(b.embedding is not None for b in blocks)
    assert parser.claim(db, uploads) is None  # 做完了，不会再被领走


def test_next_parser_continues_from_finished_batches(db, client, uploads):
    """解析到一半进程死了：接手的人从做完的那一批往后接着做，段落不重复。"""
    document_id = upload(client, [TEXT] * 5)

    class Dies(FakeMinerU):
        def parse(self, pdf, first, last, deadline):
            if last > 4:
                raise KeyboardInterrupt  # 和进程死掉一样：什么都来不及收拾
            return super().parse(pdf, first, last, deadline)

    with pytest.raises(KeyboardInterrupt):
        parser.process(db, parser.claim(db, uploads), Dies(), FakeEmbedder())
    assert parser.claim(db, uploads) is None  # 租约没到期，别人还不能接手
    expire_lease(db, document_id)
    second = FakeMinerU()
    parser.process(db, parser.claim(db, uploads), second, FakeEmbedder())

    assert second.calls == [(4, 5)]
    assert [b.regions[0]["page"] for b in blocks_of(db, document_id)] == [1, 2, 3, 4, 5]


def test_parser_that_wakes_up_after_takeover_writes_nothing(db, client, uploads):
    """卡住很久的旧进程醒来：文档已经归别人，它不能再写段落、也不能改状态。"""
    document_id = upload(client, [TEXT] * 2)
    old = parser.claim(db, uploads)
    expire_lease(db, document_id)
    new = parser.claim(db, uploads)

    parser.process(db, old, FakeMinerU(), FakeEmbedder())
    assert blocks_of(db, document_id) == []
    parser.process(db, new, FakeMinerU(), FakeEmbedder())
    parser.process(db, old, FakeMinerU(), FakeEmbedder())

    assert len(blocks_of(db, document_id)) == 2
    assert client.get("/documents").json()[0]["status"] == "ready"


def test_document_waits_when_parsing_service_is_down(db, client, uploads):
    """服务器连不上不算解析失败：文档留着，页面说明原因，恢复后自动做完。"""
    document_id = upload(client, [TEXT] * 2)
    mineru = FakeMinerU(down=1)

    parser.process(db, parser.claim(db, uploads), mineru, FakeEmbedder())
    [shown] = client.get("/documents").json()
    assert (shown["status"], shown["error"]) == ("parsing", "service_unavailable")
    assert parser.claim(db, uploads) is None  # 过一会儿再试，不是马上又试

    expire_lease(db, document_id)
    parser.process(db, parser.claim(db, uploads), mineru, FakeEmbedder())
    [shown] = client.get("/documents").json()
    assert (shown["status"], shown["error"]) == ("ready", None)


def test_failing_old_files_do_not_starve_a_new_upload(db, client, uploads):
    """两份旧文件的向量服务一直连不上，轮流重试：刚上传的要先做，不能一直排在后面。"""
    old = [upload(client, [TEXT]), upload(client, [TEXT])]
    for document_id in old:
        parser.process(db, parser.claim(db, uploads), FakeMinerU(down=1), FakeEmbedder())
        expire_lease(db, document_id)
    new = upload(client, [TEXT])
    with db.begin() as conn:  # 它已经等了 10 秒，期间旧文件又各试过一次
        conn.execute(update(Document).where(Document.id == new)
                     .values(created_at=func.now() - timedelta(seconds=10)))
    assert parser.claim(db, uploads).id == new


def test_half_done_file_goes_before_later_uploads_after_a_crash(db, client, uploads):
    """解析进程中途被杀：接手后先把做到一半的做完，不能让后上传的都排到它前面。"""
    first = upload(client, [TEXT])
    parser.claim(db, uploads)
    upload(client, [TEXT])
    expire_lease(db, first)
    assert parser.claim(db, uploads).id == first


def test_without_a_vector_service_the_file_is_ready_for_keyword_search(db, client, uploads):
    """没有配置向量服务：解析完就算做完，不能一直重试、页面一直转。"""
    document_id = upload(client, [TEXT])
    parser.process(db, parser.claim(db, uploads), FakeMinerU(), None)
    [shown] = client.get("/documents").json()
    assert (shown["id"], shown["status"]) == (document_id, "ready")


@pytest.mark.parametrize(("content", "error"), [
    (make_pdf(["", "", TEXT]), "scanned"),
    (make_pdf([TEXT] * 601), "too_many_pages"),
    (b"%PDF-1.4 broken", "unreadable"),
], ids=["scanned", "too_many_pages", "unreadable"])
def test_unsupported_pdf_is_refused_before_using_the_gpu(db, client, uploads, content, error):
    client.post("/documents", files={"file": ("a.pdf", content)})
    mineru = FakeMinerU()

    parser.process(db, parser.claim(db, uploads), mineru, FakeEmbedder())

    [shown] = client.get("/documents").json()
    assert (shown["status"], shown["error"], mineru.calls) == ("failed", error, [])


def test_upload_limits(db, client, make_client, uploads):
    """不是 PDF、份数满了都要当场拒绝，不留下没用的文件；别人看不到我上传的。"""
    refused = client.post("/documents", files={"file": ("a.pdf", b"PK\x03\x04 word")})
    assert (refused.status_code, refused.json()["detail"]) == (422, "只能上传 PDF 文件")
    with db.begin() as conn:
        owner = conn.scalar(select(User.id).where(User.username == "dev"))
        conn.execute(insert(Document), [
            {"owner_id": owner, "doc_key": f"u{i}", "title": "a", "name": "a", "scope": "library",
             "status": "ready"} for i in range(19)])
    upload(client, [TEXT])
    full = client.post("/documents", files={"file": ("a.pdf", make_pdf([TEXT]))})

    assert full.status_code == 422
    assert "20 份" in full.json()["detail"]
    assert len(list(uploads.rglob("*.*"))) == 1
    assert make_client("other").get("/documents").json() == []


def expire_lease(db, document_id: int) -> None:
    with db.begin() as conn:
        conn.execute(update(Document).where(Document.id == document_id)
                     .values(lease_until=func.now() - timedelta(seconds=1)))
