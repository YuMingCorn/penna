"""Phase 1 behavioral coverage tests: closes remaining gaps in checkpoint.py, model.py,
permissions.py, tools/files.py, and tools/browser.py.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from openai import BadRequestError, RateLimitError

from agent_harness.runtime import events as ev
from agent_harness.permission.checkpoint import Checkpoint, CheckpointManager
from agent_harness.model.client import OpenAIModel
from agent_harness.permission.engine import PermissionEngine, parse_rule
from agent_harness.tools.base import Tool, ToolContext
from agent_harness.tools.bash import JobManager
from agent_harness.tools.browser import BrowserSession, PlaywrightBackend, browser_tool
from agent_harness.tools.files import _glob, _grep, _py_grep


# ---- checkpoint.py -> 100% L / 100% B ----

def test_checkpoint_rewind_failure_branches(tmp_path: Path, monkeypatch):
    mgr = CheckpointManager(tmp_path)
    mgr._checkpoints.append(Checkpoint(id=1, tree_sha="abc123", label="t", turn=1))

    # 1) _toplevel returns None on rewind
    monkeypatch.setattr(mgr, "_toplevel", lambda: None)
    assert mgr.rewind(1) is None

    # 2) add -A fails on rewind
    monkeypatch.setattr(mgr, "_toplevel", lambda: tmp_path)
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "err"))
    assert mgr.rewind(1) is None

    # 3) add -A succeeds, read-tree fails
    seq = iter([
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 1, "", "reset err"),
    ])
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: next(seq))
    assert mgr.rewind(1) is None

    # 4) snapshot ignores OSError from shutil.copy2 when copying real index
    fake_git = tmp_path / ".git"
    fake_git.mkdir()
    (fake_git / "index").write_bytes(b"idx")
    monkeypatch.setattr(mgr, "_git_dir", lambda tl: fake_git)
    monkeypatch.setattr(shutil, "copy2", lambda *a, **kw: (_ for _ in ()).throw(OSError("locked")))
    seq2 = iter([
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, "deadbeef\n", ""),
    ])
    monkeypatch.setattr(mgr, "_git", lambda *a, **kw: next(seq2))
    cp = mgr.snapshot("copy-err")
    assert cp is not None and cp.tree_sha == "deadbeef"


# ---- model.py -> >=96% L / >=91% B ----

@pytest.mark.asyncio
async def test_model_stream_rate_limit_bad_request_and_flush(monkeypatch):
    req_obj = httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
    m = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen")

    # 1) BadRequestError unrelated to stream_options re-raises immediately
    bad_resp = httpx.Response(400, request=req_obj)
    async def _create_bad(**kw):
        raise BadRequestError("invalid temperature", response=bad_resp, body=None)
    m.client = SimpleNamespace(base_url="http://127.0.0.1:8080/v1",
                               chat=SimpleNamespace(completions=SimpleNamespace(create=_create_bad)))
    with pytest.raises(BadRequestError):
        async for _ in m.stream([{"role": "user", "content": "hi"}], []):
            pass

    # 2) RateLimitError with invalid Retry-After header eventually raises after retries
    rl_resp = httpx.Response(429, headers={"retry-after": "not-a-number"}, request=req_obj)
    sleeps = []
    async def _fast_sleep(sec):
        sleeps.append(sec)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    async def _create_429(**kw):
        raise RateLimitError("rate limited", response=rl_resp, body=None)
    m.client = SimpleNamespace(base_url="http://127.0.0.1:8080/v1",
                               chat=SimpleNamespace(completions=SimpleNamespace(create=_create_429)))
    with pytest.raises(RateLimitError):
        async for _ in m.stream([{"role": "user", "content": "hi"}], []):
            pass
    assert len(sleeps) == 4

    # 3) Chunk with delta=None + unclosed <think> tag flushes ThinkingDelta on stream end
    class _FakeResp:
        def __init__(self, chunks):
            self._chunks = list(chunks)
        def __aiter__(self):
            return self
        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

    chunks = [
        SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=None)]),
        SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content="<think>unfinished", tool_calls=None, model_extra={}))]),
    ]
    async def _create_think(**kw):
        return _FakeResp(chunks)
    m.client = SimpleNamespace(base_url="http://127.0.0.1:8080/v1",
                               chat=SimpleNamespace(completions=SimpleNamespace(create=_create_think)))
    evs = [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert any(isinstance(e, ev.ThinkingDelta) and "unfinished" in e.text for e in evs)

    # 4) Trailing partial tag in text flushes TextDelta on stream end
    chunks2 = [
        SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content="hello <thi", tool_calls=None, model_extra={}))]),
    ]
    async def _create_partial(**kw):
        return _FakeResp(chunks2)
    m.client = SimpleNamespace(base_url="http://127.0.0.1:8080/v1",
                               chat=SimpleNamespace(completions=SimpleNamespace(create=_create_partial)))
    evs2 = [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert "".join(e.text for e in evs2 if isinstance(e, ev.TextDelta)) == "hello <thi"


# ---- permissions.py -> >=96% L / >=93% B ----

def test_permissions_additional_branches(tmp_path: Path):
    eng = PermissionEngine(tmp_path, mode="default", local_settings=tmp_path / ".agent" / "settings.local.json")
    # Empty/whitespace rule ignored, patternless rule matches all calls of that tool
    assert parse_rule("Read").tool == "Read"
    assert str(parse_rule("Bash(git *)")) == "Bash(git *)"

    # Hard-deny patterns
    bash_tool = Tool("Bash", "b", {}, lambda a, c: None, kind="bash")
    d = eng.check(bash_tool, {"command": "rm -rf /"})
    assert d.verdict == "deny"

    # WebFetch domain allow / suggest_rules / persists
    web_tool = Tool("WebFetch", "w", {}, lambda a, c: None, kind="web", read_only=True)
    assert eng.persists(web_tool)
    sug = eng.suggest_rules(web_tool, {"url": "https://docs.python.org/3/"})
    assert any("docs.python.org" in str(r) for r in sug)
    eng.allow.extend(sug)
    assert eng.check(web_tool, {"url": "https://docs.python.org/3/library/"}).verdict == "allow"

    # Plan mode blocks mutating tools
    plan_eng = PermissionEngine(tmp_path, mode="plan")
    edit_tool = Tool("Edit", "e", {}, lambda a, c: None, kind="edit", path_arg="file_path")
    assert plan_eng.check(edit_tool, {"file_path": "a.py"}).verdict == "deny"


# ---- tools/files.py -> >=95% L / >=92% B ----

def test_files_glob_and_grep_truncation_and_single_file(tmp_path: Path, monkeypatch):
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    # Create 205 tiny files to hit MAX_MATCHES=200 truncation in _glob and _grep
    for i in range(205):
        (tmp_path / f"f{i:03d}.txt").write_text(f"HIT_{i}\n", encoding="utf-8")

    g_out = _glob({"pattern": "*.txt"}, ctx)
    assert "5 more; narrow the pattern" in g_out

    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    gr_out = _grep({"pattern": "HIT_"}, ctx)
    assert "5 more matches" in gr_out

    # Single-file target + unreadable binary file skipped in _py_grep
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00\x80")
    single = _py_grep(tmp_path, tmp_path / "f000.txt", "HIT_0", None, False, False)
    assert single == ["f000.txt:1:HIT_0"]


# ---- tools/browser.py -> >=95% L / >=90% B ----

@pytest.mark.asyncio
async def test_playwright_backend_full_lifecycle_with_fake_playwright(tmp_path: Path, monkeypatch):
    class _FakeLocator:
        def __init__(self, selector: str):
            self.selector = selector
            self.first = self
            self.filled = ""
            self.pressed = ""
        async def inner_text(self):
            return f"text({self.selector})"
        async def click(self):
            return None
        async def fill(self, text: str):
            self.filled = text
        async def press(self, key: str):
            self.pressed = key

    class _FakePage:
        def __init__(self):
            self.url = "https://example.com"
            self.timeout = None
            self.fail_wait = False
        def set_default_timeout(self, ms: int):
            self.timeout = ms
        async def goto(self, url: str, **kw):
            self.url = url
        async def title(self):
            return "Example Title"
        async def inner_text(self, sel: str):
            return "Body Text"
        async def evaluate(self, js: str, limit: int):
            return ["button #ok"]
        def locator(self, sel: str):
            return _FakeLocator(sel)
        async def wait_for_load_state(self, state: str, timeout: int = 5000):
            if self.fail_wait:
                raise TimeoutError("wait timeout")
        async def screenshot(self, path: str, full_page: bool = True):
            Path(path).write_bytes(b"PNG")

    page = _FakePage()
    closed = []

    class _FakeBrowser:
        async def new_page(self):
            return page
        async def close(self):
            closed.append("browser")

    launch_kwargs = {}

    class _FakeChromium:
        def __init__(self, fail: bool = False):
            self.fail = fail
        async def launch(self, **kw):
            launch_kwargs.update(kw)
            if self.fail:
                raise RuntimeError("no chromium")
            return _FakeBrowser()

    class _FakePW:
        def __init__(self, fail: bool = False):
            self.chromium = _FakeChromium(fail=fail)
        async def stop(self):
            closed.append("pw")

    def _install_fake_pw(fail: bool = False):
        pw_mod = ModuleType("playwright")
        async_mod = ModuleType("playwright.async_api")
        class _Starter:
            async def start(self):
                return _FakePW(fail=fail)
        async_mod.async_playwright = lambda: _Starter()
        monkeypatch.setitem(sys.modules, "playwright", pw_mod)
        monkeypatch.setitem(sys.modules, "playwright.async_api", async_mod)

    # 1) Happy path with executable_path
    _install_fake_pw(fail=False)
    be = PlaywrightBackend(headless=True, executable_path="/usr/bin/chromium")
    assert await be.navigate("https://example.com/app") == "Example Title"
    assert launch_kwargs["executable_path"] == "/usr/bin/chromium"
    # Second call reuses existing page
    title, body, elems = await be.read(None)
    assert title == "Example Title" and body == "Body Text" and elems == ["button #ok"]
    title2, body2, elems2 = await be.read("#main")
    assert body2 == "text(#main)" and elems2 == []

    page.fail_wait = True
    await be.click("#btn")
    await be.type("#input", "hello", submit=True)
    await be.type("#input", "world", submit=False)
    shot = tmp_path / "shot.png"
    await be.screenshot(shot)
    assert shot.read_bytes() == b"PNG"
    await be.close()
    assert "browser" in closed and "pw" in closed

    # 2) Launch failure stops playwright and raises RuntimeError
    _install_fake_pw(fail=True)
    be_fail = PlaywrightBackend(headless=True)
    with pytest.raises(RuntimeError, match="啟動失敗"):
        await be_fail.navigate("https://example.com")

    # 3) browser_tool validation errors (missing url/selector, unknown action)
    _install_fake_pw(fail=False)
    sess = BrowserSession(PlaywrightBackend(headless=True))
    tool = browser_tool(sess)
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    assert (await tool.run({"action": "navigate"}, tctx)).is_error
    assert (await tool.run({"action": "click"}, tctx)).is_error
    assert (await tool.run({"action": "type"}, tctx)).is_error
    assert (await tool.run({"action": "unknown"}, tctx)).is_error
    assert not (await tool.run({"action": "navigate", "url": "https://example.com"}, tctx)).is_error
    assert not (await tool.run({"action": "screenshot"}, tctx)).is_error
    assert not (await tool.run({"action": "close"}, tctx)).is_error


def test_core_final_three_to_95_90(tmp_path: Path):
    from agent_harness.permission.engine import bash_outside_paths, is_read_only_bash
    from agent_harness.tools.files import _edit, _indent_delta, _reindent

    # permissions.py -> >=96% L / >=94% B
    assert not is_read_only_bash("git")
    assert not is_read_only_bash("")
    assert not is_read_only_bash('echo "unclosed')
    assert bash_outside_paths('echo "unclosed', tmp_path) == ['echo "unclosed']
    out_paths = bash_outside_paths("cat --file=../outside.txt", tmp_path)
    assert any("outside.txt" in p for p in out_paths)

    # tools/files.py -> >=96% L / >=94% B
    assert _indent_delta("  ", "\t") is None
    assert _reindent(" x", ("-", "    ")) == "x"
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    p = tmp_path / "ind.py"
    p.write_text("    def f():\n        a = 1\n        b = 2\n", encoding="utf-8")
    # Blank line in old_string vs non-blank in file -> no match
    assert "not found" in _edit({"file_path": "ind.py", "old_string": "def f():\n\n    b = 2\n", "new_string": "x"}, ctx)
    # Content mismatch on second line -> no match
    assert "not found" in _edit({"file_path": "ind.py", "old_string": "def f():\n    WRONG\n", "new_string": "x"}, ctx)
    # Whitespace-only multi-blank old_string -> no match in Pass 3
    assert "not found" in _edit({"file_path": "ind.py", "old_string": "   \n   \n   ", "new_string": "x"}, ctx)


@pytest.mark.asyncio
async def test_model_probe_malformed_json_and_explicit_backends():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _BadJsonHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"not-json" if self.path in ("/v1/models", "/props", "/api/tags") else b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(404)
            self.end_headers()
        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _BadJsonHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        m = OpenAIModel(base_url=f"http://127.0.0.1:{port}/v1", api_key="local", model="m1", backend="ollama")
        info = await m.probe_backend(timeout=2.0)
        assert info.healthy and info.context_tokens is None
    finally:
        srv.shutdown()

