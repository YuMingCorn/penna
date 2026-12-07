"""Regression tests for trace-forensics fixes:
1. Sanitize malformed/truncated tool_call JSON arguments in Session.model_messages()
   without mutating self.messages or re-serializing valid JSON.
2. Capture and emit StreamDone(finish_reason=...) in OpenAIModel._read() so
   trace_stream records model_call.finish.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from penna.context.session import Session, safe_tool_arguments
from penna.model.client import REPETITION_ABORT, OpenAIModel
from penna.model.repetition import RepetitionConfig
from penna.runtime import events as ev
from penna.runtime.trace import Trace, trace_stream


def _sse_response(chunks: list[dict[str, Any]]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))


def _openai_model(chunks: list[dict[str, Any]], *, repetition_config: RepetitionConfig | None = None) -> OpenAIModel:
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(chunks)

    return OpenAIModel(
        base_url="http://127.0.0.1:9/v1",
        api_key="local",
        model="fake-local",
        repetition_config=repetition_config,
        transport=httpx.MockTransport(handler),
    )


def _trace_rows(trace: Trace) -> list[dict[str, Any]]:
    path = trace.root / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("raw", [None, "", "   ", "\n\t  "])
def test_safe_tool_arguments_empty_or_none_returns_empty_object(raw: Any) -> None:
    assert safe_tool_arguments(raw) == "{}"


def test_safe_tool_arguments_preserves_valid_json_object_verbatim() -> None:
    raw = '  { "z" : 1,  "a" : [ 2, 3 ], "note": "中文" }  '
    assert safe_tool_arguments(raw) == raw


@pytest.mark.parametrize("raw", [
    '{"file_path": "src/app.py',
    '{"cmd": "echo hi",',
    "not json at all",
    "[1, 2, 3]",
    "42",
    '"just a string"',
    "null",
    "true",
])
def test_safe_tool_arguments_wraps_invalid_or_non_dict_json_strings(raw: str) -> None:
    sanitized = safe_tool_arguments(raw)
    parsed = json.loads(sanitized)
    assert isinstance(parsed, dict)
    assert parsed == {"_raw": raw}


@pytest.mark.parametrize("raw", [123, ["a", "b"], {"already": "dict"}])
def test_safe_tool_arguments_wraps_non_string_values(raw: Any) -> None:
    sanitized = safe_tool_arguments(raw)
    parsed = json.loads(sanitized)
    assert isinstance(parsed, dict)
    assert parsed == {"_raw": str(raw)}


def test_model_messages_sanitizes_truncated_arguments_in_memory_without_mutating_session(tmp_path) -> None:
    truncated = '{"file_path": "README.md", "content": "unterminated'
    valid_raw = '  { "b" : 2, "a" : 1 }  '
    session = Session.create(tmp_path, persist=False)
    assistant_msg = {
        "role": "assistant",
        "content": None,
        "_thinking": "internal note",
        "tool_calls": [
            {"id": "call_valid", "type": "function", "function": {"name": "Read", "arguments": valid_raw}},
            {"id": "call_broken", "type": "function", "function": {"name": "Write", "arguments": truncated}},
            {"id": "call_empty", "type": "function", "function": {"name": "Glob", "arguments": "  "}},
            {"id": "call_missing", "type": "function", "function": {"name": "Bash"}},
        ],
    }
    session.append({"role": "user", "content": "do it"})
    session.append(assistant_msg)
    session.append({"role": "tool", "tool_call_id": "call_valid", "content": "ok"})
    session.append({"role": "tool", "tool_call_id": "call_broken", "content": "parse error"})
    session.append({"role": "tool", "tool_call_id": "call_empty", "content": "ok"})
    session.append({"role": "tool", "tool_call_id": "call_missing", "content": "ok"})

    snapshot = copy.deepcopy(session.messages)
    model_msgs = session.model_messages()

    # Original session.messages must not be mutated in place.
    assert session.messages == snapshot
    assert session.messages[1]["tool_calls"][1]["function"]["arguments"] == truncated
    assert "arguments" not in session.messages[1]["tool_calls"][3]["function"]

    out_calls = model_msgs[1]["tool_calls"]
    # Valid JSON object arguments preserved byte-for-byte unchanged.
    assert out_calls[0]["function"]["arguments"] == valid_raw
    # Truncated JSON becomes a valid JSON object wrapping the raw text.
    assert json.loads(out_calls[1]["function"]["arguments"]) == {"_raw": truncated}
    # Whitespace and missing arguments become "{}".
    assert out_calls[2]["function"]["arguments"] == "{}"
    assert out_calls[3]["function"]["arguments"] == "{}"
    # Private keys are still stripped.
    assert "_thinking" not in model_msgs[1]


def test_model_messages_sanitizes_truncated_arguments_after_session_load(tmp_path) -> None:
    truncated = '{"command": "pytest -q'
    valid_raw = '{  "pattern": "*.py"  }'
    session = Session.create(tmp_path, persist=True)
    session.append({"role": "user", "content": "run tests"})
    session.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "Glob", "arguments": valid_raw}},
            {"id": "call_2", "type": "function", "function": {"name": "Bash", "arguments": truncated}},
        ],
    })
    session.append({"role": "tool", "tool_call_id": "call_1", "content": "a.py"})
    session.append({"role": "tool", "tool_call_id": "call_2", "content": "invalid json"})
    session.record(ev.Done(final_text="done", stop_reason="end_turn", turns=1))

    loaded = Session.load(tmp_path, session.id)
    snapshot = copy.deepcopy(loaded.messages)
    model_msgs = loaded.model_messages()

    assert loaded.messages == snapshot
    assert loaded.messages[1]["tool_calls"][1]["function"]["arguments"] == truncated

    calls = model_msgs[1]["tool_calls"]
    assert calls[0]["function"]["arguments"] == valid_raw
    assert json.loads(calls[1]["function"]["arguments"]) == {"_raw": truncated}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,chunks", [
    (
        "stop",
        [
            {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
        ],
    ),
    (
        "tool_calls",
        [
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.py"}'}}
            ]}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 15, "completion_tokens": 8, "total_tokens": 23}},
        ],
    ),
    (
        "length",
        [
            {"choices": [{"index": 0, "delta": {"content": "partial output cut off"}, "finish_reason": "length"}]},
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 100, "total_tokens": 120}},
        ],
    ),
])
async def test_openai_model_emits_stream_done_and_trace_records_finish_reason(
    tmp_path, reason: str, chunks: list[dict[str, Any]]
) -> None:
    model = _openai_model(chunks)
    session = Session.create(tmp_path, persist=True, traces_root=tmp_path / "traces")
    trace = session.trace
    assert trace is not None

    messages = [{"role": "user", "content": "hi"}]
    events = [
        e async for e in trace_stream(
            trace,
            model.stream(messages, []),
            agent="lead",
            role="turn",
            model=model,
            messages=messages,
            tools=[],
            full_request=False,
        )
    ]

    done_events = [e for e in events if isinstance(e, ev.StreamDone)]
    assert len(done_events) == 1
    assert done_events[0].finish_reason == reason
    assert done_events[0].alert is None
    assert events[-1] is done_events[0]

    model_calls = [row for row in _trace_rows(trace) if row.get("type") == "model_call"]
    assert len(model_calls) == 1
    assert model_calls[0]["finish"] == reason


@pytest.mark.asyncio
async def test_stream_done_emitted_after_usage_splitter_flush_and_inline_tool_calls() -> None:
    # Trailing partial tag stays buffered in ThinkSplitter until flush(),
    # and inline <tool_call> is emitted after flush().
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": '<tool_call>{"name": "Read", "arguments": {"file_path": "a.py"}}</tool_call><th'}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11}},
    ]
    model = _openai_model(chunks)
    events = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]

    assert isinstance(events[-1], ev.StreamDone)
    assert events[-1].finish_reason == "stop"
    usage_idx = next(i for i, e in enumerate(events) if isinstance(e, ev.Usage))
    tool_idx = next(i for i, e in enumerate(events) if isinstance(e, ev.ToolCallStart))
    done_idx = len(events) - 1
    assert usage_idx < tool_idx < done_idx


@pytest.mark.asyncio
async def test_repetition_abort_does_not_emit_duplicate_stream_done() -> None:
    phrase = "I keep repeating the exact same phrase over and over. "
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": phrase}, "finish_reason": None}]}
        for _ in range(25)
    ] + [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
    model = _openai_model(chunks)
    events = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]

    done_events = [e for e in events if isinstance(e, ev.StreamDone)]
    assert len(done_events) == 1
    assert done_events[0].finish_reason == REPETITION_ABORT
    assert done_events[0].alert is not None
