"""Anthropic provider：用 httpx.MockTransport 驗請求本體的形狀、串流解析、思考區塊來回、用量與錯誤。

不送任何真的請求。測試都走 model.stream，所以測到的是和 runtime 實際呼叫同一條路徑。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from penna.model.client import ModelHTTPError
from penna.model.providers.anthropic import AnthropicModel
from penna.model.sampling import Sampling
from penna.runtime import events as ev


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


def tool_msg(call_id: str, content: Any = "ok") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def call(id_: str, name: str = "read_file", args: str = '{"path": "a.py"}', extra: Any = None) -> dict[str, Any]:
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": args},
            **({"extra_content": extra} if extra else {})}


# --- 請求本體 ----------------------------------------------------------------------------


# --- 取樣與 max_tokens ------------------------------------------------------------------


# --- 串流解析 ----------------------------------------------------------------------------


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


async def _stream_keep_open(model: AnthropicModel, messages: list[dict[str, Any]],
                            sampling: Sampling | None = None) -> list[ev.Event]:
    return [e async for e in model.stream(messages, [], sampling=sampling)]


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


# --- 錯誤與停止原因 -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_error_does_not_leak_the_key() -> None:
    rig = Rig(error_response(401, "invalid x-api-key sk-ant-test", "authentication_error"))
    with pytest.raises(ModelHTTPError) as err:
        await collect(rig.model(), [{"role": "user", "content": "x"}])
    assert err.value.status_code == 401 and "sk-ant-test" not in str(err.value) and len(rig.bodies) == 1


@pytest.mark.asyncio
async def test_stream_cut_before_message_stop_is_an_error() -> None:
    reply = sse(msg_start(), text_block(0, "half"))
    with pytest.raises(ModelHTTPError, match="message_stop"):
        await collect(Rig(reply).model(), [{"role": "user", "content": "x"}])


# --- 轉換的其他嚴格規則 ---------------------------------------------------------------------


