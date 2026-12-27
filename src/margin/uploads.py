"""用户上传的文件：收下、删除、到期清理。解析在 ingest/parser.py，参与检索在 retrieval/uploads.py。

删除分两半。用户点删除（或到期）时，接口只把状态改成 deleting：从这时起谁都搜不到、打不开，
正在解析它的进程也写不进来。真正的清理由解析进程做（clean），中途崩溃了，下一轮接着删：
    删文件和段落 → 等用到它的任务都结束 → 抹掉任务里存的原文 → 删掉这一行
任务里为什么有原文：Agent 读过的整段文字存在步骤和事件里（页面要显示、断线要补发），
还有留给追问用的上下文。只删文件的话，这些还在库里。
已经生成的回答和它引用的短句会保留，上传页面写明了这一点。
"""

from __future__ import annotations

import logging
import shutil
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import Connection, Engine, Text, cast, delete, func, insert, select, text, update

from .documents import DocumentNotFound
from .models import Attempt, Block, Document, Event, Run
from .models import Step as StepRow
from .runs import UNFINISHED, lock_user
from .settings import Settings

log = logging.getLogger(__name__)

NEW_DOCUMENTS = "documents"  # 有新上传或要删除的文件，往这个频道发通知，叫醒解析进程
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_PAGES = 600  # 收下时不知道有几页，由解析进程检查
MAX_UPLOADS = 20  # 每人最多同时留着几份
KEEP = timedelta(days=7)
ORPHAN_SECONDS = 3600  # 没有记录的文件放多久才删：刚改完名、还没提交的也查不到记录

# 这些工具的结果里有整段或成片的原文
SOURCE_TOOLS = ("search_docs", "search_in_document", "read_section", "find_in_block")
ERASED = {"ok": False, "error": "file_deleted", "hint": "文件已删除"}


class UploadRejected(Exception):
    """上传的文件不能收：不是 PDF、太大、份数满了。文字直接给用户看。"""


class DocumentInUse(Exception):
    """还有没结束的任务在用这份文件，先停止任务才能删。"""


def save_upload(
    engine: Engine, settings: Settings, user_id: int, source: BinaryIO, filename: str
) -> int:
    """收下一份 PDF，返回文档编号；解析由后台做。

    先写成临时文件名，再在插入记录的事务里改成正式名，最后提交。这样有记录就一定有文件；
    反过来，改名以后没提交成功，会多出一个没有记录的文件，由巡检清理。
    """
    source.seek(0)
    if b"%PDF-" not in source.read(1024):  # 标准允许 %PDF 前面有少量别的内容
        raise UploadRejected("只能上传 PDF 文件")
    source.seek(0)
    folder = settings.upload_dir / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f"{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("wb") as target:
            shutil.copyfileobj(source, target)
        if temporary.stat().st_size > MAX_UPLOAD_BYTES:
            raise UploadRejected("文件超过 50 MB")
        with engine.begin() as conn:
            # 同时传几份时，一份一份地数，不会都以为还没满
            lock_user(conn, user_id)
            kept = conn.scalar(
                select(func.count()).select_from(Document).where(Document.owner_id == user_id))
            if kept >= MAX_UPLOADS:
                raise UploadRejected(f"最多保留 {MAX_UPLOADS} 份上传的文件，请先删掉不用的")
            name = Path(filename).stem.strip()[:200] or "未命名文件"
            document_id = conn.scalar(insert(Document).values(
                owner_id=user_id, doc_key="", title=name, name=name, scope="temp",
                status="pending", expires_at=func.now() + KEEP).returning(Document.id))
            conn.execute(update(Document).where(Document.id == document_id).values(
                doc_key=f"upload_{document_id}", file_path=f"{user_id}/{document_id}.pdf"))
            conn.execute(text(f"NOTIFY {NEW_DOCUMENTS}"))
            temporary.replace(folder / f"{document_id}.pdf")
    finally:
        temporary.unlink(missing_ok=True)
    return document_id


def delete_upload(engine: Engine, user_id: int, document_id: int) -> None:
    """用户删除自己上传的文件。还有任务在用时不删：任务会读着读着没了内容。"""
    with engine.begin() as conn:
        lock_user(conn, user_id)  # 提交任务也要这把锁，不会刚检查完就又来一个任务用它
        found = conn.scalar(select(Document.id).where(
            Document.id == document_id, Document.owner_id == user_id,
            Document.status != "deleting"))
        if found is None:
            raise DocumentNotFound
        if _in_use(conn, document_id):
            raise DocumentInUse
        _mark_deleting(conn, Document.id == document_id)
        conn.execute(text(f"NOTIFY {NEW_DOCUMENTS}"))


def _mark_deleting(conn: Connection, which: Any) -> int:
    """lease_epoch + 1：正在解析它的进程从这时起写不进来（parser._write）。"""
    return conn.execute(update(Document).where(which).values(
        status="deleting", lease_epoch=Document.lease_epoch + 1)).rowcount


def _in_use(conn: Connection, document_id: int) -> bool:
    return conn.scalar(select(
        select(Attempt.id).join(Run, Run.id == Attempt.run_id)
        .where(Run.document_ids.contains([document_id]), Attempt.status.in_(UNFINISHED))
        .exists()))


# ------------------------------------------------------------ 后台清理


def clean(engine: Engine, upload_dir: Path) -> None:
    """到期的标成删除，再把标成删除的真正删掉。每一步都可以重复做。"""
    with engine.begin() as conn:
        # 到期不等任务：正在跑的已经读进内存，用它跑完；等用户确认的、换了 Worker 的会提示已到期
        _mark_deleting(conn, (Document.expires_at < func.now())
                       & (Document.status != "deleting"))
    with engine.connect() as conn:
        documents = conn.execute(select(Document.id, Document.doc_key, Document.file_path)
                                 .where(Document.status == "deleting")).all()
    for document in documents:
        path = upload_dir / document.file_path
        path.unlink(missing_ok=True)
        shutil.rmtree(path.with_suffix(".parts"), ignore_errors=True)
        with engine.begin() as conn:
            conn.execute(delete(Block).where(Block.document_id == document.id))
            if _in_use(conn, document.id):
                continue  # 它还在往库里写步骤，等它结束再抹，不然抹完又写进来
            _erase_source(conn, document.id, document.doc_key)
            conn.execute(delete(Document).where(Document.id == document.id))
        log.info("文档 %s 已删除", document.id)


def _erase_source(conn: Connection, document_id: int, doc_key: str) -> None:
    """抹掉任务里存的原文：读这份文件得到的工具结果、引用的前后文，和留给追问的上下文。

    引用的那一句、那一行留着，历史回答还能看出依据是什么。读公共文档的不动。
    """
    attempts = (select(Attempt.id).join(Run, Run.id == Attempt.run_id)
                .where(Run.document_ids.contains([document_id])))
    mentioned = f'%"{doc_key}"%'
    steps = conn.execute(select(StepRow.id, StepRow.tool_name, StepRow.result).where(
        StepRow.attempt_id.in_(attempts), cast(StepRow.result, Text).like(mentioned))).all()
    for id_, tool_name, result in steps:
        conn.execute(update(StepRow).where(StepRow.id == id_)
                     .values(result=_erased(tool_name, result, doc_key)))
    events = conn.execute(select(Event.id, Event.payload).where(
        Event.run_id.in_(select(Run.id).where(Run.document_ids.contains([document_id]))),
        cast(Event.payload, Text).like(mentioned))).all()
    for id_, payload in events:
        if "tool_name" in payload:
            erased = payload | {
                "result": _erased(payload["tool_name"], payload["result"], doc_key)}
        else:
            erased = _without_surroundings(payload, doc_key)
        conn.execute(update(Event).where(Event.id == id_).values(payload=erased))
    finals = conn.execute(select(Attempt.id, Attempt.final).where(Attempt.id.in_(attempts))).all()
    for id_, final in finals:
        conn.execute(update(Attempt).where(Attempt.id == id_).values(
            context=None, final=_without_surroundings(final, doc_key)))


def _erased(tool_name: str, result: dict[str, Any], doc_key: str) -> dict[str, Any]:
    if tool_name not in SOURCE_TOOLS:
        return _without_surroundings(result, doc_key)
    if tool_name != "search_docs" or not result["ok"]:  # 其他工具一次只读一份文件
        return ERASED
    kept = [row for row in result["data"]["results"] if row["doc_id"] != doc_key]
    return {**result, "data": {**result["data"], "results": kept}}


def _without_surroundings(value: Any, doc_key: str) -> Any:
    """去掉引用里的前后文（before、after），它们是给审核和右栏看的大段原文。

    同样的证据存在好几处：整理证据的步骤、最终结果和对应的事件，所以不管在第几层都找出来。
    """
    if isinstance(value, list):
        return [_without_surroundings(item, doc_key) for item in value]
    if not isinstance(value, dict):
        return value
    cleaned = {key: _without_surroundings(item, doc_key) for key, item in value.items()}
    if value.get("doc_id") == doc_key and "before" in value:
        cleaned |= {"before": "", "after": ""}
    return cleaned


def clean_orphans(engine: Engine, upload_dir: Path) -> None:
    """删掉没有记录的文件：改名以后没提交成功的、上传到一半断掉的临时文件。"""
    with engine.connect() as conn:
        known = set(conn.scalars(select(Document.file_path)
                                 .where(Document.owner_id.is_not(None))))
    old = time.time() - ORPHAN_SECONDS
    for path in upload_dir.glob("*/*"):
        name = path.with_suffix(".pdf").relative_to(upload_dir).as_posix()
        try:
            if name in known or path.stat().st_mtime > old:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            continue  # 正好在这时上传完成、改了名
        log.info("删掉没有记录的文件 %s", path.name)
