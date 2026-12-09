"""Anthropic provider：用 httpx.MockTransport 驗請求本體的形狀、串流解析、思考區塊來回、用量與錯誤。

不送任何真的請求。測試都走 model.stream，所以測到的是和 runtime 實際呼叫同一條路徑。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, AsyncIterator

import httpx
import pytest

from penna.model.client import ModelHTTPError
from penna.model.providers import PROVIDERS, make_model, provider_key_from_env
from penna.model.providers import anthropic as anthropic_mod
from penna.model.providers.anthropic import AnthropicModel
from penna.model.sampling import Sampling
from penna.runtime import events as ev

THINKING_KEYS = ("thinking", "redacted_thinking")


# --- 假的 SSE 回應 ---------------------------------------------------------------------

def msg_start(usage: dict[str, int] | None = None, model: str = "claude-opus-5-5") -> dict[str, Any]:
    return {"type": "message_start", "message": {
        "id": "msg_01", "type": "message", "role": "assistant", "content": [], "model": model,
        "stop_reason": None, "stop_sequence": None, "usage": usage or {"input_tokens": 10, "output_tokens": 1}}}


def block_start(i: int, block: dict[str, Any]) -> dict[str, Any]:
    return {"type": "content_block_start", "index": i, "content_block": block}


def delta(i: int, d: dict[str, Any]) -> dict[str, Any]:
    return {"type": "content_block_delta", "index": i, "delta": d}


def block_stop(i: int) -> dict[str, Any]:
    return {"type": "content_block_stop", "index": i}


def msg_delta(stop: str = "end_turn", usage: dict[str, int] | None = None, **extra: Any) -> dict[str, Any]:
    return {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None, **extra},
            "usage": usage or {"output_tokens": 5}}


STOP = {"type": "message_stop"}


def text_block(i: int, *pieces: str) -> list[dict[str, Any]]:
    return [block_start(i, {"type": "text", "text": ""}),
            *[delta(i, {"type": "text_delta", "text": p}) for p in pieces], block_stop(i)]


def thinking_block(i: int, text: str, signature: str) -> list[dict[str, Any]]:
    """display 為 omitted 時 text 是空字串：官方文件說會送一個空的 thinking_delta，再送 signature_delta。"""
    return [block_start(i, {"type": "thinking", "thinking": "", "signature": ""}),
            delta(i, {"type": "thinking_delta", "thinking": text}),
            delta(i, {"type": "signature_delta", "signature": signature}), block_stop(i)]


def redacted_block(i: int, data: str) -> list[dict[str, Any]]:
    return [block_start(i, {"type": "redacted_thinking", "data": data}), block_stop(i)]


def tool_block(i: int, id_: str, name: str, *json_pieces: str) -> list[dict[str, Any]]:
    return [block_start(i, {"type": "tool_use", "id": id_, "name": name, "input": {}}),
            *[delta(i, {"type": "input_json_delta", "partial_json": p}) for p in json_pieces], block_stop(i)]


def sse(*events: dict[str, Any] | list[dict[str, Any]]) -> httpx.Response:
    """每個事件寫成 `event:` + `data:` 兩行；開頭放一個 ping、一行註解與一個不認得的事件型別，解析器都要略過。"""
    flat: list[dict[str, Any]] = []
    for e in events:
        flat.extend(e if isinstance(e, list) else [e])
    flat[1:1] = [{"type": "ping"}, {"type": "future_event_type", "x": 1}]
    body = ": keep-alive comment\n\n" + "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in flat)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def turn(*blocks: list[dict[str, Any]], stop: str = "end_turn", usage: dict[str, int] | None = None,
         start: dict[str, Any] | None = None) -> httpx.Response:
    return sse(start or msg_start(), *blocks, msg_delta(stop, usage), STOP)


def error_response(status: int, message: str, etype: str = "invalid_request_error") -> httpx.Response:
    return httpx.Response(status, json={"type": "error", "error": {"type": etype, "message": message}})


class Rig:
    """依序回覆；最後一個回覆會一直重複。記下每次請求的標頭與 JSON 本體。"""

    def __init__(self, *replies: httpx.Response) -> None:
        self.replies = list(replies)
        self.bodies: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply

    def model(self, **kw: Any) -> AnthropicModel:
        kw.setdefault("api_key", "sk-ant-test")
        return AnthropicModel(transport=httpx.MockTransport(self.handler), **kw)


async def collect(model: AnthropicModel, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                  **kw: Any) -> list[ev.Event]:
    try:
        return [e async for e in model.stream(messages, tools or [], **kw)]
    finally:
        await model.aclose()


def assistant_message(events: list[ev.Event]) -> dict[str, Any]:
    """和 runtime/loop.py 組 assistant 訊息的方式一樣：文字併成 content，工具呼叫帶著 extra_content。"""
    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    calls: dict[int, dict[str, Any]] = {}
    for e in events:
        if isinstance(e, ev.ToolCallStart):
            calls[e.index] = {"id": e.id, "name": e.name, "args": "", "extra": e.extra_content}
        elif isinstance(e, ev.ToolCallArgsDelta):
            calls[e.index]["args"] += e.text
    msg: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = [{"id": c["id"], "type": "function",
                              "function": {"name": c["name"], "arguments": c["args"] or "{}"},
                              **({"extra_content": c["extra"]} if c["extra"] else {})}
                             for _, c in sorted(calls.items())]
    return msg


def tool_msg(call_id: str, content: Any = "ok") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def call(id_: str, name: str = "read_file", args: str = '{"path": "a.py"}', extra: Any = None) -> dict[str, Any]:
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": args},
            **({"extra_content": extra} if extra else {})}


def count_cache_markers(body: dict[str, Any]) -> int:
    n = sum("cache_control" in b for b in body.get("system", []))
    for m in body["messages"]:
        n += sum(isinstance(b, dict) and "cache_control" in b for b in m["content"])
    return n


# --- 請求本體 ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_request_shape_system_merged_tool_results_and_tools() -> None:
    rig = Rig(turn(text_block(0, "ok")))
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are penna."},
        {"role": "system", "content": "Second rule."},
        {"role": "user", "content": "fix the bug"},
        {"role": "assistant", "content": "I'll look.", "tool_calls": [
            call("toolu_1", "read_file", '{"path": "a.py"}'), call("toolu_2", "grep", '{"pattern": "x"}')]},
        tool_msg("toolu_1", "file text"),
        tool_msg("toolu_2", "match"),
        {"role": "user", "content": "also check b.py"},
    ]
    tools = [{"type": "function", "function": {"name": "read_file", "description": "Read a file",
                                               "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}},
             {"type": "function", "function": {"name": "noop", "parameters": {}}}]
    await collect(rig.model(), messages, tools, sampling=Sampling(temperature=0.0))

    req, body = rig.requests[0], rig.bodies[0]
    assert str(req.url) == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == "sk-ant-test" and req.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in req.headers
    assert body["model"] == "claude-opus-5-5" and body["stream"] is True and body["max_tokens"] == 64_000
    assert body["system"] == [{"type": "text", "text": "You are penna.\n\nSecond rule.",
                               "cache_control": {"type": "ephemeral"}}]
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][0]["content"][0]["text"] == "fix the bug"
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "I'll look."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}},
        {"type": "tool_use", "id": "toolu_2", "name": "grep", "input": {"pattern": "x"}}]
    # 兩個 tool 訊息合成一則 user 訊息，tool_result 在前、後面接著使用者的文字
    assert body["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "file text"},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "match"},
        {"type": "text", "text": "also check b.py", "cache_control": {"type": "ephemeral"}}]
    assert body["tools"] == [
        {"name": "read_file", "description": "Read a file",
         "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
        {"name": "noop", "input_schema": {"type": "object"}}]


@pytest.mark.asyncio
async def test_images_become_image_blocks_in_user_and_tool_messages() -> None:
    rig = Rig(turn(text_block(0, "ok")))
    png = "data:image/png;base64,iVBORw0KGgo="
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": [{"type": "text", "text": "what is this?"},
                                     {"type": "image_url", "image_url": {"url": png}},
                                     {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}}]},
        {"role": "assistant", "content": None, "tool_calls": [call("t1", "screenshot", "{}")]},
        tool_msg("t1", [{"type": "text", "text": "shot"}, {"type": "image_url", "image_url": {"url": png}}]),
    ]
    await collect(rig.model(), messages)
    user, _, result = rig.bodies[0]["messages"]
    assert user["content"][:3] == [
        {"type": "text", "text": "what is this?"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.jpg"}}]
    inner = result["content"][0]
    assert inner["content"] == [
        {"type": "text", "text": "shot"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}]
    assert inner["cache_control"] == {"type": "ephemeral"}      # 最後一個區塊是這個 tool_result，斷點放在它身上


def test_cache_markers_are_two_and_building_twice_is_pure() -> None:
    model = AnthropicModel(api_key="k")
    history: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    for n in range(3):          # 三個回合，歷史一直往後長：標記永遠只有兩個，且落在最後一則訊息的最後一個區塊
        history += [{"role": "assistant", "content": None, "tool_calls": [call(f"c{n}")]}, tool_msg(f"c{n}", f"out{n}")]
        before = copy.deepcopy(history)
        first = model.build_body(history, tools, Sampling())
        second = model.build_body(history, tools, Sampling())
        assert first == second and history == before        # 不改輸入，也沒有標記漏進歷史
        assert count_cache_markers(first) == 2
        assert "cache_control" in first["messages"][-1]["content"][-1]
        assert all("cache_control" not in b for m in first["messages"][:-1] for b in m["content"])
        assert "cache_control" not in first["tools"][-1]


def test_empty_tool_result_omits_content_and_still_carries_the_marker() -> None:
    model = AnthropicModel(api_key="k")
    body = model.build_body([{"role": "user", "content": "hi"},
                             {"role": "assistant", "content": None, "tool_calls": [call("c1")]},
                             tool_msg("c1", ""), {"role": "user", "content": "   "}], [], Sampling())
    last = body["messages"][-1]["content"]
    assert last == [{"type": "tool_result", "tool_use_id": "c1", "cache_control": {"type": "ephemeral"}}]


# --- 取樣與 max_tokens ------------------------------------------------------------------

def test_default_model_sends_no_sampling_parameters() -> None:
    model = AnthropicModel(api_key="k", temperature=0.0)
    assert model.name == "claude-opus-5-5"
    body = model.build_body([{"role": "user", "content": "hi"}], [],
                            Sampling(temperature=0.0, top_p=0.9, top_k=40, min_p=0.1, presence_penalty=0.5,
                                     repetition_penalty=1.1, seed=7))
    assert not {"temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed"} & set(body)


def test_legacy_models_get_sampling_and_thinking_restricts_it() -> None:
    model = AnthropicModel(api_key="k", model="claude-sonnet-4-6")
    plain = model.build_body([{"role": "user", "content": "hi"}], [],
                             Sampling(temperature=0.2, top_k=40, min_p=0.1, seed=7, max_tokens=1234))
    assert (plain["temperature"], plain["top_k"], plain["max_tokens"]) == (0.2, 40, 1234)
    assert not {"min_p", "seed", "presence_penalty", "repetition_penalty"} & set(plain)
    only_top_p = model.build_body([{"role": "user", "content": "hi"}], [], Sampling(top_p=0.9))
    assert only_top_p["top_p"] == 0.9 and "temperature" not in only_top_p
    both = model.build_body([{"role": "user", "content": "hi"}], [], Sampling(temperature=0.0, top_p=0.9))
    assert both["temperature"] == 0.0 and "top_p" not in both                       # 兩個一起送會被拒絕：留 temperature
    thinking = {"thinking": {"type": "adaptive"}}
    on = model.build_body([{"role": "user", "content": "hi"}], [],
                          Sampling(temperature=0.2, top_p=0.9, top_k=40, extra_body=thinking))
    assert "temperature" not in on and "top_k" not in on and "top_p" not in on     # 思考開著：top_p 只能 0.95~1
    kept = model.build_body([{"role": "user", "content": "hi"}], [], Sampling(top_p=0.97, extra_body=thinking))
    assert kept["top_p"] == 0.97 and kept["thinking"] == {"type": "adaptive"}       # extra_body 原樣併入


def test_extra_body_merges_last_and_max_tokens_follow_the_model() -> None:
    model = AnthropicModel(api_key="k", model="claude-haiku-4-5-20251001")
    body = model.build_body([{"role": "user", "content": "hi"}], [],
                            Sampling(extra_body={"output_config": {"effort": "high"}, "max_tokens": 999}))
    assert body["output_config"] == {"effort": "high"} and body["max_tokens"] == 999
    assert model.default_max_tokens("claude-haiku-4-5-20251001") == 64_000
    assert model.default_max_tokens("claude-opus-4-5") == 64_000 and model.default_max_tokens("claude-opus-5") == 64_000
    assert model.default_max_tokens("claude-opus-5-5") == 64_000


def test_known_context_windows() -> None:
    model = AnthropicModel(api_key="k")
    assert model.window_for("claude-opus-5-5") == 1_000_000
    assert model.window_for("claude-sonnet-5-5") == 1_000_000
    assert model.window_for("claude-haiku-5-5") == 1_000_000
    assert model.window_for("claude-haiku-4-5-20251001") == 200_000
    assert model.window_for("claude-opus-4-5-20251101") == 200_000
    assert model.window_for("claude-sonnet-4-60") == model.default_window         # 前綴後面要接結尾或 `-`
    assert model.window_for("anthropic/claude-sonnet-4-6") == 1_000_000          # 帶供應商前綴的名稱也認得
    assert model.window_for("something-new") == model.default_window


@pytest.mark.asyncio
async def test_registry_key_env_and_probe_makes_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    assert PROVIDERS["anthropic"] is AnthropicModel
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-env")
    assert provider_key_from_env("anthropic") == "sk-ant-from-env"
    rig = Rig(turn(text_block(0, "x")))
    model = make_model("anthropic", api_key="k", transport=httpx.MockTransport(rig.handler))
    info = await model.probe_engine()
    await model.aclose()
    assert info.context_tokens == 1_000_000 and info.healthy and rig.requests == []


# --- 串流解析 ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_streamed_text_reply_and_usage_with_cache_numbers() -> None:
    usage = {"input_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20, "output_tokens": 1}
    rig = Rig(turn(text_block(0, "Hel", "lo ", "world"), usage={"output_tokens": 42}, start=msg_start(usage)))
    events = await collect(rig.model(), [{"role": "user", "content": "hi"}])
    assert "".join(e.text for e in events if isinstance(e, ev.TextDelta)) == "Hello world"
    usages = [e for e in events if isinstance(e, ev.Usage)]
    assert len(usages) == 1 and events[-1] is usages[0]
    # prompt = input + 讀快取 + 寫快取；completion 取 message_delta 的累計值（不和 message_start 的 1 相加）
    assert (usages[0].prompt_tokens, usages[0].completion_tokens, usages[0].total_tokens,
            usages[0].cached_tokens) == (125, 42, 167, 100)
    assert not any(isinstance(e, (ev.ToolCallStart, ev.ThinkingDelta, ev.Notice)) for e in events)


@pytest.mark.asyncio
async def test_crlf_framing_split_across_network_chunks() -> None:
    """CRLF 的 CR 和 LF 被切在兩個網路區塊之間，也要照一行處理。"""
    events = [msg_start(), *text_block(0, "split ", "across"), msg_delta(), STOP]
    raw = "".join(f"event: {e['type']}\r\ndata: {json.dumps(e)}\r\n\r\n" for e in events).encode()

    async def pieces() -> AsyncIterator[bytes]:
        for i in range(0, len(raw), 5):
            yield raw[i:i + 5]

    reply = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=pieces())
    got = await collect(Rig(reply).model(), [{"role": "user", "content": "x"}])
    assert "".join(e.text for e in got if isinstance(e, ev.TextDelta)) == "split across"


@pytest.mark.asyncio
async def test_message_delta_input_fields_overlay_instead_of_adding() -> None:
    final = {"input_tokens": 7, "cache_read_input_tokens": 90, "output_tokens": 30}
    rig = Rig(turn(text_block(0, "a"), usage=final, start=msg_start({"input_tokens": 7, "output_tokens": 1})))
    usage = next(e for e in await collect(rig.model(), [{"role": "user", "content": "x"}]) if isinstance(e, ev.Usage))
    assert (usage.prompt_tokens, usage.completion_tokens, usage.cached_tokens) == (97, 30, 90)


@pytest.mark.asyncio
async def test_tool_use_with_split_input_json_deltas() -> None:
    reply = turn(text_block(0, "Let me read it."),
                 tool_block(1, "toolu_A", "read_file", "", '{"pa', 'th": "src/', 'a.py"}'),
                 tool_block(2, "toolu_B", "grep", '{"pattern": "x"}'), stop="tool_use")
    events = await collect(Rig(reply).model(), [{"role": "user", "content": "go"}])
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert [(s.index, s.id, s.name, s.extra_content) for s in starts] == [
        (0, "toolu_A", "read_file", None), (1, "toolu_B", "grep", None)]      # 沒有思考區塊就沒有 extra_content
    args: dict[int, str] = {}
    for e in events:
        if isinstance(e, ev.ToolCallArgsDelta):
            args[e.index] = args.get(e.index, "") + e.text
    assert json.loads(args[0]) == {"path": "src/a.py"} and json.loads(args[1]) == {"pattern": "x"}
    assert "".join(e.text for e in events if isinstance(e, ev.TextDelta)) == "Let me read it."


# --- 思考區塊 ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_thinking_round_trip_through_extra_content_keeps_order_and_signatures() -> None:
    first = turn(thinking_block(0, "plan the read", "SIG_A"), redacted_block(1, "REDACTED_R"),
                 text_block(2, "Looking."), tool_block(3, "toolu_1", "read_file", '{"path": "a"}'),
                 thinking_block(4, "progress: now grep", "SIG_B"), tool_block(5, "toolu_2", "grep", '{"p": 1}'),
                 stop="tool_use")
    rig = Rig(first, turn(text_block(0, "done")))
    model = rig.model(model="claude-opus-5-5")
    history: list[dict[str, Any]] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    events = await _stream_keep_open(model, history)
    assert [e.text for e in events if isinstance(e, ev.ThinkingDelta)] == ["plan the read", "progress: now grep"]
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert starts[0].extra_content == {"anthropic": {"before": [
        {"type": "thinking", "thinking": "plan the read", "signature": "SIG_A"},
        {"type": "redacted_thinking", "data": "REDACTED_R"}, {"type": "text"}]}}
    assert starts[1].extra_content == {"anthropic": {"before": [
        {"type": "thinking", "thinking": "progress: now grep", "signature": "SIG_B"}]}}

    history += [assistant_message(events), tool_msg("toolu_1", "A"), tool_msg("toolu_2", "B")]
    await _stream_keep_open(model, history)
    await model.aclose()
    assert rig.bodies[1]["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "plan the read", "signature": "SIG_A"},
        {"type": "redacted_thinking", "data": "REDACTED_R"},
        {"type": "text", "text": "Looking."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a"}},
        {"type": "thinking", "thinking": "progress: now grep", "signature": "SIG_B"},
        {"type": "tool_use", "id": "toolu_2", "name": "grep", "input": {"p": 1}}]
    assert rig.bodies[1]["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"


async def _stream_keep_open(model: AnthropicModel, messages: list[dict[str, Any]],
                            sampling: Sampling | None = None) -> list[ev.Event]:
    return [e async for e in model.stream(messages, [], sampling=sampling)]


@pytest.mark.asyncio
async def test_omitted_display_thinking_has_no_delta_but_still_round_trips() -> None:
    first = turn(thinking_block(0, "", "SIG_ONLY"), tool_block(1, "toolu_1", "read_file", "{}"), stop="tool_use")
    rig = Rig(first, turn(text_block(0, "done")))
    model = rig.model()
    history: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    events = await _stream_keep_open(model, history)
    assert not any(isinstance(e, ev.ThinkingDelta) for e in events)
    history += [assistant_message(events), tool_msg("toolu_1")]
    await _stream_keep_open(model, history)
    await model.aclose()
    assert rig.bodies[1]["messages"][1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "SIG_ONLY"}


@pytest.mark.asyncio
async def test_text_that_came_before_the_thinking_block_stays_before_it() -> None:
    first = turn(text_block(0, "Hmm."), thinking_block(1, "t", "SIG"), tool_block(2, "toolu_1", "x", "{}"), stop="tool_use")
    rig = Rig(first, turn(text_block(0, "done")))
    model = rig.model()
    history: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    events = await _stream_keep_open(model, history)
    history += [assistant_message(events), tool_msg("toolu_1")]
    await _stream_keep_open(model, history)
    await model.aclose()
    assert [b["type"] for b in rig.bodies[1]["messages"][1]["content"]] == ["text", "thinking", "tool_use"]


@pytest.mark.asyncio
async def test_thinking_blocks_without_tool_calls_are_not_carried() -> None:
    events = await collect(Rig(turn(thinking_block(0, "t", "SIG"), text_block(1, "answer"))).model(),
                           [{"role": "user", "content": "hi"}])
    assert not any(isinstance(e, ev.ToolCallStart) for e in events)
    assert [e.text for e in events if isinstance(e, ev.ThinkingDelta)] == ["t"]


# --- 思考區塊對不上對話時的退路 ------------------------------------------------------------

MISMATCH = ("messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a different "
            "conversation. Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to \"drop_block\".")


def _thinking_call(id_: str, signature: str) -> dict[str, Any]:
    return call(id_, extra={"anthropic": {"before": [{"type": "thinking", "thinking": "", "signature": signature}]}})


@pytest.mark.asyncio
async def test_mismatch_400_strips_old_thinking_once_and_keeps_newer_blocks() -> None:
    rig = Rig(error_response(400, MISMATCH), turn(text_block(0, "ok")), turn(text_block(0, "ok")))
    model = rig.model()
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [_thinking_call("c1", "OLD")]}, tool_msg("c1")]
    events = await _stream_keep_open(model, history)
    assert any(isinstance(e, ev.TextDelta) for e in events)
    assert [b["type"] for b in rig.bodies[0]["messages"][1]["content"]] == ["thinking", "tool_use"]
    assert [b["type"] for b in rig.bodies[1]["messages"][1]["content"]] == ["tool_use"]    # 重送時舊區塊被拿掉
    assert [n.text for n in model.pending_notices] and "1" in model.pending_notices[0].text

    # 之後新產生的思考區塊照常送；失效的舊區塊不再送
    history += [{"role": "assistant", "content": None, "tool_calls": [_thinking_call("c2", "NEW")]}, tool_msg("c2")]
    await _stream_keep_open(model, history)
    await model.aclose()
    assert len(rig.bodies) == 3
    first, second = rig.bodies[2]["messages"][1]["content"], rig.bodies[2]["messages"][3]["content"]
    assert [b["type"] for b in first] == ["tool_use"]
    assert second[0] == {"type": "thinking", "thinking": "", "signature": "NEW"}


@pytest.mark.asyncio
async def test_cannot_be_modified_400_also_strips_but_only_one_retry() -> None:
    text = "messages.1.content.0: `thinking` or `redacted_thinking` blocks in the latest assistant message cannot be modified"
    rig = Rig(error_response(400, text))
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [_thinking_call("c1", "S")]}, tool_msg("c1")]
    model = rig.model()
    with pytest.raises(ModelHTTPError) as err:
        await _stream_keep_open(model, history)
    await model.aclose()
    assert err.value.status_code == 400 and len(rig.bodies) == 2         # 重送一次還是失敗就把錯誤交出去


@pytest.mark.asyncio
async def test_corrupted_signature_400_is_recovered_by_stripping_too() -> None:
    rig = Rig(error_response(400, "messages.1.content.0: Invalid `signature` in `thinking` block"), turn(text_block(0, "ok")))
    model = rig.model()
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [_thinking_call("c1", "TRUNCATED")]}, tool_msg("c1")]
    events = await _stream_keep_open(model, history)
    await model.aclose()
    assert any(isinstance(e, ev.TextDelta) for e in events) and len(rig.bodies) == 2
    assert [b["type"] for b in rig.bodies[1]["messages"][1]["content"]] == ["tool_use"]


@pytest.mark.asyncio
async def test_manual_thinking_request_retries_without_thinking_after_the_strip() -> None:
    """手動思考模式不能讓進行中的回合少了開頭的思考區塊：拿掉舊區塊重送時，這一次也一併不開思考。"""
    rig = Rig(error_response(400, MISMATCH), turn(text_block(0, "ok")))
    model = rig.model(model="claude-haiku-4-5")
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [_thinking_call("c1", "S")]}, tool_msg("c1")]
    await _stream_keep_open(model, history, Sampling(extra_body={"thinking": {"type": "enabled", "budget_tokens": 2048}}))
    await model.aclose()
    assert rig.bodies[0]["thinking"]["type"] == "enabled" and "thinking" not in rig.bodies[1]
    assert [b["type"] for b in rig.bodies[1]["messages"][1]["content"]] == ["tool_use"]


@pytest.mark.asyncio
async def test_mismatch_400_without_thinking_blocks_is_raised_as_is() -> None:
    rig = Rig(error_response(400, MISMATCH))
    model = rig.model()
    with pytest.raises(ModelHTTPError):
        await _stream_keep_open(model, [{"role": "user", "content": "go"}])
    await model.aclose()
    assert len(rig.bodies) == 1


# --- 轉換的嚴格規則 -----------------------------------------------------------------------

def test_missing_orphan_and_invalid_tool_pairs_are_repaired() -> None:
    model = AnthropicModel(api_key="k")
    body = model.build_body([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [call("call:1/x", args='{"a": 1,}'), call("lost", args="{not json")]},
        tool_msg("call:1/x", "r1"),
        {"role": "user", "content": "next"},
        tool_msg("orphan", "nobody asked"),
    ], [], Sampling())
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"]
    uses = body["messages"][1]["content"]
    assert uses[0]["id"] == "call_1_x" and uses[0]["input"] == {"a": 1}            # id 消毒；結尾逗號修好
    assert uses[1]["id"] == "lost" and uses[1]["input"] == {}                      # 壞 JSON 用空物件
    user = body["messages"][2]["content"]
    assert [b["type"] for b in user] == ["tool_result", "tool_result", "text"]
    assert user[0] == {"type": "tool_result", "tool_use_id": "call_1_x", "content": "r1"}
    assert user[1]["tool_use_id"] == "lost" and user[1]["is_error"] is True        # 缺的結果補上
    assert "orphan" not in json.dumps(body)


def test_blank_text_and_empty_messages_are_dropped() -> None:
    model = AnthropicModel(api_key="k")
    body = model.build_body([
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "  \n", "tool_calls": []},
        {"role": "user", "content": ""},
        {"role": "user", "content": [{"type": "text", "text": "second"}, {"type": "text", "text": "\n\n"}]},
    ], [], Sampling())
    assert len(body["messages"]) == 1
    assert [b["text"] for b in body["messages"][0]["content"]] == ["first", "second"]


# --- 錯誤與停止原因 -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_error_event_mid_stream_raises_with_status_after_partial_output() -> None:
    reply = sse(msg_start(), text_block(0, "partial"),
                {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    model = Rig(reply).model()
    seen: list[ev.Event] = []
    with pytest.raises(ModelHTTPError) as err:
        async for e in model.stream([{"role": "user", "content": "x"}], []):
            seen.append(e)
    await model.aclose()
    assert err.value.status_code == 529 and "Overloaded" in str(err.value)
    assert "".join(e.text for e in seen if isinstance(e, ev.TextDelta)) == "partial"


@pytest.mark.asyncio
async def test_http_529_is_retried_with_backoff_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anthropic_mod, "_OVERLOAD_BACKOFF", (0.0, 0.0))
    rig = Rig(error_response(529, "Overloaded", "overloaded_error"), turn(text_block(0, "fine")))
    events = await collect(rig.model(), [{"role": "user", "content": "x"}])
    assert len(rig.bodies) == 2 and any(isinstance(e, ev.TextDelta) for e in events)

    rig = Rig(error_response(529, "Overloaded", "overloaded_error"))
    with pytest.raises(ModelHTTPError) as err:
        await collect(rig.model(), [{"role": "user", "content": "x"}])
    assert err.value.status_code == 529 and len(rig.bodies) == 3                   # 一次原始請求 + 兩次重送


@pytest.mark.asyncio
async def test_auth_error_does_not_leak_the_key() -> None:
    rig = Rig(error_response(401, "invalid x-api-key sk-ant-test", "authentication_error"))
    with pytest.raises(ModelHTTPError) as err:
        await collect(rig.model(), [{"role": "user", "content": "x"}])
    assert err.value.status_code == 401 and "sk-ant-test" not in str(err.value) and len(rig.bodies) == 1


@pytest.mark.asyncio
async def test_a_max_tokens_stop_ends_the_stream_with_a_max_tokens_finish_reason_and_a_normal_stop_does_not() -> None:
    cut = await collect(Rig(turn(text_block(0, "cut"), stop="max_tokens")).model(), [{"role": "user", "content": "x"}])
    assert [e.finish_reason for e in cut if isinstance(e, ev.StreamDone)] == ["max_tokens"]   # summary readers need it
    whole = await collect(Rig(turn(text_block(0, "done"))).model(), [{"role": "user", "content": "x"}])
    assert not [e for e in whole if isinstance(e, ev.StreamDone)]


@pytest.mark.asyncio
async def test_stop_reasons_max_tokens_and_refusal_become_notices() -> None:
    events = await collect(Rig(turn(text_block(0, "cut"), stop="max_tokens")).model(), [{"role": "user", "content": "x"}])
    assert any(isinstance(e, ev.Notice) and "max_tokens" in e.text for e in events)

    reply = sse(msg_start(), msg_delta("refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": "no"}), STOP)
    events = await collect(Rig(reply).model(), [{"role": "user", "content": "x"}])
    notices = [e for e in events if isinstance(e, ev.Notice)]
    assert len(notices) == 1 and "cyber" in notices[0].text


@pytest.mark.asyncio
async def test_stream_cut_before_message_stop_is_an_error() -> None:
    reply = sse(msg_start(), text_block(0, "half"))
    with pytest.raises(ModelHTTPError, match="message_stop"):
        await collect(Rig(reply).model(), [{"role": "user", "content": "x"}])


# --- 轉換的其他嚴格規則 ---------------------------------------------------------------------

def test_tool_ids_are_sanitized_consistently_and_collisions_get_a_suffix() -> None:
    model = AnthropicModel(api_key="k")
    body = model.build_body([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [call("a.b"), call("a_b"), call("a.b#")]},
        tool_msg("a.b", "1"), tool_msg("a_b", "2"), tool_msg("a.b#", "3"),
    ], [], Sampling())
    uses = [b["id"] for b in body["messages"][1]["content"]]
    results = [b["tool_use_id"] for b in body["messages"][2]["content"]]
    assert len(set(uses)) == 3 and all(re.fullmatch(r"[A-Za-z0-9_-]+", i) for i in uses)
    assert results == uses                                                            # 結果對得上各自的呼叫


def test_image_types_are_normalized_and_unsupported_ones_become_text() -> None:
    model = AnthropicModel(api_key="k")
    body = model.build_body([{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpg;base64,AAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/svg+xml;base64,BBBB"}}]}], [], Sampling())
    blocks = body["messages"][0]["content"]
    assert blocks[0]["source"]["media_type"] == "image/jpeg"
    assert blocks[1]["type"] == "text" and "image/svg+xml" in blocks[1]["text"]


def test_manual_thinking_is_dropped_when_the_turn_in_progress_has_no_thinking_lead() -> None:
    """手動思考模式（enabled + budget_tokens）要求進行中的回合以思考區塊開頭；歷史裡沒有就這一次不開思考。"""
    model = AnthropicModel(api_key="k", model="claude-haiku-4-5")
    manual = Sampling(extra_body={"thinking": {"type": "enabled", "budget_tokens": 2048}})
    plain_history: list[dict[str, Any]] = [
        {"role": "user", "content": "go"}, {"role": "assistant", "content": None, "tool_calls": [call("c1")]}, tool_msg("c1")]
    assert "thinking" not in model.build_body(plain_history, [], manual)
    with_lead = [plain_history[0], {"role": "assistant", "content": None, "tool_calls": [_thinking_call("c1", "SIG")]},
                 plain_history[2]]
    assert model.build_body(with_lead, [], manual)["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    fresh_prompt = model.build_body([{"role": "user", "content": "new question"}], [], manual)
    assert fresh_prompt["thinking"]["type"] == "enabled"                              # 還沒進入工具迴圈：照常開著
    adaptive = AnthropicModel(api_key="k").build_body(plain_history, [], Sampling(extra_body={"thinking": {"type": "adaptive"}}))
    assert adaptive["thinking"] == {"type": "adaptive"}                               # adaptive 沒有這個限制


@pytest.mark.asyncio
async def test_multibyte_text_split_inside_a_character_is_decoded_whole() -> None:
    events = [msg_start(), *text_block(0, "跨越網路區塊的中文 \U0001F600 emoji"), msg_delta(), STOP]
    raw = "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode()

    async def pieces() -> AsyncIterator[bytes]:
        for i in range(0, len(raw), 3):                  # 3 個位元組一塊：一定會把 UTF-8 字元切在中間
            yield raw[i:i + 3]

    reply = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=pieces())
    got = await collect(Rig(reply).model(), [{"role": "user", "content": "x"}])
    assert "".join(e.text for e in got if isinstance(e, ev.TextDelta)) == "跨越網路區塊的中文 \U0001F600 emoji"
