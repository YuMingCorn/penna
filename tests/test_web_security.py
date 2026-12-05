from __future__ import annotations

import asyncio
import builtins
import json
import sys
from collections.abc import Awaitable
from pathlib import Path

import httpx
import pytest

from penna.cli.web import HttpError, Request, plain_file_name
from penna.runtime import events as ev

from .fake import call, text
from .test_web import audit_rows, lines, raw, running  # noqa: F401


async def stream_ask(client: httpx.AsyncClient, on_event, prompt: str = "寫檔") -> list[dict]:
    events = []
    async with client.stream("POST", "/ask", content=json.dumps({"prompt": prompt}).encode()) as response:
        assert response.status_code == 200
        async for event in lines(response):
            events.append(event)
            await on_event(event)
    return events


def post_answer(client: httpx.AsyncClient, **fields) -> Awaitable[httpx.Response]:
    return client.post("/answer", content=json.dumps(fields).encode())


WRITE_A = call("Write", {"file_path": "a.txt", "content": "hi"})


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", ["false", "true", "yes", "", 1, 0, None, [], {}])
async def test_only_a_json_true_allows_the_tool(running, allow):
    app, client = await running(WRITE_A, text("好"))

    async def answer(event):
        if event["type"] == "permission_request":
            assert (await post_answer(client, id=event["tool_call_id"], allow=allow)).status_code == 200

    events = await stream_ask(client, answer)
    assert not (app.workdir / "a.txt").exists()
    assert next(e for e in events if e["type"] == "tool_result")["is_error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("always", ["false", "true", "yes", "", 1, 0, None, [], {}, False])
async def test_only_a_json_true_remembers_the_grant(running, always):
    app, client = await running(WRITE_A, call("Write", {"file_path": "b.txt", "content": "hi"}), text("好"))
    cards = []

    async def answer(event):
        if event["type"] != "permission_request":
            return
        cards.append(event["tool_call_id"])
        allow = len(cards) == 1
        assert (await post_answer(client, id=event["tool_call_id"], allow=allow, always=always)).status_code == 200

    await stream_ask(client, answer)
    assert len(cards) == 2
    assert (app.workdir / "a.txt").exists() and not (app.workdir / "b.txt").exists()


@pytest.mark.asyncio
async def test_always_true_remembers_the_grant_for_the_next_write(running):
    app, client = await running(WRITE_A, call("Write", {"file_path": "b.txt", "content": "hi"}), text("好"))
    cards = []

    async def answer(event):
        if event["type"] == "permission_request":
            cards.append(event["tool_call_id"])
            assert (await post_answer(client, id=event["tool_call_id"], allow=True, always=True)).status_code == 200

    await stream_ask(client, answer)
    assert len(cards) == 1
    assert (app.workdir / "a.txt").exists() and (app.workdir / "b.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [None, 5, ["x"], {"a": 1}, True])
async def test_ask_needs_a_string_prompt(running, prompt):
    app, client = await running(text("不該被呼叫"))
    r = await client.post("/ask", content=json.dumps({"prompt": prompt}).encode())
    assert r.status_code == 400
    assert app.agent.scope.model.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("card_id", [5, None, ["x"], {"a": 1}])
async def test_answer_needs_a_string_id(running, card_id):
    app, client = await running()
    assert (await post_answer(client, id=card_id, allow=True)).status_code == 400


def permission_request(card_id: str, tool: str) -> ev.PermissionRequest:
    return ev.PermissionRequest(tool_call_id=card_id, tool=tool, args={}, reason="需要確認")


def user_question(card_id: str) -> ev.UserQuestion:
    return ev.UserQuestion(tool_call_id=card_id, questions=[ev.Question(header="顏色", question="哪一個？")])


async def wait_until(condition, seconds: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)


async def settle(*tasks: asyncio.Future, seconds: float = 2.0) -> None:
    done, waiting = await asyncio.wait(tasks, timeout=seconds)
    for task in waiting:
        task.cancel()
    assert not waiting, "a waiting confirmation was left unanswered"


@pytest.mark.asyncio
async def test_two_confirmations_with_one_id_are_both_refused_so_one_click_cannot_release_the_other(running):
    app, client = await running()
    harmless = asyncio.ensure_future(app._can_use_tool(permission_request("dup", "Write")))
    await wait_until(lambda: "dup" in app.pending)
    dangerous = asyncio.ensure_future(app._can_use_tool(permission_request("dup", "Bash")))
    clicked_allow = await post_answer(client, id="dup", allow=True)
    await settle(harmless, dangerous)
    assert clicked_allow.status_code == 404
    assert [harmless.result().allow, dangerous.result().allow] == [False, False]
    assert not app.pending


@pytest.mark.asyncio
async def test_a_question_and_a_confirmation_with_one_id_are_both_refused(running):
    app, client = await running()
    card = asyncio.ensure_future(app._can_use_tool(permission_request("dup", "Bash")))
    await wait_until(lambda: "dup" in app.pending)
    question = asyncio.ensure_future(app._ask_user(user_question("dup")))
    clicked_allow = await post_answer(client, id="dup", allow=True)
    await settle(card, question)
    assert clicked_allow.status_code == 404
    assert card.result().allow is False and question.result() is None
    assert not app.pending and not app.questions


@pytest.mark.asyncio
async def test_two_questions_with_one_id_are_both_left_unanswered(running):
    app, client = await running()
    first = asyncio.ensure_future(app._ask_user(user_question("dup")))
    await wait_until(lambda: "dup" in app.questions)
    second = asyncio.ensure_future(app._ask_user(user_question("dup")))
    await settle(first, second)
    assert first.result() is None and second.result() is None
    assert not app.questions


@pytest.mark.asyncio
async def test_an_id_can_be_reused_once_its_confirmation_is_answered(running):
    app, client = await running()
    for allow in (True, False):
        card = asyncio.ensure_future(app._can_use_tool(permission_request("again", "Write")))
        await wait_until(lambda: "again" in app.pending)
        assert (await post_answer(client, id="again", allow=allow)).status_code == 200
        await settle(card)
        assert card.result().allow is allow


@pytest.mark.asyncio
async def test_a_denied_name_is_refused_the_same_way_whether_or_not_the_file_exists(running):
    app, client = await running(deny=["Read(secret*)"])
    (app.workdir / "secret.txt").write_text("x", encoding="utf-8")
    existing = await client.get("/download", params={"name": "secret.txt"})
    missing = await client.get("/download", params={"name": "secret-missing.txt"})
    assert existing.status_code == missing.status_code == 403
    assert existing.json() == missing.json()
    assert (await client.get("/download", params={"name": "open-missing.txt"})).status_code == 404


@pytest.mark.parametrize("name", ["COM¹", "COM².txt", "COM³", "LPT¹.log", "lpt²", "LPT³.tar.gz", "com¹ .txt"])
def test_superscript_device_names_are_not_file_names(name):
    with pytest.raises(HttpError, match="不能當作檔名"):
        plain_file_name(name)


@pytest.mark.parametrize("name", ["COM", "COM10.txt", "LPT.txt", "COM¹a.txt", "xCOM¹.txt", "報表.txt"])
def test_names_that_only_look_like_devices_are_file_names(name):
    assert plain_file_name(name) == name


def upload_request(app: WebApp, *extra_headers: str, body: bytes = b"0123456789") -> bytes:
    head = ["POST /upload HTTP/1.1", f"Host: 127.0.0.1:{app.port}", f"X-Penna-Token: {app.token}", "X-Filename: n.txt",
            *extra_headers]
    return "\r\n".join(head).encode("latin-1") + b"\r\n\r\n" + body


@pytest.mark.asyncio
@pytest.mark.parametrize("length", ["1_0", "+10", "-0", "-10", "1 0", "0x0a", "10.0", ""])
async def test_content_length_must_be_ascii_digits(running, length):
    app, _client = await running()
    response = await raw(app, upload_request(app, f"Content-Length: {length}"))
    assert b" 400 " in response
    assert not (app.workdir / "n.txt").exists()


@pytest.mark.asyncio
async def test_a_plain_content_length_still_uploads(running):
    app, _client = await running()
    assert b" 200 " in await raw(app, upload_request(app, "Content-Length: 10"))
    assert (app.workdir / "n.txt").read_bytes() == b"0123456789"


@pytest.mark.asyncio
async def test_a_chunked_upload_is_refused_instead_of_stored_empty(running):
    app, _client = await running()
    response = await raw(app, upload_request(app, "Transfer-Encoding: chunked", body=b"a\r\n0123456789\r\n0\r\n\r\n"))
    assert b" 400 " in response
    assert not (app.workdir / "n.txt").exists()


class FullDiskFile:
    def __init__(self, file):
        self.file = file

    def __enter__(self):
        self.file.__enter__()
        return self

    def __exit__(self, *exc):
        return self.file.__exit__(*exc)

    def write(self, data):
        raise OSError(28, "No space left on device")


def open_that_cannot_write(path, mode):
    return FullDiskFile(builtins.open(path, mode))


@pytest.mark.asyncio
async def test_a_failed_write_leaves_no_partial_file_and_the_name_stays_usable(running, monkeypatch):
    app, client = await running()
    monkeypatch.setattr("penna.cli.web.open", open_that_cannot_write, raising=False)
    failed = await client.post("/upload", headers={"X-Filename": "report.csv"}, content=b"a,b\n")
    assert failed.status_code == 409 and "No space left" in failed.json()["error"]
    assert not (app.workdir / "report.csv").exists()
    assert [row["error"] for row in audit_rows(app)] == [False, True]
    monkeypatch.undo()
    retried = await client.post("/upload", headers={"X-Filename": "report.csv"}, content=b"a,b\n")
    assert retried.status_code == 200 and (app.workdir / "report.csv").read_bytes() == b"a,b\n"


@pytest.mark.asyncio
async def test_an_upload_that_hits_an_existing_name_never_touches_that_file(running, monkeypatch):
    app, client = await running()
    (app.workdir / "report.csv").write_bytes(b"original")
    monkeypatch.setattr("penna.cli.web.open", open_that_cannot_write, raising=False)
    refused = await client.post("/upload", headers={"X-Filename": "report.csv"}, content=b"new")
    assert refused.status_code == 409
    assert (app.workdir / "report.csv").read_bytes() == b"original"


@pytest.mark.asyncio
async def test_an_upload_whose_audit_record_cannot_be_written_leaves_no_file_when_the_audit_is_required(running, tmp_path):
    app, client = await running()
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    audit = app.agent.services.audit
    audit.path, audit.required = blocker / "audit.jsonl", True
    refused = await client.post("/upload", headers={"X-Filename": "report.csv"}, content=b"a,b\n")
    assert refused.status_code == 403 and "稽核紀錄" in refused.json()["error"]
    assert not (app.workdir / "report.csv").exists()


@pytest.mark.asyncio
async def test_an_upload_still_works_when_an_optional_audit_log_cannot_be_written(running, tmp_path):
    app, client = await running()
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    app.agent.services.audit.path = blocker / "audit.jsonl"
    stored = await client.post("/upload", headers={"X-Filename": "report.csv"}, content=b"a,b\n")
    assert stored.status_code == 200 and (app.workdir / "report.csv").read_bytes() == b"a,b\n"


class MemoryWriter:
    def __init__(self, drain_yields: bool = False):
        self.chunks: list[bytes] = []
        self.drain_yields = drain_yields

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        if self.drain_yields:
            await asyncio.sleep(0)

    def sent(self) -> bytes:
        return b"".join(self.chunks)


def ask_request(prompt: str) -> Request:
    return Request("POST", "/ask", {}, {}, json.dumps({"prompt": prompt}).encode())


@pytest.mark.asyncio
async def test_a_second_ask_is_refused_even_when_the_first_yields_while_sending_its_headers(running):
    app, _client = await running()
    started, release = [], asyncio.Event()

    async def blocked_run(prompt, agent, **kwargs):
        started.append(prompt)
        await release.wait()
        yield ev.TextDelta(text=prompt)

    app.run = blocked_run
    first = asyncio.ensure_future(app._ask(ask_request("a"), asyncio.StreamReader(), MemoryWriter(drain_yields=True)))
    second = asyncio.ensure_future(app._ask(ask_request("b"), asyncio.StreamReader(), MemoryWriter(drain_yields=True)))
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(first, second, return_exceptions=True)
    assert started == ["a"]
    assert isinstance(second.exception(), HttpError) and second.exception().status == 409


@pytest.mark.asyncio
async def test_the_end_of_one_ask_does_not_cancel_an_ask_that_started_just_before_it_returned(running):
    app, _client = await running()
    loop = asyncio.get_running_loop()
    second_writer, second_cancelled = MemoryWriter(), []
    second: list[asyncio.Future] = []

    async def second_run(prompt, agent, **kwargs):
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            second_cancelled.append(prompt)
            raise
        yield ev.TextDelta(text=prompt)

    def start_second() -> None:
        app.run = second_run
        second.append(asyncio.ensure_future(app._ask(ask_request("b"), asyncio.StreamReader(), second_writer)))

    async def first_run(prompt, agent, **kwargs):
        loop.call_soon(start_second)
        yield ev.TextDelta(text=prompt)

    app.run = first_run
    await app._ask(ask_request("a"), asyncio.StreamReader(), MemoryWriter())
    await second[0]
    assert second_cancelled == []
    assert b'"text": "b"' in second_writer.sent()


async def exchange(app: WebApp, head: str, body: bytes = b"", *, seconds: float = 3.0) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", app.port)
    try:
        writer.write(head.encode("latin-1") + b"\r\n\r\n" + body)
        await writer.drain()
        status_and_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), seconds)
        length = int(next(line.split(b":")[1] for line in status_and_headers.split(b"\r\n")
                          if line.lower().startswith(b"content-length")))
        return status_and_headers + await asyncio.wait_for(reader.readexactly(length), seconds)
    finally:
        writer.close()


def head_lines(app: WebApp, request_line: str, *headers: str, token: str | None = None) -> str:
    token = app.token if token is None else token
    return "\r\n".join([request_line, f"Host: 127.0.0.1:{app.port}", f"X-Penna-Token: {token}", *headers])


@pytest.mark.asyncio
async def test_a_wrong_token_is_refused_without_waiting_for_the_body(running):
    app, _client = await running()
    head = head_lines(app, "POST /upload HTTP/1.1", "X-Filename: n.txt", "Content-Length: 1000000", token="wrong")
    assert b" 403 " in await exchange(app, head)
    assert not (app.workdir / "n.txt").exists()


@pytest.mark.asyncio
async def test_a_refused_request_with_a_body_still_gets_its_answer(running):
    app, _client = await running()
    body = b"x" * 900_000
    head = head_lines(app, "POST /upload HTTP/1.1", "X-Filename: n.txt", f"Content-Length: {len(body)}", token="wrong")
    assert b" 403 " in await exchange(app, head, body)
    assert not (app.workdir / "n.txt").exists()


@pytest.mark.asyncio
async def test_a_foreign_host_never_gets_its_body_read(running):
    app, _client = await running()
    head = "\r\n".join(["POST /upload HTTP/1.1", f"Host: evil.example:{app.port}", f"X-Penna-Token: {app.token}",
                        "X-Filename: n.txt", "Content-Length: 1000000"])
    assert b" 403 " in await exchange(app, head)


@pytest.mark.asyncio
async def test_a_stalled_request_head_times_out(running, monkeypatch):
    monkeypatch.setattr("penna.cli.web.READ_TIMEOUT_S", 0.2)
    app, _client = await running()
    reader, writer = await asyncio.open_connection("127.0.0.1", app.port)
    writer.write(b"GET /files HTTP/1.1\r\nHost:")
    await writer.drain()
    assert b" 408 " in await asyncio.wait_for(reader.read(), 3)
    writer.close()


@pytest.mark.asyncio
async def test_a_stalled_request_body_times_out_and_stores_nothing(running, monkeypatch):
    monkeypatch.setattr("penna.cli.web.READ_TIMEOUT_S", 0.2)
    app, _client = await running()
    head = head_lines(app, "POST /upload HTTP/1.1", "X-Filename: n.txt", "Content-Length: 10")
    assert b" 408 " in await exchange(app, head, b"abc")
    assert not (app.workdir / "n.txt").exists()


@pytest.mark.asyncio
async def test_a_trickled_request_body_times_out_as_a_whole(running, monkeypatch):
    monkeypatch.setattr("penna.cli.web.BODY_TIMEOUT_S", 0.6)
    app, _client = await running()
    reader, writer = await asyncio.open_connection("127.0.0.1", app.port)
    head = head_lines(app, "POST /upload HTTP/1.1", "X-Filename: n.txt", "Content-Length: 100")
    writer.write((head + "\r\n\r\n").encode())
    for _ in range(3):
        writer.write(b"x")
        await writer.drain()
        await asyncio.sleep(0.15)
    try:
        assert b" 408 " in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
    finally:
        writer.close()
    assert not (app.workdir / "n.txt").exists()


@pytest.mark.asyncio
async def test_connections_beyond_the_limit_are_turned_away_until_others_close(running, monkeypatch):
    monkeypatch.setattr("penna.cli.web.MAX_CONNECTIONS", 2)
    app, _client = await running()
    idle = [await asyncio.open_connection("127.0.0.1", app.port) for _ in range(2)]
    await wait_until(lambda: app.connections == 2)
    assert b" 503 " in await exchange(app, head_lines(app, "GET /files HTTP/1.1"))
    for _reader, writer in idle:
        writer.close()
    await wait_until(lambda: app.connections == 0)
    assert b" 200 " in await exchange(app, head_lines(app, "GET /files HTTP/1.1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["//[", "http://[::1", "//[::1]x/"])
async def test_a_malformed_request_target_is_a_400_not_a_server_error(running, target):
    app, _client = await running()
    assert b" 400 " in await exchange(app, head_lines(app, f"GET {target} HTTP/1.1"))


def short_alias(path: Path) -> str | None:
    if sys.platform != "win32":
        return None
    import ctypes
    buffer = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 260)
    alias = Path(buffer.value).name
    return alias if alias and alias.lower() != path.name.lower() else None


@pytest.mark.asyncio
async def test_a_short_alias_cannot_reach_a_hidden_dot_file(running):
    app, client = await running()
    hidden = app.workdir / ".hidden-notes.txt"
    hidden.write_text("private", encoding="utf-8")
    alias = short_alias(hidden)
    if alias is None:
        pytest.skip("this volume has no 8.3 alias for the file")
    answer = await client.get("/download", params={"name": alias})
    assert answer.status_code == 400 and b"private" not in answer.content
    assert [f["name"] for f in (await client.get("/files")).json()] == []


@pytest.mark.asyncio
async def test_a_link_that_points_outside_the_folder_is_neither_listed_nor_downloadable(running, tmp_path):
    app, client = await running()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (app.workdir / "inside.txt").write_text("inside", encoding="utf-8")
    try:
        (app.workdir / "link.txt").symlink_to(outside)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    assert [f["name"] for f in (await client.get("/files")).json()] == ["inside.txt"]
    answer = await client.get("/download", params={"name": "link.txt"})
    assert answer.status_code == 403 and b"outside" not in answer.content
    assert (await client.get("/download", params={"name": "inside.txt"})).content == b"inside"


def test_a_deeply_nested_request_body_is_a_400_not_a_crash():
    body = b"[" * 200_000 + b"]" * 200_000
    with pytest.raises(HttpError) as refused:
        Request("POST", "/ask", {}, {}, body).json()
    assert refused.value.status == 400
