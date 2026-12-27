"""用新的解析结果重建公共文档：写成新版本，测完再切换（计划第 5.1 节）。

    # 1. 写入第 2 版（is_active = false，正在运行的服务不受影响）。向量由配置里的 embedding 服务现算
    conda run -n margin --no-capture-output python scripts/rebuild_documents.py load \\
        <解析结果目录> --pdf-dir <PDF 目录>
    # 2. 切换到第 2 版；发现问题时 activate --version 1 切回去。切换后要重启 worker 才生效
    conda run -n margin --no-capture-output python scripts/rebuild_documents.py activate --version 2

    # 3. 写上给人看的名字（public_document_names.json 手写的）：清单确认框里要认得出是哪份文件
    conda run -n margin --no-capture-output python scripts/rebuild_documents.py name

解析结果目录里，每份文档一个 <文档名>.json（MinerU 的 middle_json）。扫描页另外识别了两遍：
    scan_pages.json       {"text01.pdf": [280, 282, ...]}，哪些页没有文字层
    scan_ocr/<文档名>.json          MinerU OCR 的结果，页按上面的顺序排
    scan_paddle/<文档名>_001.json   PaddleOCR-VL 读同一页的结果，用来核对数字
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, func, insert, select, update

from margin.db import get_engine
from margin.ingest.blocks import build_blocks
from margin.models import Block, Document
from margin.retrieval.dense import EmbeddingClient
from margin.settings import get_settings

EMBED_BATCH = 16


def read_pages(directory: Path, doc_key: str) -> list[dict[str, Any]]:
    """一份文档的全部页；扫描页换成 OCR 的结果，并带上另一个模型读到的文字。"""
    pages = json.loads((directory / f"{doc_key}.json").read_text(encoding="utf-8"))["pages"]
    scanned = {Path(name).stem: numbers for name, numbers in json.loads(
        (directory / "scan_pages.json").read_text(encoding="utf-8")).items()}
    if doc_key not in scanned:
        return pages
    ocr = json.loads((directory / "scan_ocr" / f"{doc_key}.json").read_text(encoding="utf-8"))
    for n, (page_no, page) in enumerate(zip(scanned[doc_key], ocr["pages"], strict=True), 1):
        second = json.loads((directory / "scan_paddle" / f"{doc_key}_{n:03d}.json")
                            .read_text(encoding="utf-8"))
        text = "\n".join(item["block_content"] for item in second["parsing_res_list"])
        pages[page_no - 1] = {**page, "page_idx": page_no - 1, "second_reading": text}
    return pages


def load(engine: Engine, embedder: EmbeddingClient, directory: Path, pdf_dir: Path,
         redo: list[str]) -> None:
    """每份文档写成一个新版本；一份一个事务，中断后重跑会跳过已经写好的。

    redo 里的文档重写它最新的那一版（改了切段规则以后用）。那一版正在使用时要先切回旧版。
    """
    pdfs = {path.stem: path for path in pdf_dir.rglob("*") if path.suffix.lower() == ".pdf"}
    for file in sorted(directory.glob("*.json")):
        doc_key = file.stem
        if doc_key == "scan_pages":
            continue
        with engine.connect() as conn:
            title, version = conn.execute(
                select(func.min(Document.title), func.max(Document.version))
                .where(Document.owner_id.is_(None), Document.doc_key == doc_key)).one()
        if version > 1 and doc_key not in redo:
            continue
        new_version = version if version > 1 else 2
        started = time.monotonic()
        pages = read_pages(directory, doc_key)
        blocks = build_blocks(doc_key, pages)
        vectors: list[list[float]] = []
        for i in range(0, len(blocks), EMBED_BATCH):
            vectors += embedder.embed_documents([b["text"] for b in blocks[i:i + EMBED_BATCH]])
        with engine.begin() as conn:
            # 还在使用的版本不会被删，下面的写入会因为版本号重复而失败
            conn.execute(delete(Document).where(
                Document.owner_id.is_(None), Document.doc_key == doc_key,
                Document.version == new_version, Document.is_active.is_(False)))
            document_id = conn.scalar(insert(Document).values(
                doc_key=doc_key, version=new_version, is_active=False, title=title,
                scope="public", status="ready", pages=len(pages), parsed_pages=len(pages),
                file_path=pdfs[doc_key].relative_to(pdf_dir).as_posix(),
            ).returning(Document.id))
            conn.execute(insert(Block), [
                {**block, "document_id": document_id, "embedding": vector}
                for block, vector in zip(blocks, vectors, strict=True)])
        print(f"{doc_key}：{len(pages)} 页，{len(blocks)} 段，"
              f"{sum(b['from_scan'] for b in blocks)} 段有没核对上的扫描数字，"
              f"{time.monotonic() - started:.1f}s", flush=True)


def activate(engine: Engine, version: int) -> int:
    """有这个版本的公共文档都切过去，返回切了几份。没有这个版本的（例如法规）保持原样。"""
    has_version = (select(Document.doc_key)
                   .where(Document.owner_id.is_(None), Document.version == version))
    public = Document.owner_id.is_(None) & Document.doc_key.in_(has_version)
    with engine.begin() as conn:
        # 先关后开：同一份文档同时只能有一版在用（数据库里有唯一索引）
        conn.execute(update(Document).where(public).values(is_active=False))
        return conn.execute(update(Document).where(public, Document.version == version)
                            .values(is_active=True)).rowcount


def name(engine: Engine) -> int:
    """写上给人看的名字，返回改了几份。名字不参与搜索，也不给自训模型看，所以不用重建索引。"""
    names = json.loads((Path(__file__).parent / "public_document_names.json")
                       .read_text(encoding="utf-8"))
    with engine.begin() as conn:
        return sum(conn.execute(
            update(Document).where(Document.owner_id.is_(None), Document.doc_key == key)
            .values(name=value)).rowcount for key, value in names.items())


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    load_args = commands.add_parser("load")
    load_args.add_argument("directory", type=Path)
    load_args.add_argument("--pdf-dir", type=Path, required=True)
    load_args.add_argument("--redo", nargs="*", default=[], help="重写这些文档的新版本")
    commands.add_parser("activate").add_argument("--version", type=int, required=True)
    commands.add_parser("name")
    args = parser.parse_args()
    if args.command == "name":
        print(f"{name(get_engine())} 份文档写上了名字，重启 worker 后生效")
        return
    if args.command == "activate":
        print(f"{activate(get_engine(), args.version)} 份文档切到第 {args.version} 版，"
              "重启 worker 后生效")
        return
    settings = get_settings()
    embedder = EmbeddingClient(settings.embedding_base_url, settings.embedding_model)
    load(get_engine(), embedder, args.directory, args.pdf_dir, args.redo)


if __name__ == "__main__":
    main()
