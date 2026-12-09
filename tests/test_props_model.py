from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.model.client import OpenAIModel
from penna.model.repetition import RepetitionConfig
from penna.runtime import events as ev

PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

MESSAGES = [{"role": "user", "content": "hi"}]
SSE_HEADERS = {"content-type": "text/event-stream"}


async def pieces_of(pieces: list[bytes]):
    for piece in pieces:
        yield piece


def new_model(transport: httpx.AsyncBaseTransport, **kw: Any) -> OpenAIModel:
    kw.setdefault("repetition_config", RepetitionConfig(enabled=False))
    kw.setdefault("inline_tool_calls", False)
    return OpenAIModel(base_url="http://model.test/v1", api_key="k", model="m", transport=transport, **kw)


async def collect(model: OpenAIModel) -> list[ev.Event]:
    try:
        return [e async for e in model.stream(MESSAGES, [])]
    finally:
        await model.http.aclose()


def run_pieces(pieces: list[bytes]) -> list[ev.Event]:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers=SSE_HEADERS, content=pieces_of(pieces)))
    return asyncio.run(collect(new_model(transport)))


def cut_into_pieces(data: bytes, cuts: list[int]) -> list[bytes]:
    points = sorted({0, len(data), *(c % (len(data) + 1) for c in cuts)})
    return [data[a:b] for a, b in zip(points, points[1:])]


SAFE_CHARS = st.characters(blacklist_characters="<\x85  ", blacklist_categories=("Cs",))
PIECE = st.text(alphabet=SAFE_CHARS, min_size=1, max_size=10)
NAME = st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,9}", fullmatch=True)
SIGNATURE = st.one_of(st.none(), st.builds(lambda s: {"google": {"thought_signature": s}}, PIECE))
COUNT = st.integers(0, 10**6)


USAGE_BODY = st.fixed_dictionaries(
    {"prompt_tokens": COUNT, "completion_tokens": COUNT},
    optional={"total_tokens": COUNT, "prompt_tokens_details": st.one_of(
        st.fixed_dictionaries({"cached_tokens": COUNT}), st.just({}), st.fixed_dictionaries({"cached_tokens": st.none()}))})


@dataclass(frozen=True)
class Plan:
    chunks: list[dict[str, Any]]
    thinking: str
    text: str
    starts: list[tuple[int, str, str, dict[str, Any] | None]]
    args: dict[int, str]
    usage: ev.Usage | None


def digest(events: list[ev.Event]) -> tuple[Any, ...]:
    thinking = "".join(e.text for e in events if isinstance(e, ev.ThinkingDelta))
    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    starts = [(e.index, e.id, e.name, e.extra_content) for e in events if isinstance(e, ev.ToolCallStart)]
    args: dict[int, str] = {}
    for e in events:
        if isinstance(e, ev.ToolCallArgsDelta):
            args[e.index] = args.get(e.index, "") + e.text
    usage = [e for e in events if isinstance(e, ev.Usage)]
    return thinking, text, starts, args, usage


@st.composite
def plans(draw: st.DrawFn) -> Plan:
    calls = draw(st.integers(0, 3))
    kinds = ["reasoning_content", "reasoning", "content"] + (["args"] if calls else [])
    ops = draw(st.lists(st.tuples(st.sampled_from(kinds), st.integers(0, max(calls - 1, 0)), PIECE), max_size=10))
    names = draw(st.lists(NAME, min_size=calls, max_size=calls))
    extras = draw(st.lists(SIGNATURE, min_size=calls, max_size=calls))
    ids = [f"call_{i}_{names[i]}" for i in range(calls)]

    def start(i: int, piece: str) -> dict[str, Any]:
        call: dict[str, Any] = {"index": i, "id": ids[i], "type": "function",
                                "function": {"name": names[i], "arguments": piece}}
        if extras[i] is not None:
            call["extra_content"] = extras[i]
        return call

    chunks: list[dict[str, Any]] = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}]
    thinking, text, order, args = [], [], [], {}
    for kind, i, piece in ops:
        if kind == "args":
            call = {"index": i, "function": {"arguments": piece}} if i in order else start(i, piece)
            if i not in order:
                order.append(i)
            args[i] = args.get(i, "") + piece
            delta: dict[str, Any] = {"tool_calls": [call]}
        else:
            delta = {kind: piece}
            (text if kind == "content" else thinking).append(piece)
        chunks.append({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    for i in range(calls):
        if i not in order:
            order.append(i)
            chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [start(i, "")]}, "finish_reason": None}]})
    usage_bodies = draw(st.lists(USAGE_BODY, max_size=3))
    cache_n = draw(st.one_of(st.none(), COUNT))
    timings = {"timings": {"cache_n": cache_n}} if cache_n is not None else {}
    timings_on_usage_chunk = draw(st.booleans()) and bool(usage_bodies)
    finish: dict[str, Any] = {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if calls else "stop"}],
                              **({} if timings_on_usage_chunk else timings)}
    chunks.append(finish)
    usage_event = None
    for position, usage_body in enumerate(usage_bodies):
        last = position == len(usage_bodies) - 1
        chunks.append({"choices": [], "usage": usage_body, **(timings if last and timings_on_usage_chunk else {})})
    if usage_bodies:
        usage_body = usage_bodies[-1]
        details = usage_body.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        usage_event = ev.Usage(prompt_tokens=usage_body["prompt_tokens"], completion_tokens=usage_body["completion_tokens"],
                               total_tokens=usage_body.get("total_tokens", 0),
                               cached_tokens=cached if cached is not None else (cache_n or 0))
    starts = [(i, ids[i], names[i], extras[i]) for i in order]
    return Plan(chunks, "".join(thinking), "".join(text), starts, args, usage_event)


FRAMING = st.fixed_dictionaries({
    "separator": st.sampled_from(["\n\n", "\r\n\r\n", "\n"]),
    "prefix": st.sampled_from(["data: ", "data:"]),
    "ensure_ascii": st.booleans(),
    "noise": st.sampled_from([[], [": keep-alive"], ["event: message", "id: 7"]]),
    "done": st.booleans(),
})


def encode(chunks: list[dict[str, Any]], framing: dict[str, Any]) -> bytes:
    sep = framing["separator"]
    line_end = "\r\n" if sep.startswith("\r") else "\n"
    frames = []
    for chunk in chunks:
        lines = [*framing["noise"], framing["prefix"] + json.dumps(chunk, ensure_ascii=framing["ensure_ascii"])]
        frames.append(line_end.join(lines) + sep)
    if framing["done"]:
        frames.append(framing["prefix"] + "[DONE]" + sep)
    return "".join(frames).encode("utf-8")


@PROPS
@given(plan=plans(), framing=FRAMING, cuts=st.lists(COUNT, max_size=6))
def test_every_part_of_the_reply_is_recovered_wherever_the_network_cuts_the_bytes(plan, framing, cuts):
    events = run_pieces(cut_into_pieces(encode(plan.chunks, framing), cuts))
    thinking, text, starts, args, usage = digest(events)
    assert (thinking, text, starts, args) == (plan.thinking, plan.text, plan.starts, plan.args)
    assert usage == ([plan.usage] if plan.usage is not None else [])


@PROPS
@given(prefix=PIECE, separator=st.sampled_from(["\x85", " ", " "]), suffix=PIECE)
@example(prefix="a", separator=" ", suffix="b")
def test_reply_text_holding_a_unicode_line_separator_arrives_intact(prefix, separator, suffix):
    text = prefix + separator + suffix
    chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
    body = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode()
    assert digest(run_pieces([body]))[1] == text


