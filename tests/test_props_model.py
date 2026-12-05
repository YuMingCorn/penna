from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.model.client import ModelEndpointError, ModelHTTPError, OpenAIModel
from penna.model.repetition import RepetitionConfig
from penna.model.sampling import Sampling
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
@given(plan=plans(), framing=FRAMING, cuts=st.lists(COUNT, min_size=1, max_size=8))
def test_cutting_the_byte_stream_anywhere_gives_exactly_the_events_of_one_piece(plan, framing, cuts):
    data = encode(plan.chunks, framing)
    assert run_pieces(cut_into_pieces(data, cuts)) == run_pieces([data])


@PROPS
@given(plan=plans(), framing=FRAMING)
def test_one_byte_pieces_give_exactly_the_events_of_one_piece(plan, framing):
    data = encode(plan.chunks, framing)
    assert run_pieces([data[i:i + 1] for i in range(len(data))]) == run_pieces([data])


@pytest.mark.xfail(strict=True, reason="src/penna/model/client.py:125 aiter_lines splits a data line at a raw U+0085, "
                                       "U+2028 or U+2029 inside a JSON string, so json.loads fails")
@PROPS
@given(prefix=PIECE, separator=st.sampled_from(["\x85", " ", " "]), suffix=PIECE)
@example(prefix="a", separator=" ", suffix="b")
def test_reply_text_holding_a_unicode_line_separator_arrives_intact(prefix, separator, suffix):
    text = prefix + separator + suffix
    chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
    body = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode()
    assert digest(run_pieces([body]))[1] == text


@dataclass(frozen=True)
class Script:
    kind: str
    retry_after: str | None = None


RETRY_AFTER = st.sampled_from([None, None, "0", "7", "20.5", "59", "90", "junk", ""])
SCRIPT = st.builds(Script, st.sampled_from(["429", "429", "408", "409", "500", "502", "503", "504", "connect"]), RETRY_AFTER)
RATE_BACKOFF = (4.0, 8.0, 16.0, 30.0)
TRANSIENT_RETRIES = 2
OK_BODY = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
           b"data: [DONE]\n\n")


def expected_retry_outcome(scripts: list[Script]) -> tuple[str, str | None, list[float]]:
    sleeps: list[float] = []
    limited = transient = 0
    for step in scripts:
        if step.kind == "429" and limited < len(RATE_BACKOFF):
            wait = RATE_BACKOFF[limited]
            limited += 1
            try:
                wait = max(wait, min(float(step.retry_after or ""), 60.0))
            except ValueError:
                pass
        elif step.kind != "429" and transient < TRANSIENT_RETRIES:
            transient += 1
            wait = 0.5 * transient
        else:
            return "error", step.kind, sleeps
        sleeps.append(wait)
    return "ok", None, sleeps


def run_with_scripts(scripts: list[Script]) -> tuple[str, str | None, list[float], int]:
    queue = list(scripts)
    requests: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        assert len(requests) <= len(scripts) + 1, "the client kept retrying past every scripted failure"
        if not queue:
            return httpx.Response(200, headers=SSE_HEADERS, content=OK_BODY)
        step = queue.pop(0)
        if step.kind == "connect":
            raise httpx.ConnectError("refused", request=request)
        headers = {"retry-after": step.retry_after} if step.retry_after is not None else {}
        return httpx.Response(int(step.kind), headers=headers, json={"error": {"message": "slow down"}})

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async def go() -> tuple[str, str | None]:
        model = new_model(httpx.MockTransport(handler))
        try:
            await collect(model)
        except ModelHTTPError as e:
            return "error", str(e.status_code)
        except httpx.ConnectError:
            return "error", "connect"
        return "ok", None

    with mock.patch("asyncio.sleep", fake_sleep):
        verdict, kind = asyncio.run(go())
    return verdict, kind, sleeps, len(requests)


RATE_LIMIT_RUNS = st.builds(lambda n, retry_after, tail: [Script("429", retry_after)] * n + tail,
                            st.integers(0, 6), RETRY_AFTER, st.lists(SCRIPT, max_size=3))


@PROPS
@given(scripts=st.one_of(st.lists(SCRIPT, max_size=9), RATE_LIMIT_RUNS))
def test_retry_waits_and_the_final_outcome_follow_the_documented_policy(scripts):
    verdict, kind, sleeps = expected_retry_outcome(scripts)
    consumed = len(sleeps) + (1 if verdict == "error" else 0)
    got_verdict, got_kind, got_sleeps, got_requests = run_with_scripts(scripts)
    assert (got_verdict, got_kind, got_sleeps) == (verdict, kind, sleeps)
    assert got_requests == consumed + (1 if verdict == "ok" else 0)


@PROPS
@given(status=st.sampled_from([400, 401, 403, 404, 405, 413, 418, 422, 501, 505]))
def test_a_status_outside_the_retry_set_is_raised_after_one_request_without_waiting(status):
    verdict, kind, sleeps, requests = run_with_scripts([Script(str(status))])
    assert (verdict, kind, sleeps, requests) == ("error", str(status), [], 1)


@PROPS
@given(host=st.from_regex(r"[a-z]{1,8}\.test", fullmatch=True), segments=st.lists(st.from_regex(r"[a-z0-9]{1,6}", fullmatch=True), max_size=3),
       slashes=st.sampled_from(["", "/", "//"]), name=st.text(alphabet=SAFE_CHARS, min_size=1, max_size=8))
def test_a_missing_endpoint_error_names_the_request_address_and_the_model(host, segments, slashes, name):
    base = f"http://{host}" + "".join("/" + s for s in segments)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(404, json={"error": {"message": "not found"}})

    async def go() -> ModelEndpointError:
        model = OpenAIModel(base_url=base + slashes, api_key="k", model=name, transport=httpx.MockTransport(handler))
        with pytest.raises(ModelEndpointError) as caught:
            await collect(model)
        return caught.value

    error = asyncio.run(go())
    assert seen == [f"{base}/chat/completions"]
    assert error.status_code == 404 and f"{base}/chat/completions" in str(error) and repr(name) in str(error)


DROPPABLE = ("temperature", "top_p", "presence_penalty", "seed", "top_k", "min_p", "repetition_penalty")
REJECTIONS = [
    "`{p}` is deprecated for this model.",
    "Unsupported parameter: '{p}' is not supported with this model.",
    "1 validation error for ChatCompletionRequest\n{p}\n  Extra inputs are not permitted",
    "`{p}` may only be set to 1 when thinking is enabled.",
    "Unrecognized request argument supplied: {p}",
]
NON_REJECTIONS = [
    "{p} must be <= 2",
    "Something is not supported here; {p} looks fine",
    "invalid value for {p}",
]
SAMPLING_VALUES = {"temperature": 0.6, "top_p": 0.9, "presence_penalty": 0.5, "seed": 0, "top_k": 40, "min_p": 0.05,
                   "repetition_penalty": 1.1}
LIVE_NAMES = st.sets(st.sampled_from(DROPPABLE))


def sampling_from(names: set[str]) -> tuple[Sampling, float]:
    fields = {k: v for k, v in SAMPLING_VALUES.items() if k in names and k != "temperature"}
    return Sampling(**fields), SAMPLING_VALUES["temperature"]


def request_names(body: dict[str, Any]) -> set[str]:
    return {k for k in DROPPABLE if k in body}


class Rejecting:
    def __init__(self, refused: set[str], template: str, pick: int) -> None:
        self.refused, self.template, self.pick = refused, template, pick
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        assert len(self.bodies) <= len(DROPPABLE) + 2, "the client kept resending a rejected request"
        hit = [k for k in DROPPABLE if k in self.refused and k in body]
        if hit:
            message = self.template.format(p=hit[self.pick % len(hit)])
            return httpx.Response(400, json={"error": {"message": message}})
        return httpx.Response(200, headers=SSE_HEADERS, content=OK_BODY)


async def ask_and_collect_notices(model: OpenAIModel) -> tuple[str, list[ev.Notice]]:
    events = [e async for e in model.stream(MESSAGES, [])]
    return "".join(e.text for e in events if isinstance(e, ev.TextDelta)), model.drain_notices()


@PROPS
@given(present=LIVE_NAMES, refused=LIVE_NAMES, template=st.sampled_from(REJECTIONS), pick=st.integers(0, 6))
def test_each_rejected_sampling_parameter_is_dropped_once_and_every_other_one_is_kept(present, refused, template, pick):
    sampling, temperature = sampling_from(present)
    original = {"temperature": temperature, **sampling.request_body()}
    server = Rejecting(refused, template, pick)
    model = new_model(httpx.MockTransport(server), sampling=sampling, temperature=temperature)
    dropped = set(original) & refused
    kept = set(original) - dropped

    async def go() -> tuple[list[tuple[str, list[ev.Notice]]], int]:
        try:
            first = await ask_and_collect_notices(model)
            after_first = len(server.bodies)
            second = await ask_and_collect_notices(model)
            return [first, second], after_first
        finally:
            await model.http.aclose()

    (first, second), after_first = asyncio.run(go())
    assert first[0] == second[0] == "ok"
    assert after_first == len(dropped) + 1
    assert len(server.bodies) == after_first + 1
    for body in (server.bodies[after_first - 1], server.bodies[-1]):
        assert request_names(body) == kept
        assert all(body[name] == original[name] for name in kept)
    assert model.rejected_params == dropped
    assert len(first[1]) == len(dropped) and second[1] == []
    assert all(sum(name in n.text for n in first[1]) == 1 for name in dropped)
    assert model.sampling == Sampling(**{**sampling.to_dict(), "temperature": temperature})


@PROPS
@given(present=LIVE_NAMES, template=st.sampled_from(NON_REJECTIONS), name=st.sampled_from(DROPPABLE))
def test_a_400_that_does_not_reject_a_sent_parameter_is_raised_after_one_request(present, template, name):
    sampling, temperature = sampling_from(present | {name})
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": template.format(p=name)}})

    async def go() -> OpenAIModel:
        model = new_model(httpx.MockTransport(handler), sampling=sampling, temperature=temperature)
        with pytest.raises(ModelHTTPError):
            await collect(model)
        return model

    model = asyncio.run(go())
    assert len(bodies) == 1 and model.rejected_params == set() and model.drain_notices() == []


@PROPS
@given(message=st.sampled_from(["`max_tokens` is deprecated for this model.", "max_tokens is not supported",
                                "Unsupported parameter: 'max_tokens'"]), limit=st.integers(1, 4096))
def test_the_output_length_limit_is_never_dropped_even_when_the_server_rejects_it(message, limit):
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": message}})

    async def go() -> None:
        model = new_model(httpx.MockTransport(handler), sampling=Sampling(max_tokens=limit))
        with pytest.raises(ModelHTTPError):
            await collect(model)

    asyncio.run(go())
    assert len(bodies) == 1 and bodies[0]["max_tokens"] == limit


WORDS = ["temperature", "top_p", "top_k", "min_p", "seed", "presence_penalty", "repetition_penalty", "max_tokens", "model",
         "deprecated", "unsupported", "not supported", "cannot both", "only one", "may only be set to", "must be <= 2",
         "extra inputs", "unknown", "invalid", ";", ". ", "\n", "`", "'", "for this model", "x_top_p", "top_p2", "a.seed"]
MESSAGE_WORDS = st.lists(st.one_of(st.sampled_from(WORDS), st.text(max_size=5)), max_size=10).map(" ".join)


@PROPS
@example(present={"top_p"}, message="x_top_p is deprecated for this model")
@example(present={"seed", "top_k"}, message="a.seed is not supported; top_k2 is unknown")
@given(present=LIVE_NAMES, message=MESSAGE_WORDS)
def test_a_parameter_is_dropped_only_when_the_message_names_it_and_the_loop_always_ends(present, message):
    sampling, temperature = sampling_from(present)
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        assert len(bodies) <= len(DROPPABLE) + 2, "the client kept resending a rejected request"
        return httpx.Response(400, json={"error": {"message": message}})

    async def go() -> OpenAIModel:
        model = new_model(httpx.MockTransport(handler), sampling=sampling, temperature=temperature)
        with pytest.raises(ModelHTTPError):
            await collect(model)
        return model

    model = asyncio.run(go())
    sent_first = request_names(bodies[0])
    for name in model.rejected_params:
        assert re.search(rf"(?<![\w.]){name}(?!\w)", message)
        assert name in sent_first and name not in bodies[-1]
    assert request_names(bodies[-1]) == sent_first - model.rejected_params
    assert len(bodies) == len(model.rejected_params) + 1
