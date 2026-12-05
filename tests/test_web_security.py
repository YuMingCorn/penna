"""penna web 的安全行為：回答的型別、重複的確認編號、檔案名稱與大小、上傳的稽核與清理、連線與逾時。"""

from __future__ import annotations

import json
from collections.abc import Awaitable

import httpx
import pytest

from .fake import call, text
from .test_web import lines, running  # noqa: F401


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
