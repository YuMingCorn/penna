"""codex provider（OpenAI Responses API，API key）：請求本體、串流事件、推理項目往返、用量與錯誤。

全部用 httpx.MockTransport，不連真的 API。
"""
from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from penna.model.client import ModelHTTPError
from penna.model.providers.codex import CodexModel
from penna.model.sampling import Sampling
from penna.runtime import events as ev

KEY = "zq9Kd82LmXv4Tn"      # 刻意不用 sk- 開頭：一般的遮蔽規則認不得它，只有「已知金鑰」比對才會遮掉


# --- 假伺服器 --------------------------------------------------------------------------

def event(kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": kind, **fields}


def sse_bytes(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode()


def stream_reply(*events: dict[str, Any]) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_bytes(*events))


def http_reply(status: int, body: dict[str, Any]) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(status, json=body)


def completed(usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return event("response.completed", response={"id": "resp_1", "status": "completed", "usage": usage})


def make(*replies: Callable[[], httpx.Response], seen: list[httpx.Request] | None = None,
         **kwargs: Any) -> CodexModel:
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return (queue.pop(0) if len(queue) > 1 else queue[0])()

    kwargs.setdefault("api_key", KEY)
    return CodexModel(transport=httpx.MockTransport(handler), **kwargs)


async def drain(model: CodexModel, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                sampling: Sampling | None = None) -> tuple[list[ev.Event], Exception | None]:
    out: list[ev.Event] = []
    error: Exception | None = None
    try:
        async for e in model.stream(messages, tools or [], sampling=sampling):
            out.append(e)
    except ModelHTTPError as exc:
        error = exc
    finally:
        await model.aclose()
    return out, error


def body_of(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


READ = {"type": "function", "function": {"name": "read_file", "description": "讀檔",
                                          "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                         "required": ["path"]}}}
RS_1 = {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Looking at files"}],
        "encrypted_content": "ENC1"}


def fn_added(output_index: int, item_id: str, call_id: str, name: str = "read_file") -> dict[str, Any]:
    return event("response.output_item.added", output_index=output_index,
                 item={"type": "function_call", "id": item_id, "call_id": call_id, "name": name, "arguments": ""})


def fn_delta(output_index: int, item_id: str, delta: str) -> dict[str, Any]:
    return event("response.function_call_arguments.delta", output_index=output_index, item_id=item_id, delta=delta)


def fn_done(output_index: int, item_id: str, call_id: str, arguments: str,
            name: str = "read_file") -> dict[str, Any]:
    return event("response.output_item.done", output_index=output_index,
                 item={"type": "function_call", "id": item_id, "call_id": call_id, "name": name,
                       "arguments": arguments, "status": "completed"})


# --- 請求本體 --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_turn_tool_conversation_becomes_responses_input():
    image = "data:image/png;base64,AAAA"
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "規則一"},
        {"role": "system", "content": "規則二"},
        {"role": "user", "content": [{"type": "text", "text": "看這張圖"},
                                     {"type": "image_url", "image_url": {"url": image}}]},
        {"role": "assistant", "content": "我先讀檔",
         "tool_calls": [
             {"id": "call_a", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
              "extra_content": {"openai": {"reasoning": [RS_1], "phase": "commentary"}}},
             {"id": "call_b", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "b.py"}'}}]},
        {"role": "tool", "tool_call_id": "call_a", "content": "內容 A"},
        {"role": "tool", "tool_call_id": "call_b", "content": [{"type": "text", "text": "內容 B"}]},
        {"role": "assistant", "content": "讀完了"},
        {"role": "user", "content": "再來"},
    ]
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen, model="gpt-6.2-sol")
    await drain(model, messages, [READ], Sampling(max_tokens=2048))
    body = body_of(seen[0])
    assert body["instructions"] == "規則一\n\n規則二"
    assert body["max_output_tokens"] == 2048
    assert "max_tokens" not in body
    assert body["tools"] == [{"type": "function", "name": "read_file", "description": "讀檔",
                              "parameters": READ["function"]["parameters"], "strict": False}]
    assert body["input"] == [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "看這張圖"},
                     {"type": "input_image", "image_url": image, "detail": "auto"}]},
        RS_1,
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "我先讀檔"}]},
        {"type": "function_call", "call_id": "call_a", "name": "read_file", "arguments": '{"path": "a.py"}'},
        {"type": "function_call", "call_id": "call_b", "name": "read_file", "arguments": '{"path": "b.py"}'},
        {"type": "function_call_output", "call_id": "call_a", "output": "內容 A"},
        {"type": "function_call_output", "call_id": "call_b", "output": "內容 B"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "讀完了"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "再來"}]},
    ]


# --- 串流 ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_parallel_function_calls_with_split_argument_deltas():
    model = make(stream_reply(
        event("response.output_item.added", output_index=0,
              item={"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": ""}),
        event("response.reasoning_summary_part.added", item_id="rs_1", output_index=0, summary_index=0,
              part={"type": "summary_text", "text": ""}),
        event("response.reasoning_summary_text.delta", item_id="rs_1", output_index=0, summary_index=0,
              delta="Looking at "),
        event("response.reasoning_summary_text.delta", item_id="rs_1", output_index=0, summary_index=0,
              delta="files"),
        event("response.reasoning_summary_part.added", item_id="rs_1", output_index=0, summary_index=1,
              part={"type": "summary_text", "text": ""}),
        event("response.reasoning_summary_text.delta", item_id="rs_1", output_index=0, summary_index=1,
              delta="Then reading"),
        event("response.output_item.done", output_index=0, item=RS_1),
        fn_added(1, "fc_1", "call_a"),
        fn_added(2, "fc_2", "call_b"),
        fn_delta(1, "fc_1", '{"pa'),
        fn_delta(2, "fc_2", '{"path": '),
        fn_delta(1, "fc_1", 'th": "a.py"}'),
        fn_delta(2, "fc_2", '"b.py"}'),
        event("response.function_call_arguments.done", item_id="fc_1", output_index=1,
              arguments='{"path": "a.py"}'),
        event("response.function_call_arguments.done", item_id="fc_2", output_index=2,
              arguments='{"path": "b.py"}'),
        fn_done(1, "fc_1", "call_a", '{"path": "a.py"}'),
        fn_done(2, "fc_2", "call_b", '{"path": "b.py"}'),
        completed({"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})))
    events, error = await drain(model, [{"role": "user", "content": "讀兩個檔"}], [READ])
    assert error is None
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert [(s.index, s.id, s.name) for s in starts] == [(0, "call_a", "read_file"), (1, "call_b", "read_file")]
    assert starts[0].extra_content == {"openai": {"reasoning": [RS_1]}}
    assert starts[1].extra_content is None
    args: dict[int, str] = {0: "", 1: ""}
    for e in events:
        if isinstance(e, ev.ToolCallArgsDelta):
            args[e.index] += e.text
    assert {i: json.loads(a) for i, a in args.items()} == {0: {"path": "a.py"}, 1: {"path": "b.py"}}
    assert "".join(e.text for e in events if isinstance(e, ev.ThinkingDelta)) == "Looking at files\n\nThen reading"
    assert [e for e in events if isinstance(e, ev.Usage)] == [ev.Usage(prompt_tokens=10, completion_tokens=5,
                                                                        total_tokens=15, cached_tokens=0)]


# --- 推理項目往返 ----------------------------------------------------------------------


# --- 錯誤 ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_response_failed_raises_with_code_and_scrubs_the_key():
    model = make(stream_reply(
        event("response.created", response={"id": "resp_1"}),
        event("response.output_text.delta", item_id="msg_1", delta="半句"),
        event("response.failed", response={"id": "resp_1", "status": "failed", "error": {
            "code": "rate_limit_exceeded",
            "message": f"Rate limit reached for gpt-6.2-sol (key {KEY}). Please try again in 11s."}})))
    events, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and error.status_code == 0
    assert "Rate limit reached" in str(error) and "rate_limit_exceeded" in str(error)
    assert KEY not in str(error) and "***" in str(error)
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["半句"]


@pytest.mark.asyncio
async def test_nested_error_event_is_raised_and_scrubbed():
    model = make(stream_reply(event("error", error={"message": f"bad key {KEY}", "code": "invalid_api_key"})))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and KEY not in str(error)


@pytest.mark.asyncio
async def test_http_401_goes_through_the_shared_error_path_without_the_key():
    model = make(http_reply(401, {"error": {"message": f"Incorrect API key provided: {KEY}.",
                                            "type": "invalid_request_error"}}))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and error.status_code == 401 and KEY not in str(error)


# --- 註冊與視窗 ------------------------------------------------------------------------


