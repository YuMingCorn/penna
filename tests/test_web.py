"""penna web：防護（token、Host、Origin）、檔案、問答串流與瀏覽器裡的確認對話框。"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from rich.console import Console

from penna.cli import parse_args
from penna.cli.web import WebApp, plain_file_name, serve
from penna.runtime.audit import AuditLog

from .fake import FakeModel, call, text
from .test_cov_cli_commands import isolated_env  # noqa: F811
from .agent_factory import make_agent, scoped_engine


def make_app(root: Path, *turns, deny=(), mode="default") -> WebApp:
    perms = scoped_engine(root, mode, deny=list(deny))
    ctx = make_agent(root, FakeModel(*turns), mode=mode, permissions=perms)
    ctx.services.audit = AuditLog(root.parent / f"{root.name}-audit.jsonl")
    return WebApp(ctx)


def audit_rows(app: WebApp) -> list[dict]:
    path = app.agent.services.audit.path
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest_asyncio.fixture
async def running(tmp_path):
    servers = []

    async def start(*turns, **kw) -> tuple[WebApp, httpx.AsyncClient]:
        root = tmp_path / "work"
        root.mkdir(exist_ok=True)
        app = make_app(root, *turns, **kw)
        servers.append(await app.start())
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{app.port}", headers={"X-Penna-Token": app.token},
                                   timeout=10)
        servers.append(client)
        return app, client

    yield start
    for s in servers:
        if isinstance(s, httpx.AsyncClient):
            await s.aclose()
        else:
            s.close()
            await s.wait_closed()


async def lines(response: httpx.Response):
    async for line in response.aiter_lines():
        if line.strip():
            yield json.loads(line)


@pytest.mark.asyncio
async def test_requests_without_the_token_or_from_other_sites_are_refused(running):
    app, client = await running()
    base = f"http://127.0.0.1:{app.port}"
    async with httpx.AsyncClient(timeout=10) as bare:
        assert (await bare.get(f"{base}/files")).status_code == 403
        assert (await bare.get(f"{base}/files", headers={"X-Penna-Token": "wrong"})).status_code == 403
        assert (await bare.get(f"{base}/?t={app.token}", headers={"Host": f"evil.example:{app.port}"})).status_code == 403
        r = await bare.post(f"{base}/ask", headers={"X-Penna-Token": app.token, "Origin": "http://evil.example"},
                            content=b'{"prompt":"x"}')
        assert r.status_code == 403
        page = await bare.get(f"{base}/?t={app.token}")
    assert page.status_code == 200 and "penna" in page.text
    csp = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'nonce-" in csp
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in page.text and "__NONCE__" not in page.text
    assert "f.size > 50 * 1024 * 1024" in page.text and "__MAX_MB__" not in page.text   # 頁面先擋太大的檔案
    assert app.url == f"http://127.0.0.1:{app.port}/?t={app.token}"


@pytest.mark.asyncio
async def test_bad_requests(running):
    app, client = await running()
    assert (await client.get("/nope")).status_code == 404
    assert (await client.get("/ask")).status_code == 405
    assert (await client.post("/ask", content="{".encode())).status_code == 400
    assert (await client.post("/ask", content='{"prompt":"中文"}'.encode("cp950"))).status_code == 400
    assert (await client.post("/ask", content=b"[1]")).status_code == 400
    assert (await client.post("/ask", content=b'{"prompt":"  "}')).status_code == 400
    assert (await client.post("/answer", content=b'{"id":"none","allow":true}')).status_code == 404
    assert (await client.post("/stop")).json() == {"stopped": False}


@pytest.mark.parametrize("name", ["", ".", "..", "../x.txt", "a/b.txt", "a\\b.txt", "C:x", "x.txt.", "a\x01b",
                                  "NUL", "nul.txt", "COM1", "aux", "LPT1.log", ".env", "x" * 300, "CONIN$", "conout$.txt"])
def test_only_plain_file_names_are_accepted(name):
    with pytest.raises(Exception, match="不能當作檔名"):
        plain_file_name(name)


@pytest.mark.asyncio
async def test_files_downloads_and_uploads_follow_the_rules_and_are_audited(running):
    app, client = await running(deny=["Read(secret.txt)", "Write(blocked.txt)"])
    root = Path(app.agent.scope.workdir)
    (root / "報表.txt").write_text("內容", encoding="utf-8")
    (root / "secret.txt").write_text("x", encoding="utf-8")
    (root / ".hidden").write_text("x", encoding="utf-8")
    (root / "sub").mkdir()

    assert [f["name"] for f in (await client.get("/files")).json()] == ["報表.txt"]
    r = await client.get("/download", params={"name": "報表.txt"})
    assert r.status_code == 200 and r.content == "內容".encode("utf-8")
    assert "filename*=UTF-8''%E5%A0%B1%E8%A1%A8.txt" in r.headers["content-disposition"]
    assert (await client.get("/download", params={"name": "secret.txt"})).status_code == 403
    assert (await client.get("/download", params={"name": "../work/報表.txt"})).status_code == 400
    assert (await client.get("/download", params={"name": "missing.txt"})).status_code == 404

    up = await client.post("/upload", headers={"X-Filename": "%E6%96%B0.csv"}, content=b"a,b\n")
    assert up.status_code == 200 and (root / "新.csv").read_bytes() == b"a,b\n"
    assert (await client.post("/upload", headers={"X-Filename": "%E6%96%B0.csv"}, content=b"x")).status_code == 409
    assert (await client.post("/upload", headers={"X-Filename": "blocked.txt"}, content=b"x")).status_code == 403
    assert not (root / "blocked.txt").exists()

    rows = [(r["tool"], r["decision"], r["target"]["file_path"]) for r in audit_rows(app)]
    assert rows == [("WebDownload", "allow", "報表.txt"), ("WebDownload", "deny", "secret.txt"),
                    ("WebUpload", "allow", "新.csv"), ("WebUpload", "deny", "blocked.txt")]
    assert all(r["agent"] == "user" for r in audit_rows(app))


@pytest.mark.asyncio
async def test_required_audit_log_that_fails_blocks_file_actions(running):
    app, client = await running()
    (Path(app.agent.scope.workdir) / "a.txt").write_text("x", encoding="utf-8")
    app.agent.services.audit.required, app.agent.services.audit.failed = True, "disk full"
    r = await client.get("/download", params={"name": "a.txt"})
    assert r.status_code == 403 and "稽核紀錄" in r.json()["error"]


async def _ask_and_answer(client: httpx.AsyncClient, answer: dict | None) -> list[dict]:
    events = []
    async with client.stream("POST", "/ask", content=json.dumps({"prompt": "寫檔"}).encode()) as r:
        assert r.status_code == 200
        async for e in lines(r):
            events.append(e)
            if e["type"] == "permission_request" and answer is not None:
                busy = await client.post("/ask", content=b'{"prompt":"again"}')
                assert busy.status_code == 409
                reply = await client.post("/answer", content=json.dumps({"id": e["tool_call_id"], **answer}).encode())
                assert reply.status_code == 200
    return events


@pytest.mark.asyncio
async def test_a_tool_call_that_needs_confirmation_waits_for_the_browser(running):
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}), text("寫好了"))
    events = await _ask_and_answer(client, {"allow": True})
    assert (Path(app.agent.scope.workdir) / "a.txt").read_text(encoding="utf-8") == "hi"
    types = [e["type"] for e in events]
    assert types.index("permission_request") < types.index("tool_result") and types[-1] == "done"
    assert events[-1]["final_text"] == "寫好了"


@pytest.mark.asyncio
async def test_a_refusal_in_the_browser_stops_the_tool_call(running):
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}), text("好"))
    events = await _ask_and_answer(client, {"allow": False, "reason": "不要"})
    assert not (Path(app.agent.scope.workdir) / "a.txt").exists()
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["is_error"] and "不要" in result["content"]


@pytest.mark.asyncio
async def test_closing_the_tab_while_a_question_waits_stops_the_run(running):
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}), text("好"))
    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] == "permission_request":
                break
    for _ in range(100):
        if app.running.done():
            break
        await asyncio.sleep(0.02)
    assert app.running.done() and not app.pending
    assert not (Path(app.agent.scope.workdir) / "a.txt").exists()


@pytest.mark.asyncio
async def test_stop_cancels_the_running_question(running):
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}), text("好"))
    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] == "permission_request":
                assert (await client.post("/stop")).json() == {"stopped": True}
    assert app.running.done() and not (Path(app.agent.scope.workdir) / "a.txt").exists()


@pytest.mark.asyncio
async def test_the_conversation_continues_across_questions(running):
    app, client = await running(text("第一"), text("第二"))
    for prompt in ("一", "二"):
        async with client.stream("POST", "/ask", content=json.dumps({"prompt": prompt}).encode()) as r:
            [e async for e in lines(r)]
    second = app.agent.scope.model.requests[1]
    assert [m["content"] for m in second if m["role"] == "user"][-2:] == ["一", "二"]


def test_penna_web_is_a_subcommand():
    args = parse_args(["web", "--port", "8123", "--no-browser"])
    assert args.web and args.port == 8123 and args.no_browser


@pytest.mark.asyncio
async def test_serve_prints_the_address_and_runs_until_cancelled(tmp_path):
    app_root = tmp_path / "w"
    app_root.mkdir()
    probe = make_app(app_root)
    out = io.StringIO()
    task = asyncio.ensure_future(serve(probe.agent, Console(file=out, width=200), open_browser=False))
    for _ in range(100):
        if "?t=" in out.getvalue():
            break
        await asyncio.sleep(0.02)
    url = next(line for line in out.getvalue().splitlines() if line.startswith("http://127.0.0.1:"))
    async with httpx.AsyncClient(timeout=10) as client:
        assert (await client.get(url)).status_code == 200
    task.cancel()
    assert await task == 0


async def raw(app: WebApp, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", app.port)
    writer.write(data)
    await writer.drain()
    if not data:
        writer.write_eof()
    out = await reader.read()
    writer.close()
    return out


@pytest.mark.asyncio
async def test_malformed_http_requests_get_clear_errors(running):
    app, _client = await running()
    host = f"Host: 127.0.0.1:{app.port}\r\nX-Penna-Token: {app.token}\r\n"
    assert await raw(app, b"") == b""
    assert b" 400 " in await raw(app, b"NONSENSE\r\n\r\n")
    assert b" 400 " in await raw(app, f"POST /ask HTTP/1.1\r\n{host}Content-Length: x\r\n\r\n".encode())
    assert b" 413 " in await raw(app, f"POST /upload HTTP/1.1\r\n{host}Content-Length: 999999999999\r\n\r\n".encode())
    assert b" 400 " in await raw(app, b"GET / HTTP/1.1\r\nX: " + b"a" * 70_000 + b"\r\n\r\n")


@pytest.mark.asyncio
async def test_an_unanswered_confirmation_is_a_refusal(running, monkeypatch):
    monkeypatch.setattr("penna.cli.web.PERMISSION_TIMEOUT_S", 0.05)
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}), text("好"))
    events = await _ask_and_answer(client, None)
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["is_error"] and "沒有人回應" in result["content"]


@pytest.mark.asyncio
async def test_without_an_audit_log_file_actions_still_work(running):
    app, client = await running()
    app.agent.services.audit = None
    (Path(app.agent.scope.workdir) / "a.txt").write_text("x", encoding="utf-8")
    assert (await client.get("/download", params={"name": "a.txt"})).status_code == 200


@pytest.mark.asyncio
async def test_penna_web_starts_from_the_command_line(isolated_env, capsys):
    from penna.cli.app import amain

    from .test_cov_cli_commands import _sse, _start_stub
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
              ("POST", "/v1/chat/completions"): (200, _sse("好"))}
    stub, url, _hits = await _start_stub(routes)
    task = asyncio.ensure_future(amain(["web", "--workdir", str(isolated_env), "--base-url", url, "--model", "m",
                                        "--trust", "--no-browser"]))
    printed = ""
    try:
        for _ in range(200):
            printed += capsys.readouterr().out
            if "?t=" in printed:
                break
            await asyncio.sleep(0.02)
        page = next(line for line in printed.splitlines() if line.startswith("http://127.0.0.1:"))
        async with httpx.AsyncClient(timeout=10) as client:
            assert (await client.get(page)).status_code == 200
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        stub.close()
        await stub.wait_closed()


def test_web_and_print_cannot_be_combined():
    from penna.cli.app import amain
    with pytest.raises(SystemExit, match="penna web"):
        asyncio.run(amain(["web", "-p", "x"]))


@pytest.mark.asyncio
async def test_windows_file_errors_get_readable_answers(running, monkeypatch):
    app, client = await running()
    (Path(app.agent.scope.workdir) / "book.xlsx").write_bytes(b"x")

    def locked(self):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "read_bytes", locked)
    r = await client.get("/download", params={"name": "book.xlsx"})
    assert r.status_code == 409 and "請先關掉" in r.json()["error"]

    def no_space(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("penna.cli.web.open", no_space, raising=False)
    r = await client.post("/upload", headers={"X-Filename": "new.csv"}, content=b"x")
    assert r.status_code == 409 and "No space left" in r.json()["error"]


@pytest.mark.asyncio
async def test_upload_is_refused_before_writing_when_the_audit_log_is_broken(running):
    app, client = await running()
    app.agent.services.audit.required, app.agent.services.audit.failed = True, "disk full"
    r = await client.post("/upload", headers={"X-Filename": "new.csv"}, content=b"x")
    assert r.status_code == 403 and not (Path(app.agent.scope.workdir) / "new.csv").exists()


@pytest.mark.asyncio
async def test_the_page_reloads_without_the_token_in_the_address(running):
    app, _client = await running()
    async with httpx.AsyncClient(timeout=10) as bare:
        r = await bare.get(f"http://127.0.0.1:{app.port}/")
        assert r.status_code == 200 and "沒有 penna 的密鑰" in r.text
        assert (await bare.get(f"http://127.0.0.1:{app.port}/files")).status_code == 403


@pytest.mark.asyncio
async def test_unexpected_errors_are_reported_not_dropped(running, monkeypatch):
    from penna.runtime import events as ev

    async def broken_run(prompt, agent, **kw):
        yield ev.TextDelta(text="partial")
        raise RuntimeError("hook exploded")
    app, client = await running()
    app.run = broken_run
    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        events = [e async for e in lines(r)]
    assert events[-1] == {"type": "error", "message": "RuntimeError: hook exploded"}

    async def boom(*a):
        raise RuntimeError("bug")
    monkeypatch.setattr(app, "_files", boom)
    r = await client.get("/files")
    assert r.status_code == 500 and "bug" in r.json()["error"]


def test_the_page_never_parses_model_text_as_html():
    """模型回答用 createElement 與 textContent 排版；任何會解讀 HTML 的 API 都不能出現在頁面裡。"""
    from penna.cli.web_page import PAGE

    for api in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "DOMParser", "createContextualFragment"):
        assert api not in PAGE, api
    assert "md(el.raw)" in PAGE and 'class="msg' in PAGE



@pytest.mark.asyncio
async def test_an_office_lock_file_does_not_break_the_file_list(running):
    """Excel 開著 total.xlsx 時資料夾裡有 ~$total.xlsx；以前 /files 因此回 500，頁面顯示「無法列出檔案」。"""
    app, client = await running()
    (app.workdir / "total.xlsx").write_bytes(b"x")
    (app.workdir / "~$total.xlsx").write_bytes(b"lock")
    r = await client.get("/files")
    assert r.status_code == 200 and [f["name"] for f in r.json()] == ["total.xlsx"]   # 鎖定檔不列給使用者
    assert (await client.get("/download", params={"name": "~$total.xlsx"})).status_code == 400   # 也不能下載


@pytest.mark.asyncio
async def test_a_lone_surrogate_in_the_model_text_does_not_break_the_event_stream(running):
    app, client = await running(text("a\ud800b"))
    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        events = [e async for e in lines(r)]
    assert events and not any(e["type"] == "error" for e in events)
    assert not app.running.done() or app.running.exception() is None


@pytest.mark.asyncio
async def test_send_writes_a_lone_surrogate_instead_of_raising():
    from penna.cli.web import send

    chunks: list[bytes] = []

    class Writer:
        def write(self, data: bytes) -> None:
            chunks.append(data)

        async def drain(self) -> None:
            pass

    await send(Writer(), 200, {"text": "a\ud800b"})
    assert json.loads(chunks[0].split(b"\r\n\r\n", 1)[1].decode("utf-8")) == {"text": "a\ud800b"}
