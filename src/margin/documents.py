"""文档：谁能看哪些文档，原始 PDF 在哪里。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, Engine, func, or_, select

from .models import Document
from .settings import Settings


class DocumentNotFound(Exception):
    """文档不存在，或者不是这个用户能看的（两种情况对外一样，不透露别人有没有这份文件）。"""


def visible_to(user_id: int) -> ColumnElement[bool]:
    """查询条件：公共文档，或者这个用户自己上传的。"""
    return or_(Document.owner_id.is_(None), Document.owner_id == user_id)


def searchable() -> ColumnElement[bool]:
    """查询条件：现在能搜到。公共文档看是不是当前版本；上传的，关键词能搜了就算（向量可以还在补）。"""
    uploaded = Document.owner_id.is_not(None) & Document.status.in_(["embedding", "ready"])
    return or_(Document.is_active, uploaded & or_(
        Document.expires_at.is_(None), Document.expires_at > func.now()))


def list_named(engine: Engine, user_id: int) -> list[dict[str, Any]]:
    """深度调研可以选的文档。库里的法规没有起名字，也不是哪家公司的文件，不列出来。"""
    with engine.connect() as conn:
        rows = conn.execute(
            select(Document.id, Document.name.label("title"), Document.pages)
            .where(visible_to(user_id), searchable(), Document.name.is_not(None))
            .order_by(Document.name)
        ).mappings().all()
    return [dict(row) for row in rows]


def pdf_path(engine: Engine, settings: Settings, user_id: int, document_id: int) -> Path:
    """这份文档的 PDF 在磁盘上的位置。旧版语料没有对应的 PDF，也按不存在处理。"""
    with engine.connect() as conn:
        document = conn.execute(
            select(Document.owner_id, Document.file_path)
            .where(Document.id == document_id, visible_to(user_id))
        ).one_or_none()
    if document is None or document.file_path is None:
        raise DocumentNotFound
    root = settings.public_files_dir if document.owner_id is None else settings.upload_dir
    return root / document.file_path
