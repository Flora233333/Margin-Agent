"""文档：谁能看哪些文档，原始 PDF 在哪里。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import ColumnElement, Engine, or_, select

from .models import Document
from .settings import Settings


class DocumentNotFound(Exception):
    """文档不存在，或者不是这个用户能看的（两种情况对外一样，不透露别人有没有这份文件）。"""


def visible_to(user_id: int) -> ColumnElement[bool]:
    """查询条件：公共文档，或者这个用户自己上传的。"""
    return or_(Document.owner_id.is_(None), Document.owner_id == user_id)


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
