"""Behavior-pinning tests for OpenAIModel._read stream parsing contract."""

from __future__ import annotations

import json

import httpx
import pytest

from penna.model.client import REPETITION_ABORT, ModelHTTPError, OpenAIModel
from penna.model.repetition import RepetitionConfig
from penna.utils.events import (
    Notice,
    StreamDone,
    TextDelta,
    ThinkingDelta,
    ToolCallArgsDelta,
    ToolCallStart,
    Usage,
)


def _sse_response(chunks: list[dict | str]) -> httpx.Response:
    lines: list[str] = []
    for item in chunks:
        if isinstance(item, str):
            lines.append(f"data: {item}\n\n")
        else:
            lines.append(f"data: {json.dumps(item)}\n\n")
    body = "".join(lines).encode("utf-8")
    return httpx.Response(200, content=body, request=httpx.Request("POST", "http://127.0.0.1:8000/v1/chat/completions"))


@pytest.mark.asyncio
async def test_read_emits_usage_before_think_flush_and_inline_tool_calls():
    model = OpenAIModel(base_url="http://127.0.0.1:8000/v1", api_key="sk-test", model="m")
    resp = _sse_response([
        {"choices": [{"delta": {"content": "<think>plan</think>hi <tool_call>{\"name\":\"Read\",\"arguments\":{\"path\":\"a.py\"}}</tool_call>"}}]},
        {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, "timings": {"cache_n": 4}},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    ])
    events = [ev async for ev in model._read(resp)]
    assert any(isinstance(e, ThinkingDelta) and e.text == "plan" for e in events)
    usage_idx = next(i for i, e in enumerate(events) if isinstance(e, Usage))
    tc_start_idx = next(i for i, e in enumerate(events) if isinstance(e, ToolCallStart))
    tc_args_idx = next(i for i, e in enumerate(events) if isinstance(e, ToolCallArgsDelta))
    done_idx = next(i for i, e in enumerate(events) if isinstance(e, StreamDone))

    assert events[usage_idx].cached_tokens == 4
    assert usage_idx < tc_start_idx < tc_args_idx < done_idx
    assert events[tc_start_idx].name == "Read"
    assert json.loads(events[tc_args_idx].text) == {"path": "a.py"}
    assert events[done_idx].finish_reason == "stop"


@pytest.mark.asyncio
async def test_read_structured_tool_call_deltas_and_extra_content():
    model = OpenAIModel(base_url="http://127.0.0.1:8000/v1", api_key="sk-test", model="m")
    resp = _sse_response([
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "Bash", "arguments": "{\"cmd\":"}, "extra_content": {"sig": "x"}},
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "\"ls\"}"}},
        ]}, "finish_reason": "tool_calls"}]},
        "[DONE]",
    ])
    events = [ev async for ev in model._read(resp)]
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    deltas = [e for e in events if isinstance(e, ToolCallArgsDelta)]
    assert len(starts) == 1
    assert starts[0].id == "call_1"
    assert starts[0].name == "Bash"
    assert starts[0].extra_content == {"sig": "x"}
    assert "".join(d.text for d in deltas) == '{"cmd":"ls"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_chunk", [
    {"choices": "not-a-list"},
    {"choices": ["not-a-dict"]},
    {"choices": [{"delta": "not-a-dict"}]},
    {"choices": [{"delta": {"tool_calls": "not-a-list"}}]},
    {"choices": [{"delta": {"tool_calls": ["not-a-dict"]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": -1, "function": {}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": 123, "function": {}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": "bad"}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": 1}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 1}}]}}]},
])
async def test_read_rejects_malformed_sse_deltas(bad_chunk: dict):
    model = OpenAIModel(base_url="http://127.0.0.1:8000/v1", api_key="sk-test", model="m")
    resp = _sse_response([bad_chunk, "[DONE]"])
    with pytest.raises(ModelHTTPError) as exc_info:
        _ = [ev async for ev in model._read(resp)]
    assert exc_info.value.status_code == 0


@pytest.mark.asyncio
async def test_read_repetition_abort_emits_notice_and_done():
    cfg = RepetitionConfig(max_channel_chars=20)
    model = OpenAIModel(base_url="http://127.0.0.1:8000/v1", api_key="sk-test", model="m", repetition_config=cfg)
    resp = _sse_response([
        {"choices": [{"delta": {"content": "a" * 30}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    ])
    events = [ev async for ev in model._read(resp)]
    notices = [e for e in events if isinstance(e, Notice)]
    dones = [e for e in events if isinstance(e, StreamDone)]
    assert len(notices) == 1
    assert "長度超過上限" in notices[0].text
    assert len(dones) == 1
    assert dones[0].finish_reason == REPETITION_ABORT
    assert dones[0].alert is not None
