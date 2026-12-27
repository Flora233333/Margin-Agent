"""文档接口的集成测试（真实 PostgreSQL）：谁能打开哪份文件。"""

import pytest
from sqlalchemy import insert, select

from margin.models import Document, User
from margin.settings import get_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def files(tmp_path, monkeypatch):
    """公共目录和上传目录各放一个文件，返回上传目录。"""
    for name in ("public", "uploads"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.pdf").write_bytes(f"%PDF-{name}".encode())
    monkeypatch.setattr(get_settings(), "public_files_dir", tmp_path / "public")
    monkeypatch.setattr(get_settings(), "upload_dir", tmp_path / "uploads")
    return tmp_path


def add(db, **values) -> int:
    defaults = {"doc_key": "a", "title": "a", "scope": "public", "status": "ready",
                "file_path": "a.pdf"}
    with db.begin() as conn:
        return conn.scalar(insert(Document).values({**defaults, **values}).returning(Document.id))


def test_public_pdf_can_be_read_in_ranges_but_old_version_has_none(db, client, files):
    """PDF 阅读器按段取：带 Range 头要返回 206 和那一段，否则几十 MB 的年报要整份下载。"""
    public = add(db)
    old = add(db, version=2, file_path=None)

    part = client.get(f"/documents/{public}/file", headers={"Range": "bytes=0-4"})

    assert (part.status_code, part.content) == (206, b"%PDF-")
    assert part.headers["content-type"] == "application/pdf"
    assert client.get(f"/documents/{old}/file").status_code == 404


def test_user_cannot_open_another_users_upload(db, make_client, files):
    """换一个账号打开别人上传的文件：和不存在一样是 404；没登录是 401。"""
    owner, stranger = make_client("dev"), make_client("other")
    with db.connect() as conn:
        owner_id = conn.scalar(select(User.id).where(User.username == "dev"))
    mine = add(db, owner_id=owner_id, scope="library")

    assert owner.get(f"/documents/{mine}/file").content == b"%PDF-uploads"
    assert stranger.get(f"/documents/{mine}/file").status_code == 404
    assert make_client(login=False).get(f"/documents/{mine}/file").status_code == 401


def test_only_usable_named_documents_can_be_chosen_for_research(db, make_client):
    """深度调研的文档列表：停用的旧版、没有名字的法规、别人上传的都不能出现，否则确认清单时会被拒绝。"""
    owner, stranger = make_client("dev"), make_client("other")
    with db.connect() as conn:
        owner_id = conn.scalar(select(User.id).where(User.username == "dev"))
    current = add(db, version=2, is_active=True, name="某公司 2024 年年度报告", pages=214)
    add(db, version=1, name="某公司 2024 年年度报告")
    add(db, doc_key="law", is_active=True)
    mine = add(db, doc_key="u1", owner_id=owner_id, scope="library", name="自己上传的")

    assert [(row["id"], row["title"], row["pages"], row["mine"])
            for row in owner.get("/documents").json()] == [
        (current, "某公司 2024 年年度报告", 214, False), (mine, "自己上传的", None, True)]
    assert [row["id"] for row in stranger.get("/documents").json()] == [current]
