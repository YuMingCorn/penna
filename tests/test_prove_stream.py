from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from penna.model.client import OpenAIModel
from penna.runtime import events as ev

THREE_CUT_BODY_STRIDE = 7


class BodyStream(httpx.AsyncByteStream):
    def __init__(self, parts: list[bytes]) -> None:
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            yield part


def sse(deltas: list[dict], *, usage: dict | None = None, newline: bytes = b"\n\n", ensure_ascii: bool = False) -> bytes:
    lines = [b"data: " + json.dumps({"choices": [{"delta": d}]}, ensure_ascii=ensure_ascii).encode() + newline
             for d in deltas]
    if usage:
        lines.append(b"data: " + json.dumps({"choices": [], "usage": usage}).encode() + newline)
    return b"".join(lines) + b"data: [DONE]" + newline


async def read_events(parts: list[bytes]) -> list[ev.Event]:
    model = OpenAIModel(base_url="http://stream.invalid/v1", api_key="k", model="m")
    return [e async for e in model._read(httpx.Response(200, stream=BodyStream(parts)))]


def folded(events: list[ev.Event]) -> tuple:
    text, thinking, calls, usage = [], [], {}, None
    for e in events:
        if isinstance(e, ev.TextDelta):
            text.append(e.text)
        elif isinstance(e, ev.ThinkingDelta):
            thinking.append(e.text)
        elif isinstance(e, ev.ToolCallStart):
            calls[e.index] = [e.id, e.name, ""]
        elif isinstance(e, ev.ToolCallArgsDelta):
            calls[e.index][2] += e.text
        elif isinstance(e, ev.Usage):
            usage = (e.prompt_tokens, e.completion_tokens, e.cached_tokens)
    return "".join(text), "".join(thinking), {k: tuple(v) for k, v in calls.items()}, usage


def mixed_body(newline: bytes) -> bytes:
    return sse([
        {"reasoning_content": "plan é"},
        {"content": "<think>inner "}, {"content": "中</think>answer 😀 "}, {"content": "tail"},
        {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "Read", "arguments": '{"path": "é'}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '中😀.txt"}'}}]},
        {"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "Glob", "arguments": "{}"}}]},
    ], usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}, newline=newline)


def cut_into(body: bytes, cuts: tuple[int, ...]) -> list[bytes]:
    points = [0, *cuts, len(body)]
    return [body[a:b] for a, b in zip(points, points[1:])]


@pytest.mark.parametrize("newline", [b"\n\n", b"\r\n\r\n", b"\r\r"], ids=["lf", "crlf", "cr"])
def test_sse_stream_result_does_not_depend_on_where_the_bytes_are_cut(newline):
    body = mixed_body(newline)

    async def main() -> None:
        expected = folded(await read_events([body]))
        assert expected[0] == "answer 😀 tail" and expected[1] == "plan éinner 中"
        assert expected[2] == {0: ("call_a", "Read", '{"path": "é中😀.txt"}'), 1: ("call_b", "Glob", "{}")}
        for cut in range(1, len(body)):
            assert folded(await read_events(cut_into(body, (cut,)))) == expected, cut
        for first in range(1, len(body), THREE_CUT_BODY_STRIDE):
            for second in range(first + 1, len(body), THREE_CUT_BODY_STRIDE * 5):
                assert folded(await read_events(cut_into(body, (first, second)))) == expected, (first, second)

    asyncio.run(main())


