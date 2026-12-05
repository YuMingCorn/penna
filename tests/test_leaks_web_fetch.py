from __future__ import annotations

import httpx
import pytest

from penna.tools import web
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager

CHUNK = 64 * 1024
WEB_FETCH = web.web_tools()[0]


def _serve(monkeypatch, response_for) -> None:
    real_client = httpx.AsyncClient

    class _Client(real_client):
        def __init__(self, *args, **kwargs) -> None:
            kwargs["transport"] = httpx.MockTransport(response_for)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def _ctx(tmp_path) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())


@pytest.mark.asyncio
async def test_fetch_stops_reading_a_huge_response_at_the_byte_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "WEB_FETCH_MAX_BYTES", 10 * CHUNK)
    produced = 0

    async def endless():
        nonlocal produced
        for _ in range(1_000):
            produced += CHUNK
            yield b"x" * CHUNK

    _serve(monkeypatch, lambda request: httpx.Response(200, headers={"content-type": "text/plain"}, content=endless()))
    out = await WEB_FETCH.run({"url": "https://example.test/big", "max_chars": 1_000_000}, _ctx(tmp_path))
    assert not out.is_error
    assert produced <= 12 * CHUNK
    assert "stopped reading after" in out.content
    assert len(out.content.splitlines()[1]) == 10 * CHUNK


@pytest.mark.asyncio
async def test_small_page_is_returned_whole_and_converted(tmp_path, monkeypatch):
    html = "<html><head><title>t</title></head><body><p>Hello</p><script>x()</script><p>世界</p></body></html>"
    _serve(monkeypatch, lambda request: httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                                                       content=html.encode("utf-8")))
    out = await WEB_FETCH.run({"url": "https://example.test/page"}, _ctx(tmp_path))
    assert out.content.startswith("[200 https://example.test/page]")
    assert "Hello" in out.content and "世界" in out.content and "x()" not in out.content
    assert "stopped reading" not in out.content


@pytest.mark.asyncio
async def test_error_status_is_reported_with_its_body(tmp_path, monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(404, headers={"content-type": "text/plain"}, content=b"nope"))
    out = await WEB_FETCH.run({"url": "https://example.test/missing"}, _ctx(tmp_path))
    assert out.is_error and out.content.endswith("nope")


@pytest.mark.asyncio
async def test_connection_failure_is_an_error_result(tmp_path, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _serve(monkeypatch, refuse)
    out = await WEB_FETCH.run({"url": "https://example.test/"}, _ctx(tmp_path))
    assert out.is_error and "refused" in out.content


@pytest.mark.asyncio
async def test_unknown_charset_falls_back_to_utf8(tmp_path, monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(200, headers={"content-type": "text/plain; charset=nonsense"},
                                                       content="café".encode("utf-8")))
    out = await WEB_FETCH.run({"url": "https://example.test/c"}, _ctx(tmp_path))
    assert "café" in out.content
