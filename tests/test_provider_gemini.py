"""Gemini 原生 provider：請求形狀、訊息轉換、串流解析、thought signature 往返、用量與錯誤。

全部用 httpx.MockTransport，不連真的 API。
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from penna.model.client import ModelHTTPError
from penna.model.providers import PROVIDERS, make_model, provider_key_from_env
from penna.model.providers.gemini import (DUMMY_THOUGHT_SIGNATURE, GENERATED_ID_PREFIX, GeminiModel)
from penna.model.sampling import Sampling
from penna.runtime.events import (Event, Notice, StreamDone, TextDelta, ThinkingDelta, ToolCallArgsDelta, ToolCallStart,
                                  Usage)

URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"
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

@pytest.mark.asyncio
async def test_request_url_headers_and_body_shape():
    model, seen = make(PLAIN)
    messages = [{"role": "system", "content": "規則一"}, {"role": "system", "content": "規則二"},
                {"role": "user", "content": "hi"}]
    await run(model, messages, [READ_TOOL], Sampling(max_tokens=512, seed=7))
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["x-goog-api-key"] == "test-key"
    assert "authorization" not in request.headers
    body = sent(request)
    assert body["systemInstruction"] == {"parts": [{"text": "規則一\n\n規則二"}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert "stream" not in body and "model" not in body and "messages" not in body
    assert body["generationConfig"]["maxOutputTokens"] == 512
    assert body["generationConfig"]["seed"] == 7
    assert body["generationConfig"]["thinkingConfig"] == {"includeThoughts": True}


@pytest.mark.asyncio
async def test_tools_become_function_declarations_with_json_schema():
    model, seen = make(PLAIN)
    no_args = {"type": "function", "function": {"name": "now", "parameters": {"type": "object", "properties": {}}}}
    await run(model, USER, [READ_TOOL, no_args])
    declarations = sent(seen[0])["tools"][0]["functionDeclarations"]
    assert declarations[0] == {
        "name": "read_file", "description": "讀檔",
        "parametersJsonSchema": {"type": "object", "properties": {"path": {"type": "string"}},
                                 "required": ["path"], "additionalProperties": False}}
    assert "parameters" not in declarations[0]
    assert declarations[1] == {"name": "now", "description": "now"}      # 空的參數物件不送；description 不可空


@pytest.mark.asyncio
async def test_no_tools_means_no_tools_key_and_no_system_means_no_instruction():
    model, seen = make(PLAIN)
    await run(model, USER)
    body = sent(seen[0])
    assert "tools" not in body and "systemInstruction" not in body


@pytest.mark.asyncio
async def test_model_name_prefix_and_default_model():
    model, seen = make(PLAIN, model="models/gemini-3.8-flash")
    await run(model, USER)
    assert seen[0].url.path == "/v1beta/models/gemini-3.8-flash:streamGenerateContent"
    default, seen2 = make(PLAIN, model="")
    await run(default, USER)
    assert seen2[0].url.path.endswith("/models/gemini-4-hydrogen:streamGenerateContent")


@pytest.mark.asyncio
async def test_custom_base_url_is_used():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=PLAIN)

    model = GeminiModel(base_url="http://proxy.local/v1beta/", api_key="k", model="gemini-4-hydrogen",
                        transport=httpx.MockTransport(handler))
    await run(model, USER)
    assert str(seen[0].url) == "http://proxy.local/v1beta/models/gemini-4-hydrogen:streamGenerateContent?alt=sse"


# --- 取樣參數 -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_sampling_maps_to_generation_config_for_older_models():
    model, seen = make(PLAIN, model="gemini-3.1-pro-preview")
    sampling = Sampling(temperature=0.2, top_p=0.9, top_k=40, min_p=0.05, presence_penalty=0.3,
                        repetition_penalty=1.1, max_tokens=256, seed=3)
    await run(model, USER, sampling=sampling)
    config = sent(seen[0])["generationConfig"]
    assert config == {"temperature": 0.2, "topP": 0.9, "topK": 40, "presencePenalty": 0.3,
                      "maxOutputTokens": 256, "seed": 3, "thinkingConfig": {"includeThoughts": True}}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["gemini-4-hydrogen", "gemini-4-carbon", "gemini-3.8-flash", "gemini-3.6-flash"])
async def test_models_that_ignore_sampling_do_not_get_temperature_top_p_top_k(name: str):
    model, seen = make(PLAIN, model=name)
    await run(model, USER, sampling=Sampling(temperature=0.0, top_p=0.9, top_k=40, seed=3))
    assert sent(seen[0])["generationConfig"] == {"seed": 3, "thinkingConfig": {"includeThoughts": True}}


@pytest.mark.asyncio
async def test_default_temperature_zero_is_still_sent_to_models_that_use_it():
    model, seen = make(PLAIN, model="gemini-3.5-flash-lite", temperature=0.0)
    await run(model, USER)
    assert sent(seen[0])["generationConfig"]["temperature"] == 0.0


@pytest.mark.asyncio
async def test_extra_body_merges_into_generation_config_instead_of_replacing_it():
    model, seen = make(PLAIN)
    extra = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "low"}},
             "safetySettings": [{"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"}]}
    await run(model, USER, sampling=Sampling(max_tokens=99, extra_body=extra))
    body = sent(seen[0])
    assert body["generationConfig"] == {"maxOutputTokens": 99,
                                        "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "low"}}
    assert body["safetySettings"][0]["threshold"] == "BLOCK_NONE"


@pytest.mark.asyncio
async def test_extra_body_none_removes_the_default_thought_summary_request():
    model, seen = make(PLAIN)
    extra = {"generationConfig": {"thinkingConfig": {"includeThoughts": None, "thinkingBudget": 0}}}
    await run(model, USER, sampling=Sampling(extra_body=extra))
    assert sent(seen[0])["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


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


@pytest.mark.asyncio
async def test_bad_arguments_and_empty_text_do_not_break_the_request():
    model, seen = make(PLAIN, model="gemini-2.5-flash")
    broken = {"id": "x", "type": "function", "function": {"name": "read_file", "arguments": "{not json"}}
    messages = [{"role": "user", "content": "  "}, {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                {"role": "assistant", "content": "", "tool_calls": [broken]},
                {"role": "tool", "tool_call_id": "x", "content": ""}, {"role": "assistant", "content": None}]
    await run(model, messages)
    contents = sent(seen[0])["contents"]
    assert contents == [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {}, "id": "x"}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "id": "x",
                                                         "response": {"result": ""}}}]}]


@pytest.mark.asyncio
async def test_generated_ids_are_not_sent_back_and_orphan_tool_results_become_text():
    model, seen = make(PLAIN)
    gid = f"{GENERATED_ID_PREFIX}abc123"
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [call(gid, "read_file", {"path": "a"}, sig_extra())]},
        {"role": "tool", "tool_call_id": gid, "content": "ok"},
        {"role": "tool", "tool_call_id": "ghost", "content": "留下來的結果"},
    ]
    await run(model, messages)
    contents = sent(seen[0])["contents"]
    assert contents[1]["parts"] == [{"functionCall": {"name": "read_file", "args": {"path": "a"}},
                                     "thoughtSignature": SIG}]
    assert contents[2]["parts"] == [
        {"functionResponse": {"name": "read_file", "response": {"result": "ok"}}},
        {"text": "[工具 ghost 的結果]\n留下來的結果"}]


@pytest.mark.asyncio
async def test_data_url_images_become_inline_data():
    model, seen = make(PLAIN)
    content = [{"type": "text", "text": "這張圖"},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
               {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}]
    await run(model, [{"role": "user", "content": content}])
    assert sent(seen[0])["contents"][0]["parts"] == [
        {"text": "這張圖"}, {"inlineData": {"mimeType": "image/png", "data": "QUJD"}},
        {"text": "[圖片：https://example.com/x.png]"}]


# --- thought signature --------------------------------------------------------

@pytest.mark.asyncio
async def test_dummy_signature_goes_on_the_first_unsigned_call_of_the_current_turn_only():
    model, seen = make(PLAIN)
    messages = [
        {"role": "user", "content": "舊問題"},
        {"role": "assistant", "content": None, "tool_calls": [call("old", "read_file", {"path": "o"})]},
        {"role": "tool", "tool_call_id": "old", "content": "o"},
        {"role": "user", "content": "新問題"},
        {"role": "assistant", "content": None, "tool_calls": [call("n1", "read_file", {"path": "1"}),
                                                              call("n2", "read_file", {"path": "2"})]},
        {"role": "tool", "tool_call_id": "n1", "content": "1"},
        {"role": "tool", "tool_call_id": "n2", "content": "2"},
        {"role": "assistant", "content": None, "tool_calls": [call("n3", "read_file", {"path": "3"}, sig_extra())]},
        {"role": "tool", "tool_call_id": "n3", "content": "3"},
    ]
    await run(model, messages)
    model_turns = [c for c in sent(seen[0])["contents"] if c["role"] == "model"]
    signatures = [[p.get("thoughtSignature") for p in turn["parts"]] for turn in model_turns]
    assert signatures == [[None], [DUMMY_THOUGHT_SIGNATURE, None], [SIG]]


@pytest.mark.asyncio
async def test_no_dummy_signature_for_models_that_do_not_validate_signatures():
    model, seen = make(PLAIN, model="gemini-2.5-flash")
    messages = [{"role": "user", "content": "x"},
                {"role": "assistant", "content": None, "tool_calls": [call("a", "read_file", {"path": "p"})]},
                {"role": "tool", "tool_call_id": "a", "content": "r"}]
    await run(model, messages)
    assert "thoughtSignature" not in json.dumps(sent(seen[0]))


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
async def test_streamed_text_and_thought_summary():
    body = sse(
        parts_chunk({"text": "先想一下", "thought": True}),
        parts_chunk({"text": "你"}),
        parts_chunk({"text": "好"}, {"text": ""}),
        parts_chunk({"text": "！"}, finish="STOP",
                    usage={"promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 13}))
    model, _ = make(body)
    events = await run(model, USER)
    assert [type(e).__name__ for e in events] == ["ThinkingDelta", "TextDelta", "TextDelta", "TextDelta", "Usage"]
    assert events[0] == ThinkingDelta(text="先想一下")
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "你好！"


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


@pytest.mark.asyncio
async def test_tool_call_indexes_keep_counting_across_chunks():
    body = sse(
        parts_chunk({"functionCall": {"id": "a", "name": "read_file", "args": {"path": "1"}}}),
        parts_chunk({"functionCall": {"id": "b", "name": "read_file"}}, finish="STOP"))
    model, _ = make(body)
    events = await run(model, USER, [READ_TOOL])
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    deltas = [e for e in events if isinstance(e, ToolCallArgsDelta)]
    assert [s.index for s in starts] == [0, 1]
    assert deltas[1].text == "{}"                      # 沒有 args 也要是合法 JSON 物件


@pytest.mark.asyncio
async def test_usage_numbers_include_thoughts_and_cached_tokens():
    early = {"promptTokenCount": 100, "candidatesTokenCount": 1, "totalTokenCount": 101}
    final = {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 20,
             "thoughtsTokenCount": 15, "totalTokenCount": 135}
    model, _ = make(sse(parts_chunk({"text": "a"}, usage=early), parts_chunk({"text": "b"}, finish="STOP",
                                                                            usage=final)))
    events = await run(model, USER)
    usages = [e for e in events if isinstance(e, Usage)]
    assert usages == [Usage(prompt_tokens=100, completion_tokens=35, total_tokens=135, cached_tokens=40)]
    assert isinstance(events[-1], Usage)


@pytest.mark.asyncio
async def test_usage_without_total_is_summed():
    model, _ = make(sse(parts_chunk({"text": "a"}, finish="STOP",
                                      usage={"promptTokenCount": 7, "candidatesTokenCount": 2})))
    (usage,) = [e for e in await run(model, USER) if isinstance(e, Usage)]
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.cached_tokens) == (7, 2, 9, 0)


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
async def test_safety_finish_reason_after_partial_text_raises():
    body = sse(parts_chunk({"text": "開頭"}),
                 {"candidates": [{"finishReason": "SAFETY", "finishMessage": "blocked by policy"}]})
    model, _ = make(body)
    events: list[Event] = []
    with pytest.raises(ModelHTTPError) as caught:
        async for e in model.stream(USER, []):
            events.append(e)
    assert "SAFETY" in str(caught.value) and "安全過濾" in str(caught.value) and "blocked by policy" in str(caught.value)
    assert events == [TextDelta(text="開頭")]            # 已經送出的文字不收回


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["MALFORMED_FUNCTION_CALL", "MISSING_THOUGHT_SIGNATURE", "RECITATION", "OTHER"])
async def test_other_abnormal_finish_reasons_raise(reason: str):
    model, _ = make(sse({"candidates": [{"finishReason": reason}]}))
    with pytest.raises(ModelHTTPError, match=reason):
        await run(model, USER)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["MAX_TOKENS", "CONTINUATION"])
async def test_truncated_output_is_a_notice_not_an_error(reason: str):
    model, _ = make(sse(parts_chunk({"text": "半截"}, finish=reason)))
    events = await run(model, USER)
    assert events[0] == TextDelta(text="半截")
    assert isinstance(events[-1], Notice) and reason in events[-1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["MAX_TOKENS", "CONTINUATION"])
async def test_truncated_output_also_ends_the_stream_with_a_max_tokens_finish_reason(reason: str):
    model, _ = make(sse(parts_chunk({"text": "半截"}, finish=reason)))
    events = await run(model, USER)
    assert [e.finish_reason for e in events if isinstance(e, StreamDone)] == ["max_tokens"]
    model, _ = make(sse(parts_chunk({"text": "完整"}, finish="STOP")))
    assert not [e for e in await run(model, USER) if isinstance(e, StreamDone)]


@pytest.mark.asyncio
async def test_an_error_object_inside_the_stream_raises_without_leaking_the_key():
    body = sse({"error": {"code": 503, "message": "overloaded, key=test-key", "status": "UNAVAILABLE"}})
    model, _ = make(body)
    with pytest.raises(ModelHTTPError) as caught:
        await run(model, USER)
    assert "overloaded" in str(caught.value) and "test-key" not in str(caught.value)


@pytest.mark.asyncio
async def test_http_400_reports_the_api_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                   "message": "Function call is missing a thought_signature"}})

    model = GeminiModel(base_url="", api_key="k", model="gemini-4-hydrogen", transport=httpx.MockTransport(handler))
    with pytest.raises(ModelHTTPError) as caught:
        await run(model, USER)
    assert caught.value.status_code == 400 and "thought_signature" in str(caught.value)


# --- 登錄、金鑰與視窗 ---------------------------------------------------------

def test_registry_and_key_environment_variables(monkeypatch: pytest.MonkeyPatch):
    assert PROVIDERS["gemini"] is GeminiModel
    assert isinstance(make_model("gemini", base_url="", api_key="k"), GeminiModel)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert provider_key_from_env("gemini") == ""
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    assert provider_key_from_env("gemini") == "google-key"
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    assert provider_key_from_env("gemini") == "gemini-key"


@pytest.mark.asyncio
async def test_probe_uses_the_known_window_and_sends_nothing():
    model, seen = make(PLAIN)
    info = await model.probe_engine()
    assert info.healthy and info.context_tokens == 1_048_576 and info.models == ("gemini-4-hydrogen",)
    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["gemma-3-27b-it", "gemini-2.0-flash", "gemini-1.5-pro"])
async def test_thinking_config_is_only_sent_to_models_that_think(name: str):
    model, seen = make(PLAIN, model=name)
    await run(model, USER, sampling=Sampling(max_tokens=10))
    assert "thinkingConfig" not in sent(seen[0])["generationConfig"]
    with_override, seen2 = make(PLAIN, model=name)
    await run(with_override, USER, sampling=Sampling(extra_body={"generationConfig": {"thinkingConfig": {"x": 1}}}))
    assert sent(seen2[0])["generationConfig"]["thinkingConfig"] == {"x": 1}      # 使用者仍然可以自己加


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["gemini-2.5-flash", "gemini-3.1-pro-preview", "gemini-flash-latest"])
async def test_thinking_config_is_sent_to_thinking_models(name: str):
    model, seen = make(PLAIN, model=name)
    await run(model, USER)
    assert sent(seen[0])["generationConfig"]["thinkingConfig"] == {"includeThoughts": True}


@pytest.mark.asyncio
async def test_none_inside_a_new_extra_body_object_is_not_sent():
    model, seen = make(PLAIN)
    extra = {"labels": {"keep": "yes", "drop": None}, "safetySettings": [{"category": "x", "threshold": None}]}
    await run(model, USER, sampling=Sampling(extra_body=extra))
    body = sent(seen[0])
    assert body["labels"] == {"keep": "yes"} and body["safetySettings"] == [{"category": "x"}]


@pytest.mark.asyncio
async def test_an_image_without_a_url_is_dropped_and_empty_history_is_a_clear_error():
    model, seen = make(PLAIN)
    content = [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": None}}]
    await run(model, [{"role": "user", "content": content}])
    assert sent(seen[0])["contents"][0]["parts"] == [{"text": "hi"}]
    with pytest.raises(ModelHTTPError, match="沒有可以送給 Gemini 的內容"):
        await run(model, [{"role": "user", "content": " "}])
    assert len(seen) == 1                                 # 空的請求不送出去


@pytest.mark.asyncio
async def test_block_reason_after_some_text_still_raises_and_keeps_the_text():
    body = sse(parts_chunk({"text": "前半"}),
               {"promptFeedback": {"blockReason": "OTHER"}, "usageMetadata": {"promptTokenCount": 5}})
    model, _ = make(body)
    events: list[Event] = []
    with pytest.raises(ModelHTTPError, match="blockReason=OTHER"):
        async for e in model.stream(USER, []):
            events.append(e)
    assert events[0] == TextDelta(text="前半") and isinstance(events[-1], Usage)


@pytest.mark.asyncio
async def test_a_stream_with_no_candidates_ends_quietly():
    model, _ = make(sse({"usageMetadata": {"promptTokenCount": 3, "totalTokenCount": 3}}, {"candidates": []}))
    assert await run(model, USER) == [Usage(prompt_tokens=3, completion_tokens=0, total_tokens=3, cached_tokens=0)]


def test_window_and_default_model():
    model = GeminiModel(base_url="", api_key="k")
    assert model.default_model == "gemini-4-hydrogen" and model.name == "gemini-4-hydrogen"
    assert model.window_for("gemini-4-carbon") == 1_048_576
    assert model.window_for("models/gemini-3.8-flash") == 1_048_576
    assert model.window_for("gemma-3-27b-it") == 128_000
    assert model.request_timeout.read == 1200.0
    assert GeminiModel(base_url="", api_key="k", timeout_s=30).request_timeout.read == 30.0
