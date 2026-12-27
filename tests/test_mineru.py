"""MinerU 接口客户端：按它的协议提交、上传、等结果，用假的 HTTP 服务测，不联网。"""

import io
import json
import time
import zipfile

import httpx
import pytest

from margin.ingest.mineru import MinerUClient, ParseFailed


def client(handler) -> MinerUClient:
    mineru = MinerUClient("http://mineru")
    mineru.http = httpx.Client(base_url="http://mineru", transport=httpx.MockTransport(handler))
    return mineru


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF-1.4 content")
    return path


def service(states: list[dict], seen: list[tuple[str, str]]):
    """先返回任务和上传地址，再依次返回 states，最后给出结果的 zip。"""
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/tasks":
            assert json.loads(request.content)["page_range"] == "40-80"
            return httpx.Response(202, json={"task_id": "t1", "files": [
                {"file_id": "f1", "upload": {"url": "http://elsewhere/ignored", "headers": {}}}]})
        if request.url.path == "/v1/tasks/t1":
            return httpx.Response(200, json=states.pop(0))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as file:
            file.writestr("middle_json.json", json.dumps({"pages": [{"page_idx": 39}]}))
        return httpx.Response(200, content=archive.getvalue())
    return handle


def test_waits_for_the_task_and_reads_pages(pdf, monkeypatch):
    monkeypatch.setattr("margin.ingest.mineru.POLL_SECONDS", 0)
    seen: list[tuple[str, str]] = []
    states = [{"status": "running"}, {"status": "completed"}]

    pages = client(service(states, seen)).parse(pdf, 40, 80, time.monotonic() + 60)

    assert pages == [{"page_idx": 39}]
    assert seen[1] == ("PUT", "/v1/tasks/t1/uploads/f1")


def test_failed_task_is_different_from_unreachable_service(pdf):
    """解析不了的文件要标成失败；服务连不上要过一会儿再试。两种不能混。"""
    failed = [{"status": "failed", "files": [{"error": {"code": "bad_pdf"}}]}]
    with pytest.raises(ParseFailed, match="bad_pdf"):
        client(service(failed, [])).parse(pdf, 40, 80, time.monotonic() + 60)

    with pytest.raises(httpx.HTTPError):
        client(lambda _: httpx.Response(502)).parse(pdf, 40, 80, time.monotonic() + 60)


def test_task_is_cancelled_when_time_is_up(pdf):
    """超过限时要取消服务器上的任务，不然它继续占着显卡。"""
    seen: list[tuple[str, str]] = []
    with pytest.raises(TimeoutError):
        client(service([{"status": "running"}], seen)).parse(pdf, 40, 80, time.monotonic() - 1)
    assert seen[-1] == ("POST", "/v1/tasks/t1/cancel")
