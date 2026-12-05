"""Browser 工具：權限（網域規則、唯讀動作、plan 模式）用假的 backend；
另有一個真的 Playwright 端到端測試，沒裝 Playwright 或找不到瀏覽器時略過。"""

from __future__ import annotations

import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from penna.runtime import events as ev
from penna.runtime.loop import PermissionResult, query
from penna.permission.engine import PermissionEngine
from penna.context.session import Session
from penna.tools.base import ToolContext
from penna.tools.browser import BrowserSession, PlaywrightBackend, browser_tool

from .fake import FakeModel, call, text
from .agent_factory import make_agent


class FakeBackend:
    def __init__(self):
        self.url, self.log, self.closed = "", [], False

    async def navigate(self, url):
        self.url = url
        self.log.append(("navigate", url))
        return "Fake"

    async def read(self, selector):
        self.log.append(("read", selector))
        return "Fake", "Hello 頁面", ["button  #go  \"Go\""]

    async def click(self, selector):
        self.log.append(("click", selector))
        if selector == "#missing":
            raise TimeoutError("Timeout 10000ms exceeded waiting for locator('#missing')")

    async def type(self, selector, text, submit):
        self.log.append(("type", selector, text, submit))

    async def screenshot(self, path):
        Path(path).write_bytes(b"\x89PNG")

    async def close(self):
        self.closed = True
        self.url = ""


def make(tmp_path, model, mode="default", allow=()):
    ctx = make_agent(tmp_path, model, mode=mode, permissions=PermissionEngine.from_strings(allow), session=Session.create(tmp_path))
    backend = FakeBackend()
    ctx.use_browser(BrowserSession(backend))
    return ctx, ctx.scope.session, backend


def verdict(ctx, **args):
    return ctx.services.permissions.check(ctx.check_scope(), ctx.scope.tools.get("Browser"), args).verdict


def test_permissions_by_action_and_domain(tmp_path):
    ctx, _, backend = make(tmp_path, FakeModel(), allow=["Browser(domain:example.com)"])
    assert verdict(ctx, action="navigate", url="https://docs.example.com/a") == "allow"
    assert verdict(ctx, action="navigate", url="https://evil.test/") == "ask"
    assert verdict(ctx, action="read") == "allow" and verdict(ctx, action="screenshot") == "allow"
    backend.url = "https://evil.test/login"
    assert verdict(ctx, action="click", selector="#go") == "ask"
    backend.url = "https://example.com/form"
    assert verdict(ctx, action="type", selector="#q", text="x") == "allow"   # 目前頁面在允許的網域
    plan, _, pb = make(tmp_path, FakeModel(), mode="plan")
    assert verdict(plan, action="navigate", url="https://x.test") == "ask"     # plan 模式可看網頁（仍要確認）
    pb.url = "https://x.test"
    assert verdict(plan, action="click", selector="a") == "deny"


def test_always_allow_suggests_domain_rule(tmp_path):
    ctx, _, backend = make(tmp_path, FakeModel())
    tool = ctx.scope.tools.get("Browser")
    assert [str(r) for r in ctx.services.permissions.suggest_rules(ctx.check_scope(), tool, {"action": "navigate", "url": "https://a.dev/x"})] \
        == ["Browser(domain:a.dev)"]
    ctx.services.permissions.local_settings = tmp_path / ".agent/settings.local.json"
    assert ctx.services.permissions.persists(tool)


@pytest.mark.asyncio
async def test_browser_flow_through_loop(tmp_path):
    model = FakeModel(call("Browser", {"action": "read"}, "c0"),
                      call("Browser", {"action": "navigate", "url": "https://example.com"}, "c1"),
                      call("Browser", {"action": "read"}, "c2"),
                      call("Browser", {"action": "type", "selector": "#q", "text": "penna", "submit": True}, "c3"),
                      call("Browser", {"action": "click", "selector": "#missing"}, "c4"),
                      call("Browser", {"action": "screenshot"}, "c5"),
                      text("看完了"))
    ctx, s, backend = make(tmp_path, model)
    asked = []

    async def answer(req):
        asked.append(req.args["action"])
        return PermissionResult(True)

    events = [e async for e in query("看網頁", ctx, can_use_tool=answer)]
    res = [e for e in events if isinstance(e, ev.ToolResult)]
    assert res[0].is_error and "navigate first" in res[0].content
    assert "Hello 頁面" in res[2].content and "#go" in res[2].content
    assert ("type", "#q", "penna", True) in backend.log
    assert res[4].is_error and "click failed" in res[4].content and "Timeout" in res[4].content
    assert (tmp_path / ".agent/screenshots/1.png").is_file()
    assert asked == ["navigate", "type", "click"]          # read / screenshot 不用問
    await ctx.services.aclose()
    assert backend.closed


@pytest.mark.asyncio
async def test_missing_playwright_gives_install_hint(tmp_path, monkeypatch):
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name.startswith("playwright"):
            raise ImportError("no playwright")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    tool = browser_tool(BrowserSession(PlaywrightBackend()))
    out = await tool.run({"action": "navigate", "url": "https://example.com"}, ToolContext(tmp_path, "lead", None))
    assert out.is_error and "pip install playwright" in out.content


# ---- 真的瀏覽器 -------------------------------------------------------------

def _chromium_path() -> str | None:
    for p in (os.environ.get("PENNA_BROWSER_PATH"), "/opt/pw-browsers/chromium"):
        if p and Path(p).exists():
            return p
    return None


PAGE = b"""<!doctype html><html><head><title>Penna Test</title></head><body>
<h1>Search</h1><input id="q" name="q" placeholder="keyword"><button id="go" onclick="
document.getElementById('out').innerText = 'You searched: ' + document.getElementById('q').value">Go</button>
<p id="out"></p><a href="/about">About us</a></body></html>"""


@pytest.mark.asyncio
async def test_real_playwright_end_to_end(tmp_path, monkeypatch):
    pytest.importorskip("playwright.async_api")
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = PAGE if self.path == "/" else b"<html><head><title>About</title></head><body>About page</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    session = BrowserSession(PlaywrightBackend(executable_path=_chromium_path()))
    tool = browser_tool(session)
    t = ToolContext(tmp_path, "lead", None)
    try:
        out = await tool.run({"action": "navigate", "url": base + "/"}, t)
        if out.is_error and ("Executable doesn't exist" in out.content or "啟動失敗" in out.content):
            pytest.skip("找不到可用的 Chromium")
        assert "Penna Test" in out.content
        page = (await tool.run({"action": "read"}, t)).content
        assert "Search" in page and "#q" in page and "#go" in page and "text=About us" in page
        await tool.run({"action": "type", "selector": "#q", "text": "penna"}, t)
        await tool.run({"action": "click", "selector": "#go"}, t)
        assert "You searched: penna" in (await tool.run({"action": "read", "selector": "#out"}, t)).content
        out = await tool.run({"action": "click", "selector": "text=About us"}, t)
        assert out.content.endswith("/about")
        shot = await tool.run({"action": "screenshot", "path": "shot.png"}, t)
        assert (tmp_path / "shot.png").stat().st_size > 1000, shot.content
    finally:
        await session.close()
        srv.shutdown()
