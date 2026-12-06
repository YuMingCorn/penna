"""codex provider（OpenAI Responses API，API key）：請求本體、串流事件、推理項目往返、用量與錯誤。

全部用 httpx.MockTransport，不連真的 API。
"""
from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from penna.context.compact import is_context_overflow
from penna.model.client import ModelHTTPError
from penna.model.providers import PROVIDERS, make_model, provider_key_from_env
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


def assistant_from(events: list[ev.Event]) -> dict[str, Any]:
    """和 runtime/loop.py 一樣，把串流事件組回 assistant 訊息（含 extra_content）。"""
    calls: dict[int, dict[str, Any]] = {}
    for e in events:
        if isinstance(e, ev.ToolCallStart):
            calls[e.index] = {"id": e.id, "type": "function", "function": {"name": e.name, "arguments": ""},
                              **({"extra_content": e.extra_content} if e.extra_content else {})}
        elif isinstance(e, ev.ToolCallArgsDelta):
            calls[e.index]["function"]["arguments"] += e.text
    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    msg: dict[str, Any] = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return msg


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
async def test_request_url_headers_and_fixed_fields():
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen, model="gpt-6.2-sol")
    await drain(model, [{"role": "user", "content": "hi"}], [READ])
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = body_of(request)
    assert body["model"] == "gpt-6.2-sol"
    assert body["stream"] is True and body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["parallel_tool_calls"] is True
    assert body["reasoning"] == {"summary": "auto"}
    assert "messages" not in body and "stream_options" not in body


@pytest.mark.asyncio
async def test_default_model_when_none_given():
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen)
    await drain(model, [{"role": "user", "content": "hi"}])
    assert body_of(seen[0])["model"] == CodexModel.default_model == model.name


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


@pytest.mark.asyncio
async def test_no_tools_means_no_tools_and_no_parallel_flag_and_no_instructions():
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen)
    await drain(model, [{"role": "user", "content": "hi"}])
    body = body_of(seen[0])
    assert "tools" not in body and "parallel_tool_calls" not in body and "instructions" not in body


@pytest.mark.asyncio
async def test_tool_result_with_an_image_becomes_an_output_list():
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "截圖"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call_a", "type": "function", "function": {"name": "shot", "arguments": ""}}]},
        {"role": "tool", "tool_call_id": "call_a",
         "content": [{"type": "text", "text": "畫面"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ"}}]}]
    seen: list[httpx.Request] = []
    await drain(make(stream_reply(completed()), seen=seen), messages)
    items = body_of(seen[0])["input"]
    assert items[1] == {"type": "function_call", "call_id": "call_a", "name": "shot", "arguments": "{}"}
    assert items[2] == {"type": "function_call_output", "call_id": "call_a",
                        "output": [{"type": "input_text", "text": "畫面"},
                                   {"type": "input_image", "image_url": "data:image/png;base64,QQ", "detail": "auto"}]}


@pytest.mark.asyncio
async def test_default_temperature_zero_is_not_sent_but_extra_body_can():
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen, temperature=0.0)
    assert model.sampling.temperature == 0.0
    await drain(model, [{"role": "user", "content": "hi"}], sampling=Sampling(top_k=40, min_p=0.1, seed=7,
                                                                             presence_penalty=0.5,
                                                                             repetition_penalty=1.1))
    body = body_of(seen[0])
    for dropped in ("temperature", "top_p", "top_k", "min_p", "seed", "presence_penalty", "repetition_penalty"):
        assert dropped not in body
    seen.clear()
    model = make(stream_reply(completed()), seen=seen, sampling=Sampling(top_p=0.9, extra_body={"temperature": 0.2}))
    await drain(model, [{"role": "user", "content": "hi"}])
    body = body_of(seen[0])
    assert body["temperature"] == 0.2 and body["top_p"] == 0.9


def test_extra_body_merges_reasoning_per_key_and_none_removes_a_default():
    model = make()
    messages = [{"role": "user", "content": "hi"}]
    body = model.build_body(messages, [READ], Sampling(extra_body={
        "reasoning": {"effort": "high"}, "service_tier": "priority"}))
    assert body["reasoning"] == {"summary": "auto", "effort": "high"}
    assert body["service_tier"] == "priority"
    body = model.build_body(messages, [READ], Sampling(extra_body={
        "reasoning": {"summary": None}, "parallel_tool_calls": None, "include": None}))
    assert body["reasoning"] == {}
    assert "parallel_tool_calls" not in body and "include" not in body


@pytest.mark.asyncio
async def test_a_rejected_temperature_is_dropped_and_the_request_is_retried():
    seen: list[httpx.Request] = []
    rejected = http_reply(400, {"error": {"message": "Unsupported parameter: 'temperature' is not supported "
                                                     "with this model.", "type": "invalid_request_error",
                                          "param": "temperature"}})
    model = make(rejected, stream_reply(event("response.output_text.delta", item_id="msg_1", delta="好"),
                                        completed()),
                 seen=seen, sampling=Sampling(extra_body={"temperature": 0.3}))
    events, error = await drain(model, [{"role": "user", "content": "hi"}])
    assert error is None
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["好"]
    assert "temperature" in body_of(seen[0]) and "temperature" not in body_of(seen[1])
    assert model.rejected_params == {"temperature"}


# --- 串流 ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_streamed_text_reply_and_usage():
    usage = {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 80,
             "output_tokens_details": {"reasoning_tokens": 50}, "total_tokens": 1280}
    model = make(stream_reply(
        event("response.created", response={"id": "resp_1", "status": "in_progress"}),
        event("response.in_progress", response={"id": "resp_1"}),
        event("response.output_item.added", output_index=0,
              item={"type": "message", "id": "msg_1", "role": "assistant", "content": []}),
        event("response.content_part.added", item_id="msg_1", output_index=0, content_index=0,
              part={"type": "output_text", "text": ""}),
        event("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta="你"),
        event("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta="好"),
        event("response.output_text.done", item_id="msg_1", output_index=0, content_index=0, text="你好"),
        event("response.output_item.done", output_index=0,
              item={"type": "message", "id": "msg_1", "role": "assistant", "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "你好"}]}),
        completed(usage)))
    events, error = await drain(model, [{"role": "user", "content": "hi"}])
    assert error is None
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["你", "好"]    # 完成的項目不會把文字再送一次
    usages = [e for e in events if isinstance(e, ev.Usage)]
    assert usages == [ev.Usage(prompt_tokens=1200, completion_tokens=80, total_tokens=1280, cached_tokens=1000)]
    assert events[-1] is usages[0]
    assert not any(isinstance(e, (ev.ToolCallStart, ev.ThinkingDelta)) for e in events)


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


@pytest.mark.asyncio
async def test_arguments_come_from_the_done_item_when_no_deltas_arrive():
    model = make(stream_reply(fn_added(0, "fc_1", "call_a"), fn_done(0, "fc_1", "call_a", '{"path": "a.py"}'),
                              completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}], [READ])
    assert [(type(e).__name__, getattr(e, "text", None)) for e in events] == [
        ("ToolCallStart", None), ("ToolCallArgsDelta", '{"path": "a.py"}')]


@pytest.mark.asyncio
async def test_a_call_with_only_a_done_item_still_starts_and_text_comes_from_the_done_message():
    model = make(stream_reply(
        event("response.output_item.done", output_index=0,
              item={"type": "message", "id": "msg_1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "沒有 delta"}]}),
        fn_done(1, "fc_1", "call_a", '{"path": "a.py"}'), completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}], [READ])
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["沒有 delta"]
    assert [(e.index, e.id) for e in events if isinstance(e, ev.ToolCallStart)] == [(0, "call_a")]
    assert [e.text for e in events if isinstance(e, ev.ToolCallArgsDelta)] == ['{"path": "a.py"}']


@pytest.mark.asyncio
async def test_the_tool_index_counts_calls_only_and_a_late_delta_without_item_id_uses_output_index():
    model = make(stream_reply(
        event("response.output_item.added", output_index=0, item={"type": "reasoning", "id": "rs_9", "summary": []}),
        event("response.output_item.added", output_index=1,
              item={"type": "message", "id": "msg_1", "role": "assistant", "content": []}),
        fn_added(2, "fc_7", "call_z"),
        event("response.function_call_arguments.delta", output_index=2, delta="{}"),
        completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}], [READ])
    assert [(type(e).__name__, getattr(e, "index", None)) for e in events] == [
        ("ToolCallStart", 0), ("ToolCallArgsDelta", 0)]


# --- 推理項目往返 ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reasoning_items_round_trip_through_extra_content():
    seen: list[httpx.Request] = []
    first = stream_reply(
        event("response.output_item.done", output_index=0, item=RS_1),
        fn_added(1, "fc_1", "call_a"), fn_delta(1, "fc_1", '{"path": "a.py"}'),
        fn_done(1, "fc_1", "call_a", '{"path": "a.py"}'), completed())
    second = stream_reply(event("response.output_text.delta", item_id="msg_2", delta="完成"), completed())
    model = make(first, second, seen=seen)
    user = {"role": "user", "content": "讀 a.py"}
    events, _ = await drain(model, [user], [READ])
    assistant = assistant_from(events)
    assert assistant["tool_calls"][0]["extra_content"] == {"openai": {"reasoning": [RS_1]}}
    # runtime 會把 assistant 訊息（含 extra_content）存進對話，下一輪原樣帶回
    again = json.loads(json.dumps(assistant))
    model = make(second, seen=seen)
    await drain(model, [user, again, {"role": "tool", "tool_call_id": "call_a", "content": "print(1)"}], [READ])
    assert body_of(seen[-1])["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "讀 a.py"}]},
        RS_1,
        {"type": "function_call", "call_id": "call_a", "name": "read_file", "arguments": '{"path": "a.py"}'},
        {"type": "function_call_output", "call_id": "call_a", "output": "print(1)"}]


@pytest.mark.asyncio
async def test_reasoning_without_encrypted_content_is_not_kept_and_interleaved_ones_follow_their_call():
    rs_2 = {"type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "ENC2", "status": "completed"}
    no_cipher = {"type": "reasoning", "id": "rs_3", "summary": [], "encrypted_content": None}
    model = make(stream_reply(
        event("response.output_item.done", output_index=0, item=no_cipher),
        event("response.output_item.done", output_index=1, item=RS_1),
        fn_added(2, "fc_1", "call_a"),
        event("response.output_item.done", output_index=3, item=rs_2),
        fn_added(4, "fc_2", "call_b"), completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}], [READ])
    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert starts[0].extra_content == {"openai": {"reasoning": [RS_1]}}
    kept_2 = {"type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "ENC2"}   # status 這類欄位不重放
    assert starts[1].extra_content == {"openai": {"reasoning": [kept_2]}}
    seen: list[httpx.Request] = []
    again = json.loads(json.dumps(assistant_from(events)))
    await drain(make(stream_reply(completed()), seen=seen), [{"role": "user", "content": "x"}, again], [READ])
    assert [i.get("id") or i.get("call_id") for i in body_of(seen[0])["input"][1:]] == [
        "rs_1", "call_a", "rs_2", "call_b"]


@pytest.mark.asyncio
async def test_reasoning_with_no_tool_call_is_dropped():
    model = make(stream_reply(event("response.output_item.done", output_index=0, item=RS_1),
                              event("response.output_text.delta", item_id="msg_1", delta="好"), completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}])
    assert assistant_from(events) == {"role": "assistant", "content": "好"}


@pytest.mark.asyncio
async def test_message_phase_is_carried_on_the_next_tool_call_and_replayed_only_when_the_model_gave_one():
    commentary = {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary",
                  "content": [{"type": "output_text", "text": "我先讀檔"}]}
    model = make(stream_reply(
        event("response.output_item.done", output_index=0, item=RS_1),
        event("response.output_text.delta", item_id="msg_1", delta="我先讀檔"),
        event("response.output_item.done", output_index=1, item=commentary),
        fn_added(2, "fc_1", "call_a"), fn_done(2, "fc_1", "call_a", "{}"), completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}], [READ])
    start = next(e for e in events if isinstance(e, ev.ToolCallStart))
    assert start.extra_content == {"openai": {"reasoning": [RS_1], "phase": "commentary"}}
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["我先讀檔"]      # 完成的項目不重送文字
    seen: list[httpx.Request] = []
    again = json.loads(json.dumps(assistant_from(events)))
    await drain(make(stream_reply(completed()), seen=seen), [{"role": "user", "content": "x"}, again], [READ])
    assert body_of(seen[0])["input"][1:4] == [
        RS_1, {"type": "message", "role": "assistant", "phase": "commentary",
               "content": [{"type": "output_text", "text": "我先讀檔"}]},
        {"type": "function_call", "call_id": "call_a", "name": "read_file", "arguments": "{}"}]
    # 模型沒給 phase：不憑空補一個
    no_phase = {"role": "assistant", "content": "文字", "tool_calls": [
        {"id": "call_a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]}
    assert "phase" not in CodexModel(api_key=KEY).build_body([no_phase], [], Sampling())["input"][0]


@pytest.mark.asyncio
async def test_a_text_delta_without_item_id_is_not_sent_again_by_the_done_message():
    model = make(stream_reply(
        event("response.output_text.delta", delta="你好"),
        event("response.output_item.done", output_index=0,
              item={"type": "message", "id": "msg_1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "你好"}]}),
        completed()))
    events, _ = await drain(model, [{"role": "user", "content": "x"}])
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["你好"]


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
async def test_top_level_error_event_raises_and_context_overflow_is_recognised():
    model = make(stream_reply(event("error", code="context_length_exceeded", param=None, sequence_number=2,
                                    message="Your input exceeds the context window of this model.")))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError)
    assert "context window" in str(error) and "context_length_exceeded" in str(error)
    assert is_context_overflow(error)


@pytest.mark.asyncio
async def test_nested_error_event_is_raised_and_scrubbed():
    model = make(stream_reply(event("error", error={"message": f"bad key {KEY}", "code": "invalid_api_key"})))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and KEY not in str(error)


@pytest.mark.asyncio
async def test_json_chunks_that_are_not_objects_are_skipped():
    raw = b'data: [1, 2]\n\ndata: "str"\n\n' + sse_bytes(event("response.output_text.delta", item_id="m", delta="好"),
                                                         completed())
    model = make(lambda: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw))
    events, error = await drain(model, [{"role": "user", "content": "x"}])
    assert error is None and [e.text for e in events if isinstance(e, ev.TextDelta)] == ["好"]


@pytest.mark.asyncio
async def test_failed_without_details_still_says_something():
    _, error = await drain(make(stream_reply(event("response.failed", response={"id": "r"}))),
                           [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and "response.failed" in str(error)


@pytest.mark.asyncio
async def test_incomplete_reports_usage_then_raises():
    model = make(stream_reply(
        event("response.output_text.delta", item_id="msg_1", delta="半"),
        event("response.incomplete", response={"id": "r", "status": "incomplete",
                                               "incomplete_details": {"reason": "max_output_tokens"},
                                               "usage": {"input_tokens": 100, "output_tokens": 4096,
                                                         "total_tokens": 4196}})))
    events, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and "max_output_tokens" in str(error)
    assert not is_context_overflow(error)
    assert [e for e in events if isinstance(e, ev.Usage)] == [ev.Usage(prompt_tokens=100, completion_tokens=4096,
                                                                        total_tokens=4196)]


@pytest.mark.asyncio
async def test_content_filter_incomplete_is_named():
    model = make(stream_reply(event("response.incomplete", response={"incomplete_details": {"reason": "content_filter"}})))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and "content_filter" in str(error)


@pytest.mark.asyncio
async def test_stream_that_ends_before_completed_is_an_error():
    model = make(stream_reply(event("response.output_text.delta", item_id="msg_1", delta="半")))
    events, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and "response.completed" in str(error)
    assert [e.text for e in events if isinstance(e, ev.TextDelta)] == ["半"]


@pytest.mark.asyncio
async def test_http_401_goes_through_the_shared_error_path_without_the_key():
    model = make(http_reply(401, {"error": {"message": f"Incorrect API key provided: {KEY}.",
                                            "type": "invalid_request_error"}}))
    _, error = await drain(model, [{"role": "user", "content": "x"}])
    assert isinstance(error, ModelHTTPError) and error.status_code == 401 and KEY not in str(error)


# --- 註冊與視窗 ------------------------------------------------------------------------

def test_registry_and_key_environment_variables(monkeypatch: pytest.MonkeyPatch):
    assert PROVIDERS["codex"] is CodexModel
    assert isinstance(make_model("codex", api_key="k"), CodexModel)
    for name in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert provider_key_from_env("codex") == ""
    monkeypatch.setenv("OPENAI_API_KEY", "from-openai")
    assert provider_key_from_env("codex") == "from-openai"
    monkeypatch.setenv("CODEX_API_KEY", "from-codex")
    assert provider_key_from_env("codex") == "from-codex"


@pytest.mark.asyncio
async def test_probe_makes_no_request_and_reports_the_known_window():
    seen: list[httpx.Request] = []
    model = make(stream_reply(completed()), seen=seen)
    info = await model.probe_engine()
    assert info.context_tokens == CodexModel.default_window == model.window_for("gpt-6.2-sol") == 272_000
    assert info.healthy and seen == []
