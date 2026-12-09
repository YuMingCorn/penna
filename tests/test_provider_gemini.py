"""Gemini 原生 provider：請求形狀、訊息轉換、串流解析、thought signature 往返、用量與錯誤。

全部用 httpx.MockTransport，不連真的 API。
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from penna.model.client import ModelHTTPError
from penna.model.providers.gemini import GENERATED_ID_PREFIX, GeminiModel
from penna.model.sampling import Sampling
from penna.runtime.events import Event, TextDelta, ToolCallArgsDelta, ToolCallStart, Usage

SIG = "c2lnbmF0dXJlLUE="


def sse(*chunks: dict[str, Any]) -> bytes:
    return "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks).encode()


def parts_chunk(*parts: dict[str, Any], finish: str | None = None, usage: dict[str, Any] | None = None,
                ) -> dict[str, Any]:
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": list(parts)}, "index": 0}
    if finish:
        candidate["finishReason"] = finish
    chunk: dict[str, Any] = {"candidates": [candidate]}
    if usage:
        chunk["usageMetadata"] = usage
    return chunk


def make(*bodies: bytes, model: str = "gemini-4-hydrogen", **kw: Any) -> tuple[GeminiModel, list[httpx.Request]]:
    """依序回 bodies 的模型；第二次以後的請求用最後一個。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = bodies[min(len(seen), len(bodies)) - 1]
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    return GeminiModel(base_url="", api_key="test-key", model=model, transport=httpx.MockTransport(handler),
                       **kw), seen


async def run(model: GeminiModel, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
              sampling: Sampling | None = None) -> list[Event]:
    return [e async for e in model.stream(messages, tools or [], sampling=sampling)]


def sent(request: httpx.Request) -> dict[str, Any]:
    body = json.loads(request.content)
    assert isinstance(body, dict)
    return body


USER = [{"role": "user", "content": "hi"}]
PLAIN = sse(parts_chunk({"text": "ok"}, finish="STOP"))

READ_TOOL = {"type": "function", "function": {
    "name": "read_file", "description": "讀檔",
    "parameters": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
                   "properties": {"path": {"type": "string"}}, "required": ["path"],
                   "additionalProperties": False}}}


def call(cid: str, name: str, args: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
            **({"extra_content": extra} if extra else {})}


def sig_extra(sig: str = SIG) -> dict[str, Any]:
    return {"google": {"thought_signature": sig}}


# --- 請求形狀 -----------------------------------------------------------------


# --- 取樣參數 -----------------------------------------------------------------


# --- 訊息轉換 -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_history_with_parallel_calls_becomes_grouped_function_parts():
    model, seen = make(PLAIN)
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "看兩個檔案"},
        {"role": "assistant", "content": "好，我來看。", "tool_calls": [
            call("fc-1", "read_file", {"path": "a.py"}, sig_extra()),
            call("fc-2", "read_file", {"path": "b.py"})]},
        {"role": "tool", "tool_call_id": "fc-1", "content": "AAA"},
        {"role": "tool", "tool_call_id": "fc-2", "content": [{"type": "text", "text": "BBB"}]},
        {"role": "user", "content": "再說明一次"},
        {"role": "assistant", "content": "第二段"},
        {"role": "assistant", "content": "第三段"},
        {"role": "user", "content": "好"},
    ]
    await run(model, messages, [READ_TOOL])
    contents = sent(seen[0])["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user", "model", "user"]
    assert contents[1]["parts"] == [
        {"text": "好，我來看。"},
        {"functionCall": {"name": "read_file", "args": {"path": "a.py"}, "id": "fc-1"}, "thoughtSignature": SIG},
        {"functionCall": {"name": "read_file", "args": {"path": "b.py"}, "id": "fc-2"}},
    ]
    # 兩個回應在同一個 user 回合，後面緊接的 user 文字也併進來；名稱從先前的呼叫查
    assert contents[2]["parts"] == [
        {"functionResponse": {"name": "read_file", "id": "fc-1", "response": {"result": "AAA"}}},
        {"functionResponse": {"name": "read_file", "id": "fc-2", "response": {"result": "BBB"}}},
        {"text": "再說明一次"},
    ]
    assert contents[3]["parts"] == [{"text": "第二段"}, {"text": "第三段"}]


# --- thought signature --------------------------------------------------------


@pytest.mark.asyncio
async def test_thought_signature_round_trip_through_extra_content():
    first = sse(parts_chunk({"text": "讓我看看", "thought": True}),
                  parts_chunk({"functionCall": {"id": "srv-1", "name": "read_file", "args": {"path": "a.py"}},
                               "thoughtSignature": SIG},
                              {"functionCall": {"id": "srv-2", "name": "read_file", "args": {"path": "b.py"}}},
                              finish="STOP"))
    second = sse(parts_chunk({"text": "看完了"}, finish="STOP"))
    model, seen = make(first, second)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "看 a 和 b"}]
    events = await run(model, messages, [READ_TOOL])

    starts = [e for e in events if isinstance(e, ToolCallStart)]
    assert [(s.index, s.id, s.name) for s in starts] == [(0, "srv-1", "read_file"), (1, "srv-2", "read_file")]
    assert starts[0].extra_content == sig_extra()
    assert starts[1].extra_content is None        # 平行呼叫只有第一個有簽章，不能複製

    # 用 runtime 的方式把事件組成 assistant 訊息，再送下一輪
    args = {e.index: "".join(d.text for d in events if isinstance(d, ToolCallArgsDelta) and d.index == e.index)
            for e in starts}
    assistant = {"role": "assistant", "content": None, "tool_calls": [
        {"id": s.id, "type": "function", "function": {"name": s.name, "arguments": args[s.index]},
         **({"extra_content": s.extra_content} if s.extra_content else {})} for s in starts]}
    messages += [assistant, {"role": "tool", "tool_call_id": "srv-1", "content": "A"},
                 {"role": "tool", "tool_call_id": "srv-2", "content": "B"}]
    await run(model, messages, [READ_TOOL])

    contents = sent(seen[1])["contents"]
    assert contents[1] == {"role": "model", "parts": [
        {"functionCall": {"name": "read_file", "args": {"path": "a.py"}, "id": "srv-1"}, "thoughtSignature": SIG},
        {"functionCall": {"name": "read_file", "args": {"path": "b.py"}, "id": "srv-2"}}]}
    assert [p["functionResponse"]["id"] for p in contents[2]["parts"]] == ["srv-1", "srv-2"]


# --- 串流解析 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_parallel_function_calls_in_one_chunk():
    chunk = parts_chunk(
        {"text": "我同時讀兩個"},
        {"functionCall": {"id": "p1", "name": "read_file", "args": {"path": "a"}}, "thoughtSignature": SIG},
        {"functionCall": {"name": "read_file", "args": {"path": "中文"}}},
        finish="STOP")
    model, _ = make(sse(chunk))
    events = await run(model, USER, [READ_TOOL])
    assert isinstance(events[0], TextDelta)
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    deltas = [e for e in events if isinstance(e, ToolCallArgsDelta)]
    assert [s.index for s in starts] == [0, 1] and [d.index for d in deltas] == [0, 1]
    assert starts[0].id == "p1" and starts[0].extra_content == sig_extra()
    assert starts[1].id.startswith(GENERATED_ID_PREFIX) and starts[1].extra_content is None
    assert json.loads(deltas[0].text) == {"path": "a"}
    assert json.loads(deltas[1].text) == {"path": "中文"}
    assert "中文" in deltas[1].text                    # 不轉成 \uXXXX
    assert events.index(starts[0]) < events.index(deltas[0]) < events.index(starts[1])


# --- 被擋與異常結束 -----------------------------------------------------------

@pytest.mark.asyncio
async def test_blocked_prompt_raises_a_clear_error_after_reporting_usage():
    body = sse({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"},
                  "usageMetadata": {"promptTokenCount": 12, "totalTokenCount": 12}})
    model, _ = make(body)
    events: list[Event] = []
    with pytest.raises(ModelHTTPError) as caught:
        async for e in model.stream(USER, []):
            events.append(e)
    assert "PROHIBITED_CONTENT" in str(caught.value) and "提示詞" in str(caught.value)
    assert "test-key" not in str(caught.value)
    assert events == [Usage(prompt_tokens=12, completion_tokens=0, total_tokens=12, cached_tokens=0)]


@pytest.mark.asyncio
async def test_an_error_object_inside_the_stream_raises_without_leaking_the_key():
    body = sse({"error": {"code": 503, "message": "overloaded, key=test-key", "status": "UNAVAILABLE"}})
    model, _ = make(body)
    with pytest.raises(ModelHTTPError) as caught:
        await run(model, USER)
    assert "overloaded" in str(caught.value) and "test-key" not in str(caught.value)


# --- 登錄、金鑰與視窗 ---------------------------------------------------------


