from __future__ import annotations

import asyncio
import itertools
import json
import re

import httpx
import pytest

from penna.model.client import OpenAIModel
from penna.model.thinking import CLOSE, OPEN, ThinkSplitter
from penna.runtime import events as ev

SPLITTER_ATOMS = ("a", OPEN, CLOSE, "<thi", "nk>")
MAX_ATOMS_TWO_CUTS = 4
MAX_ATOMS_THREE_CUTS = 3
THREE_CUT_STRIDE = 2
RAW_LINE_SEPARATORS = (" ", " ", "\x85")
TOOL_ARGUMENTS = '{"path": "é中😀.txt", "n": 1}'
THREE_CUT_BODY_STRIDE = 7


def merged(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for kind, text in pieces:
        if out and out[-1][0] == kind:
            out[-1] = (kind, out[-1][1] + text)
        else:
            out.append((kind, text))
    return out


def split_by_chunks(chunks: list[str]) -> list[tuple[str, str]]:
    splitter = ThinkSplitter()
    pieces: list[tuple[str, str]] = []
    for chunk in chunks:
        pieces += splitter.feed(chunk)
    return merged(pieces + splitter.flush())


def reference_split(text: str) -> tuple[list[tuple[str, str]], bool]:
    pieces: list[tuple[str, str]] = []
    in_think, dropped_close, opens_after_drop = False, False, False
    for token in re.split(f"({re.escape(OPEN)}|{re.escape(CLOSE)})", text):
        if token == OPEN and not in_think:
            in_think = True
            opens_after_drop = opens_after_drop or dropped_close
        elif token == CLOSE and in_think:
            in_think = False
        elif token == CLOSE:
            dropped_close = True
        elif token:
            pieces.append(("thinking" if in_think else "text", token))
    return merged(pieces), dropped_close and opens_after_drop


def texts(max_atoms: int):
    for length in range(1, max_atoms + 1):
        for combo in itertools.product(SPLITTER_ATOMS, repeat=length):
            yield "".join(combo)


def two_cut_chunkings(text: str):
    yield [text]
    for i in range(1, len(text)):
        yield [text[:i], text[i:]]


def three_cut_chunkings(text: str):
    for i in range(1, len(text), THREE_CUT_STRIDE):
        for j in range(i + 1, len(text), THREE_CUT_STRIDE):
            yield [text[:i], text[i:j], text[j:]]


def disagreements(candidate_texts, chunkings) -> list[tuple]:
    bad = []
    for text in candidate_texts:
        expected, _ = reference_split(text)
        for chunks in chunkings(text):
            if split_by_chunks(chunks) != expected:
                bad.append((text, chunks))
    return bad


def test_think_splitter_agrees_with_the_reference_for_every_one_and_two_cut_chunking():
    clean = [t for t in texts(MAX_ATOMS_TWO_CUTS) if not reference_split(t)[1]]
    assert disagreements(clean, two_cut_chunkings) == []


def test_think_splitter_agrees_with_the_reference_for_sampled_three_cut_chunkings():
    clean = [t for t in texts(MAX_ATOMS_THREE_CUTS) if not reference_split(t)[1]]
    assert disagreements(clean, three_cut_chunkings) == []


@pytest.mark.xfail(strict=True, reason="ThinkSplitter.feed finds <think> before it drops an orphan </think>, so "
                                       "'</think><think>' yields the stray tag as text in one chunk and nothing when "
                                       "split between the tags (model/thinking.py:23-32)")
def test_think_splitter_output_does_not_depend_on_chunk_boundaries_around_an_orphan_close_tag():
    orphan_then_open = [t for t in texts(MAX_ATOMS_TWO_CUTS) if reference_split(t)[1]]
    assert disagreements(orphan_then_open, two_cut_chunkings) == []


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


def test_reassembled_text_and_tool_arguments_do_not_depend_on_how_the_model_splits_its_deltas():
    content = "é<think>x中</think>y😀"
    expected_text = folded(asyncio.run(read_events([sse([{"content": content}])])))

    async def main() -> None:
        for i in range(1, len(content)):
            body = sse([{"content": content[:i]}, {"content": content[i:]}])
            assert folded(await read_events([body])) == expected_text, i
        for i in range(1, len(TOOL_ARGUMENTS)):
            body = sse([{"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "Read",
                                                                                 "arguments": TOOL_ARGUMENTS[:i]}}]},
                        {"tool_calls": [{"index": 0, "function": {"arguments": TOOL_ARGUMENTS[i:]}}]}])
            assert folded(await read_events([body]))[2] == {0: ("call_a", "Read", TOOL_ARGUMENTS)}, i

    asyncio.run(main())


@pytest.mark.parametrize("separator", RAW_LINE_SEPARATORS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_raw_unicode_line_separator_inside_a_data_line_reaches_the_text(separator):
    body = sse([{"content": f"a{separator}b"}])
    assert folded(asyncio.run(read_events([body])))[0] == f"a{separator}b"


@pytest.mark.parametrize("separator", RAW_LINE_SEPARATORS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_derived_model_error_with_a_raw_unicode_line_separator_is_reported(separator):
    error = json.dumps({"error": f"no{separator}room"}, ensure_ascii=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(error + "\n").encode())

    model = OpenAIModel(base_url="http://stream.invalid/v1", api_key="k", model="m",
                        transport=httpx.MockTransport(handler))
    model.engine = "ollama"
    assert asyncio.run(model.create_context_model("base", "derived", 8192)) == f"no{separator}room"
