"""MinerU 接口的客户端：把 PDF 的几页发给 GPU 服务器解析，拿回每页的标题、正文、表格。

MinerU 自带的服务（mineru-api）是“提交任务、过一会儿来取”的方式：
    POST /v1/tasks                    说明要解析哪几页，返回任务编号和上传地址
    PUT  <上传地址>                    传整份 PDF
    GET  /v1/tasks/{任务}              反复问做完没有
    GET  /v1/files/{文件}/content      下载结果：一个 zip，用到的是里面的 middle_json.json
本机不装 MinerU，也不下载模型。服务只监听服务器自己，要先用 SSH 转发到本机。
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

POLL_SECONDS = 1.0
WORKING = {"waiting-file", "pending", "running"}


class ParseFailed(Exception):
    """MinerU 说这份 PDF 解析不了。重试也没用，和“服务连不上”要分开。"""


class MinerUClient:
    def __init__(self, base_url: str) -> None:
        # 读超时 60 秒：上传和下载几十 MB 要一会儿；解析本身靠轮询等，不占着一个请求
        self.http = httpx.Client(base_url=base_url, timeout=httpx.Timeout(60, connect=5))

    def parse(self, pdf: Path, first: int, last: int, deadline: float) -> list[dict[str, Any]]:
        """解析第 first～last 页（从 1 数，含两头）。每页的 page_idx 是它在整份 PDF 里的位置。

        deadline 是 time.monotonic() 的时刻，到点还没做完抛 TimeoutError。
        连不上、接口报错抛 httpx.HTTPError，由调用的人决定过一会儿再试。
        """
        content = pdf.read_bytes()
        created = self._json("POST", "/v1/tasks", json={
            "tier": "basic", "ocr_mode": "txt", "page_range": f"{first}-{last}",
            "output_formats": ["default"],
            "files": [{"file_name": "document.pdf", "bytes": len(content)}]})
        task = f"/v1/tasks/{created['task_id']}"
        file = created["files"][0]
        self._send("PUT", f"{task}/uploads/{file['file_id']}", content=content,
                   headers=file["upload"]["headers"])
        while (state := self._json("GET", task))["status"] in WORKING:
            if time.monotonic() > deadline:
                self._send("POST", f"{task}/cancel")
                raise TimeoutError
            time.sleep(POLL_SECONDS)
        if state["status"] != "completed":
            raise ParseFailed(str(state["files"][0].get("error") or state.get("error")))
        result = self._send("GET", f"/v1/files/{file['file_id']}/content").content
        with zipfile.ZipFile(io.BytesIO(result)) as archive:
            return json.loads(archive.read("middle_json.json"))["pages"]

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        response = self.http.request(method, url, **kwargs)
        response.raise_for_status()
        return response

    def _json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._send(method, url, **kwargs).json()
