"""Deterministic local asyncio HTTP SSE cassette replay tests.

Zero external HTTP/mocking dependencies: uses asyncio.start_server to replay
real-world OpenAI, Gemini OpenAI-compatible, HTTP 429 Retry-After, and
Strata/Qwen wire formats against OpenAIModel and loop.query().
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query
from agent_harness.model.client import OpenAIModel
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Local asyncio HTTP SSE Cassette Replay Server (zero external dependencies)
# ---------------------------------------------------------------------------

@dataclass
class CassetteResponse:
    status: int = 200
    reason: str = "OK"
    headers: dict[str, str] = field(default_factory=dict)
    sse_chunks: list[dict[str, Any]] | None = None
    json_body: dict[str, Any] | None = None


def sse_response(*chunks: dict[str, Any]) -> CassetteResponse:
    return CassetteResponse(status=200, reason="OK", sse_chunks=list(chunks))


def error_response(
    status: int,
    reason: str,
    body: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> CassetteResponse:
    return CassetteResponse(
        status=status,
        reason=reason,
        headers=dict(headers or {}),
        json_body=body,
    )


class CassetteServer:
    """Minimal HTTP/1.1 server that records requests and replays scripted SSE/JSON responses."""

    def __init__(self, responses: list[CassetteResponse]) -> None:
        self._responses = list(responses)
        self._cursor = 0
        self.requests: list[dict[str, Any]] = []
        self._server: asyncio.AbstractServer | None = None
        self.base_url: str = ""

    async def start(self) -> "CassetteServer":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        return self

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> "CassetteServer":
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _read_chunked(self, reader: asyncio.StreamReader) -> bytes:
        buf = bytearray()
        while True:
            size_line = await reader.readline()
            if not size_line:
                break
            size = int(size_line.strip().split(b";", 1)[0], 16)
            if size == 0:
                await reader.readuntil(b"\r\n")
                break
            buf.extend(await reader.readexactly(size))
            await reader.readexactly(2)  # trailing CRLF
        return bytes(buf)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head.decode("latin-1").split("\r\n")
            request_line = lines[0].split(" ")
            method = request_line[0]
            path = request_line[1] if len(request_line) > 1 else "/"
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            body_bytes = b""
            if "content-length" in headers:
                length = int(headers["content-length"])
                if length > 0:
                    body_bytes = await reader.readexactly(length)
            elif "chunked" in headers.get("transfer-encoding", "").lower():
                body_bytes = await self._read_chunked(reader)

            body_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else None
            self.requests.append(
                {"method": method, "path": path, "headers": headers, "body": body_json}
            )

            if self._cursor >= len(self._responses):
                resp = error_response(
                    500, "Internal Server Error", {"error": {"message": "Cassette exhausted"}}
                )
            else:
                resp = self._responses[self._cursor]
                self._cursor += 1

            if resp.sse_chunks is not None:
                head_lines = [
                    f"HTTP/1.1 {resp.status} {resp.reason}",
                    "Content-Type: text/event-stream; charset=utf-8",
                    "Cache-Control: no-cache",
                    "Connection: close",
                ]
                for k, v in resp.headers.items():
                    head_lines.append(f"{k}: {v}")
                writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1"))
                await writer.drain()
                for chunk in resp.sse_chunks:
                    frame = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                    writer.write(frame)
                    await writer.drain()
                writer.write(b"data: [DONE]\n\n")
                await writer.drain()
            else:
                payload = json.dumps(resp.json_body or {}, ensure_ascii=False).encode("utf-8")
                head_lines = [
                    f"HTTP/1.1 {resp.status} {resp.reason}",
                    "Content-Type: application/json",
                    f"Content-Length: {len(payload)}",
                    "Connection: close",
                ]
                for k, v in resp.headers.items():
                    head_lines.append(f"{k}: {v}")
                writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1") + payload)
                await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def _chunk(
    *,
    chunk_id: str = "chatcmpl-test",
    model: str = "test-model",
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        obj["usage"] = usage
    return obj


# ---------------------------------------------------------------------------
# Cassette 1: OpenAI standard — streamed delta.content + tool_calls + usage
# ---------------------------------------------------------------------------

async def test_cassette1_openai_standard_content_tool_calls_and_usage():
    cassette = [
        sse_response(
            _chunk(delta={"role": "assistant", "content": "Checking "}),
            _chunk(delta={"content": "file..."}),
            _chunk(
                delta={
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_std_1",
                            "type": "function",
                            "function": {"name": "Read", "arguments": '{"file_path":'},
                        }
                    ]
                }
            ),
            _chunk(
                delta={
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"arguments": ' "README.md"}'},
                        }
                    ]
                }
            ),
            _chunk(delta={}, finish_reason="tool_calls"),
            _chunk(
                delta=None,
                usage={"prompt_tokens": 42, "completion_tokens": 17, "total_tokens": 59},
            ),
        )
    ]

    async with CassetteServer(cassette) as server:
        model = OpenAIModel(base_url=server.base_url, api_key="test-key", model="gpt-4o-mini")
        try:
            events = [
                e
                async for e in model.stream(
                    [{"role": "user", "content": "read README.md"}],
                    [],
                )
            ]
        finally:
            await model.client.close()

    texts = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    args_str = "".join(e.text for e in events if isinstance(e, ev.ToolCallArgsDelta))
    usages = [e for e in events if isinstance(e, ev.Usage)]

    assert texts == "Checking file..."
    assert len(starts) == 1
    assert starts[0].id == "call_std_1"
    assert starts[0].name == "Read"
    assert json.loads(args_str) == {"file_path": "README.md"}
    assert len(usages) == 1
    assert usages[0].prompt_tokens == 42
    assert usages[0].completion_tokens == 17
    assert usages[0].total_tokens == 59


# ---------------------------------------------------------------------------
# Cassette 2: Gemini OpenAI-compatible — extra_content.google.thought_signature
#             emitted on ToolCallStart AND echoed verbatim on Turn 2
# ---------------------------------------------------------------------------

async def test_cassette2_gemini_thought_signature_echoed_in_turn2(tmp_path: Path):
    (tmp_path / "note.txt").write_text("hello from gemini cassette\n", encoding="utf-8")
    expected_extra = {"google": {"thought_signature": "EqoBCqUBAXLI2nx_gemini_sig_987654"}}

    turn1_sse = sse_response(
        _chunk(
            chunk_id="chatcmpl-gem-1",
            model="gemini-2.5-pro",
            delta={
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_gem_1",
                        "type": "function",
                        "function": {"name": "Read", "arguments": '{"file_path": "note.txt"}'},
                        "extra_content": expected_extra,
                    }
                ],
            },
            finish_reason="tool_calls",
        ),
        _chunk(
            chunk_id="chatcmpl-gem-1",
            model="gemini-2.5-pro",
            delta=None,
            usage={"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
        ),
    )
    turn2_sse = sse_response(
        _chunk(
            chunk_id="chatcmpl-gem-2",
            model="gemini-2.5-pro",
            delta={"role": "assistant", "content": "The file says hello from gemini cassette."},
            finish_reason="stop",
        ),
        _chunk(
            chunk_id="chatcmpl-gem-2",
            model="gemini-2.5-pro",
            delta=None,
            usage={"prompt_tokens": 80, "completion_tokens": 10, "total_tokens": 90},
        ),
    )

    async with CassetteServer([turn1_sse, turn2_sse]) as server:
        model = OpenAIModel(base_url=server.base_url, api_key="test-key", model="gemini-2.5-pro")
        try:
            ctx = AgentContext(
                workdir=tmp_path,
                model=model,
                permissions=PermissionEngine.from_strings(tmp_path, "default"),
            )
            session = Session.create(tmp_path, persist=False)
            events = [e async for e in query("read note.txt", ctx=ctx, session=session)]
        finally:
            await model.client.close()

    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert len(starts) == 1
    assert starts[0].id == "call_gem_1"
    assert starts[0].extra_content == expected_extra

    done = events[-1]
    assert isinstance(done, ev.Done)
    assert done.stop_reason == "end_turn"
    assert "hello from gemini cassette" in done.final_text

    # Turn 2 request body must echo extra_content verbatim on the assistant tool_call
    assert len(server.requests) == 2
    turn2_messages = server.requests[1]["body"]["messages"]
    assistant_tool_msgs = [
        m for m in turn2_messages if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert len(assistant_tool_msgs) == 1
    echoed_tc = assistant_tool_msgs[0]["tool_calls"][0]
    assert echoed_tc["id"] == "call_gem_1"
    assert echoed_tc["extra_content"] == expected_extra


# ---------------------------------------------------------------------------
# Cassette 3: HTTP 429 RateLimitError + Retry-After recovery (<0.1s)
# ---------------------------------------------------------------------------

async def test_cassette3_http_429_retry_after_recovery(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    cassette = [
        error_response(
            429,
            "Too Many Requests",
            {"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}},
            headers={"Retry-After": "5"},
        ),
        sse_response(
            _chunk(delta={"role": "assistant", "content": "Recovered after 429!"}),
            _chunk(delta={}, finish_reason="stop"),
            _chunk(
                delta=None,
                usage={"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            ),
        ),
    ]

    t0 = time.monotonic()
    async with CassetteServer(cassette) as server:
        model = OpenAIModel(base_url=server.base_url, api_key="test-key", model="gpt-4o-mini")
        # Force OpenAI SDK not to swallow 429 internally so OpenAIModel.stream()'s own handler runs
        model.client.max_retries = 0
        try:
            events = [
                e async for e in model.stream([{"role": "user", "content": "ping"}], [])
            ]
        finally:
            await model.client.close()
    elapsed = time.monotonic() - t0

    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    assert text == "Recovered after 429!"
    assert len(server.requests) == 2
    assert 5.0 in slept
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# Cassette 4: Strata / Qwen <think> + reasoning_content + tool call
#             ThinkingDelta & ToolCallStart separated; thinking NOT resent on Turn 2
# ---------------------------------------------------------------------------

async def test_cassette4_strata_qwen_thinking_and_tool_call_not_resent(tmp_path: Path):
    (tmp_path / "hello.txt").write_text("strata-ok\n", encoding="utf-8")

    turn1_sse = sse_response(
        _chunk(
            chunk_id="chatcmpl-qwen-1",
            model="qwen3.8-flash-next",
            delta={"role": "assistant", "reasoning_content": "SECRET_REASONING_FIELD "},
        ),
        _chunk(
            chunk_id="chatcmpl-qwen-1",
            model="qwen3.8-flash-next",
            delta={"content": "<think>SECRET_THINK_TAG</think>Reading hello.txt"},
        ),
        _chunk(
            chunk_id="chatcmpl-qwen-1",
            model="qwen3.8-flash-next",
            delta={
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_qwen_1",
                        "type": "function",
                        "function": {"name": "Read", "arguments": '{"file_path": "hello.txt"}'},
                    }
                ]
            },
            finish_reason="tool_calls",
        ),
        _chunk(
            chunk_id="chatcmpl-qwen-1",
            model="qwen3.8-flash-next",
            delta=None,
            usage={"prompt_tokens": 60, "completion_tokens": 25, "total_tokens": 85},
        ),
    )
    turn2_sse = sse_response(
        _chunk(
            chunk_id="chatcmpl-qwen-2",
            model="qwen3.8-flash-next",
            delta={"role": "assistant", "content": "File content is strata-ok."},
            finish_reason="stop",
        ),
        _chunk(
            chunk_id="chatcmpl-qwen-2",
            model="qwen3.8-flash-next",
            delta=None,
            usage={"prompt_tokens": 95, "completion_tokens": 8, "total_tokens": 103},
        ),
    )

    async with CassetteServer([turn1_sse, turn2_sse]) as server:
        model = OpenAIModel(base_url=server.base_url, api_key="local", model="qwen3.8-flash-next")
        try:
            ctx = AgentContext(
                workdir=tmp_path,
                model=model,
                permissions=PermissionEngine.from_strings(tmp_path, "default"),
            )
            session = Session.create(tmp_path, persist=False)
            events = [e async for e in query("read hello.txt", ctx=ctx, session=session)]
        finally:
            await model.client.close()

    thinking = "".join(e.text for e in events if isinstance(e, ev.ThinkingDelta))
    visible_text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]

    assert "SECRET_REASONING_FIELD" in thinking
    assert "SECRET_THINK_TAG" in thinking
    assert "SECRET_REASONING_FIELD" not in visible_text
    assert "SECRET_THINK_TAG" not in visible_text
    assert "<think>" not in visible_text
    assert "Reading hello.txt" in visible_text
    assert "File content is strata-ok." in visible_text
    assert len(starts) == 1
    assert starts[0].id == "call_qwen_1"
    assert starts[0].name == "Read"

    # Turn 2 request body must NOT contain _thinking, reasoning_content, or secret thinking text
    assert len(server.requests) == 2
    turn2_body = server.requests[1]["body"]
    turn2_serialized = json.dumps(turn2_body, ensure_ascii=False)
    assert "SECRET_REASONING_FIELD" not in turn2_serialized
    assert "SECRET_THINK_TAG" not in turn2_serialized
    for msg in turn2_body["messages"]:
        assert "_thinking" not in msg
        assert "reasoning_content" not in msg
