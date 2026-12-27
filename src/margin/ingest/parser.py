"""解析进程：把用户上传的 PDF 变成可以检索的段落。

启动：python -m margin.ingest.parser（compose 里的 parser 服务）

documents 这张表自己就是任务表，不走 outbox 和 RabbitMQ：解析任务很少，一次几分钟，
那一套是围绕“执行一道题”写的。

    pending → parsing（分批交给 MinerU）→ 写段落 → embedding（关键词已经能搜，补向量）→ ready
                                                                 任何一步做不下去 → failed

上传接口发 NOTIFY 叫醒这里，另外每 10 秒扫一次，防止通知丢了。
删除和到期的清理也在这个进程做（uploads.clean）。

和执行题目一样用租约：领取时 lease_epoch + 1，之后每次写库都先确认这份文档还归自己。
卡住很久、被别人接手以后又醒来的进程，这时什么都写不进去。
解析好的每一批先存成文件（和 PDF 放在一起），进程中途死了，接手的人不用从头解析；
全部解析完才切段写库，因为章节要从头数，跨页的表要接起来。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pypdfium2
from sqlalchemy import Connection, Engine, case, delete, func, insert, or_, select, update

from ..db import get_engine
from ..dispatcher import listen, wait_for_notify
from ..models import Block, Document
from ..retrieval.dense import EmbeddingClient
from ..settings import get_settings
from ..uploads import MAX_PAGES, NEW_DOCUMENTS, clean, clean_orphans
from .blocks import build_blocks
from .mineru import MinerUClient, ParseFailed

log = logging.getLogger(__name__)

SCAN_SECONDS = 10.0  # 没有通知时，隔多久看一次有没有要做的
ORPHANS_EVERY_SECONDS = 3600.0  # 隔多久找一次没有记录的文件
LEASE = timedelta(seconds=90)
RENEW_SECONDS = 30.0
RETRY_AFTER = timedelta(seconds=30)  # 解析服务或向量服务连不上，过多久再试
PARSE_LIMIT_SECONDS = 30 * 60  # 一份最多解析多久
BATCH_PAGES = 40  # 约 40 秒一批；再大的话，中途死掉要重做的就多了
MIN_PAGE_CHARS = 20  # 一页的文字层不到这么多字，就当成扫描页（页眉页码可能有几个字）
EMBED_BATCH = 16
REFUSED = {400, 413, 422}  # 服务说请求本身有问题，再试也一样

PIPELINE = ("pending", "parsing", "embedding")


class LostLease(Exception):
    """这份文档已经不归自己了：被别人接手，或者用户删除了它。"""


class Rejected(Exception):
    """这份 PDF 做不了，error 写明原因，页面按它显示。"""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


@dataclass
class Job:
    id: int
    epoch: int
    status: str
    doc_key: str
    path: Path

    @property
    def parts(self) -> Path:
        """每一批的解析结果放在这里，写完段落就删。"""
        return self.path.with_suffix(".parts")


# ------------------------------------------------------------ 领取和归属


def claim(engine: Engine, upload_dir: Path) -> Job | None:
    """领一份没做完、没人在做的文档；没有就返回 None。"""
    waiting = (
        select(Document.id)
        .where(Document.owner_id.is_not(None), Document.status.in_(PIPELINE),
               or_(Document.lease_until.is_(None),
                   Document.lease_until < func.clock_timestamp()))
        # 先传的先做，进程中途死了的也按原来的次序接着做。只有服务连不上、等着重试的往后排：
        # 不然几份一直失败的旧文件会轮流占住，新的排不到
        .order_by(case((Document.error == "service_unavailable", Document.lease_until),
                       else_=Document.created_at), Document.id).limit(1)
        .with_for_update(skip_locked=True)  # 别的解析进程正在领的跳过，不等它
        .scalar_subquery()
    )
    with engine.begin() as conn:
        row = conn.execute(
            update(Document).where(Document.id == waiting)
            .values(status=case((Document.status == "pending", "parsing"),
                                else_=Document.status),
                    lease_owner=f"{socket.gethostname()}:{os.getpid()}",
                    lease_epoch=Document.lease_epoch + 1,
                    lease_until=func.clock_timestamp() + LEASE)
            .returning(Document.id, Document.lease_epoch, Document.status, Document.doc_key,
                       Document.file_path)
        ).one_or_none()
    return row and Job(row.id, row.lease_epoch, row.status, row.doc_key,
                       upload_dir / row.file_path)


def _write(conn: Connection, job: Job, **values: Any) -> None:
    """改这份文档的状态，同时续租。已经不归自己时什么都不改，抛 LostLease。"""
    changed = conn.execute(
        update(Document).where(Document.id == job.id, Document.lease_epoch == job.epoch,
                               Document.status.in_(PIPELINE))
        .values({"lease_until": func.clock_timestamp() + LEASE, **values}))
    if changed.rowcount == 0:
        raise LostLease


def _save(engine: Engine, job: Job, **values: Any) -> None:
    with engine.begin() as conn:
        _write(conn, job, **values)


class _Renewer:
    """每 30 秒续一次租：等 MinerU 解析一批要一分钟左右，中间不写库。"""

    def __init__(self, engine: Engine, job: Job) -> None:
        self.engine, self.job = engine, job
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop.wait(RENEW_SECONDS):
            try:
                _save(self.engine, self.job)
            except LostLease:
                return  # 主线程下一次写库时也会发现
            except Exception:
                log.warning("文档 %s 续租失败，下次再试", self.job.id, exc_info=True)

    def __enter__(self) -> None:
        self.thread.start()

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join()


# ------------------------------------------------------------ 处理一份文档


def process(
    engine: Engine, job: Job, mineru: MinerUClient, embedder: EmbeddingClient | None
) -> None:
    """从它现在的状态做到 ready。做不了的标成 failed；服务连不上就放回去，过一会儿再做。

    embedder 为空：没有配置向量服务，只用关键词搜，和公共文档一样（assembly.py）。
    """
    try:
        with _Renewer(engine, job):
            if job.status == "parsing":
                _parse(engine, job, mineru)
            _embed(engine, job, embedder)
        log.info("文档 %s 处理完成", job.id)
    except LostLease:
        log.info("文档 %s 已经不归这个进程，停止处理", job.id)
    except httpx.HTTPError as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in REFUSED:
            log.error("文档 %s 处理失败：%s", job.id, exc.response.text[:500])
            _finish(engine, job, status="failed", error="parse_failed")
        else:
            log.warning("文档 %s：服务暂时不可用，稍后再试（%s）", job.id, exc)
            _finish(engine, job, error="service_unavailable",
                    lease_until=func.clock_timestamp() + RETRY_AFTER)
    except Rejected as exc:
        log.info("文档 %s 不能处理：%s", job.id, exc.error)
        _finish(engine, job, status="failed", error=exc.error)
    except Exception:
        log.exception("文档 %s 处理失败", job.id)
        _finish(engine, job, status="failed", error="parse_failed")


def _finish(engine: Engine, job: Job, **values: Any) -> None:
    try:
        _save(engine, job, **values)
    except LostLease:
        log.info("文档 %s 已经不归这个进程", job.id)


def _parse(engine: Engine, job: Job, mineru: MinerUClient) -> None:
    deadline = time.monotonic() + PARSE_LIMIT_SECONDS
    count, scanned = read_text_layer(job.path)
    if count > MAX_PAGES:
        raise Rejected("too_many_pages")
    if len(scanned) > count / 2:
        raise Rejected("scanned")
    _save(engine, job, pages=count, error=None)
    job.parts.mkdir(exist_ok=True)
    pages: list[dict[str, Any]] = []
    for last in [*range(BATCH_PAGES, count, BATCH_PAGES), count]:
        pages += _parse_batch(job, mineru, len(pages) + 1, last, deadline)
        _save(engine, job, parsed_pages=last)
    for page in pages:
        if page["page_idx"] + 1 in scanned:
            page["second_reading"] = ""  # 只读了一遍，上面的数字都算没核对过
    blocks = build_blocks(job.doc_key, pages)
    if not blocks:
        raise Rejected("empty")
    with engine.begin() as conn:
        _write(conn, job, status="embedding")
        conn.execute(delete(Block).where(Block.document_id == job.id))
        conn.execute(insert(Block), [{**block, "document_id": job.id} for block in blocks])
    shutil.rmtree(job.parts)


def _parse_batch(
    job: Job, mineru: MinerUClient, first: int, last: int, deadline: float
) -> list[dict[str, Any]]:
    """第 first～last 页的解析结果；上一个进程已经做好的直接用。"""
    saved = job.parts / f"{last}.json"
    if saved.exists():
        return json.loads(saved.read_text(encoding="utf-8"))
    # 多带上前一页：MinerU 看得到上一页，才知道这一页开头的表是不是接着上一页的
    begin = max(1, first - 1)
    try:
        pages = mineru.parse(job.path, begin, last, deadline)
    except ParseFailed as exc:
        log.warning("文档 %s 第 %s～%s 页解析不了：%s", job.id, begin, last, exc)
        raise Rejected("parse_failed") from exc
    except TimeoutError as exc:
        raise Rejected("timeout") from exc
    pages = [page for page in pages if page["page_idx"] + 1 >= first]
    # 写完再改名：写到一半死了，接手的人不会读到半个文件
    # 名字带上是第几代：卡住的旧进程醒来，可能和接手的人同时写同一批（内容一样，谁覆盖谁都行）
    temporary = job.parts / f"{last}.{job.epoch}.tmp"
    temporary.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
    temporary.replace(saved)
    return pages


def read_text_layer(path: Path) -> tuple[int, set[int]]:
    """（一共几页，哪些页没有文字层）。没有文字层的是扫描页，MinerU 会自己识别，但不说是哪几页。"""
    try:
        document = pypdfium2.PdfDocument(path)
    except pypdfium2.PdfiumError as exc:  # 文件损坏，或者加了打开密码
        raise Rejected("unreadable") from exc
    scanned = {no for no, page in enumerate(document, 1)
               if len("".join(page.get_textpage().get_text_range().split())) < MIN_PAGE_CHARS}
    count = len(document)
    document.close()
    return count, scanned


def _embed(engine: Engine, job: Job, embedder: EmbeddingClient | None) -> None:
    """给还没有向量的段落补上，一次 16 段。中途停下的，下次从没补的接着。"""
    missing = (select(Block.block_id, Block.text)
               .where(Block.document_id == job.id, Block.embedding.is_(None))
               .order_by(Block.ordinal).limit(EMBED_BATCH))
    while True:
        with engine.connect() as conn:
            rows = conn.execute(missing).all() if embedder else []
        if not rows:
            return _save(engine, job, status="ready", error=None, lease_until=None)
        vectors = embedder.embed_documents([row.text for row in rows])
        with engine.begin() as conn:
            _write(conn, job)
            for row, vector in zip(rows, vectors, strict=True):
                conn.execute(update(Block).where(Block.document_id == job.id,
                                                 Block.block_id == row.block_id)
                             .values(embedding=vector))


# ------------------------------------------------------------ 主循环


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings, engine = get_settings(), get_engine()
    mineru = MinerUClient(settings.mineru_base_url)
    embedder = (EmbeddingClient(settings.embedding_base_url, settings.embedding_model)
                if settings.embedding_base_url else None)
    listener = listen(settings.database_url, NEW_DOCUMENTS)
    log.info("解析进程启动")
    last_orphans = -ORPHANS_EVERY_SECONDS  # 启动时先找一次
    while True:
        clean(engine, settings.upload_dir)
        if time.monotonic() - last_orphans >= ORPHANS_EVERY_SECONDS:
            clean_orphans(engine, settings.upload_dir)
            last_orphans = time.monotonic()
        if job := claim(engine, settings.upload_dir):
            process(engine, job, mineru, embedder)  # 做完一份马上看下一份，不等通知
        else:
            wait_for_notify(listener, SCAN_SECONDS)


if __name__ == "__main__":
    main()
