"""Regression tests for trace-forensics fixes:
1. Sanitize malformed/truncated tool_call JSON arguments in Session.model_messages()
   without mutating self.messages or re-serializing valid JSON.
2. Capture and emit StreamDone(finish_reason=...) in OpenAIModel._read() so
   trace_stream records model_call.finish.
"""

from __future__ import annotations

import copy
import json

import pytest

from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.runtime import events as ev
from penna.runtime.trace import trace_stream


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


