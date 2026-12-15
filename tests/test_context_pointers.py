"""Behavioral tests for unified Context Pointers across spill, clear, summary, and hard-truncation."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from penna.context.compact import (
    CompactionConfig,
    estimate_tokens,
    is_cleared,
    progressive_hard_truncate,
    shrink_for_summary,
    summary_message,
)
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.base import Tool, ToolOutput, obj
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text


@pytest.mark.asyncio
async def test_duplicate_tool_call_ids_resolve_to_distinct_retrievable_pointers(tmp_path: Path):
    payloads = ["FIRST_OUTPUT_" + ("x" * 10_000), "SECOND_OUTPUT_" + ("y" * 10_000), "THIRD_OUTPUT_" + ("z" * 10_000)]
    idx = 0

    async def dump(args, ctx):
        nonlocal idx
        out = payloads[idx]
        idx += 1
        return ToolOutput(out, False)

    # Local models frequently reuse tool_call_id="call_0" across turns
    model = FakeModel(
        call("Dump", {"n": 1}, "call_0"),
        call("Dump", {"n": 2}, "call_0"),
        call("Dump", {"n": 3}, "call_0"),
        text("done"),
    )
    session = Session.create(tmp_path)
    agent = make_agent(
        tmp_path,
        model,
        session=session,
        compaction=CompactionConfig(clear_at=400, summarize_at=10**9, keep_tool_results=1),
        tools=[Tool("Dump", "dump", obj({"n": {"type": "integer"}}), dump, read_only=True, auto_allow=True)],
    )
    _ = [e async for e in query("collect", agent)]

    cleared = [m["content"] for m in model.requests[-1] if m.get("role") == "tool" and is_cleared(m["content"])]
    assert len(cleared) == 2
    paths = [re.search(r'path="([^"]+)"', c).group(1) for c in cleared]
    assert len(set(paths)) == 2
    contents = [Path(tmp_path / p).read_text(encoding="utf-8") for p in paths]
    assert contents[0].startswith("FIRST_OUTPUT_")
    assert contents[1].startswith("SECOND_OUTPUT_")


def test_progressive_hard_truncate_keeps_pointers_on_intermediate_stages_and_messages():
    header = summary_message("sum", "req")
    big_tool = "line\n" * 800
    big_msg = "assistant narrative " * 300
    msgs = [
        header,
        {"role": "assistant", "content": big_msg, "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "Bash", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "t1", "content": big_tool},
    ]
    truncated, count = progressive_hard_truncate(
        msgs,
        target_tokens=estimate_tokens([header]) + 450,
        path_for=lambda cid: ".penna/traces/r1/outputs/000001-Bash.txt",
        session_path=".penna/sessions/s1.jsonl",
    )
    assert count >= 1
    assert '<context-pointer path=".penna/traces/r1/outputs/000001-Bash.txt"' in truncated[2]["content"]
    if len(truncated[1]["content"]) < len(big_msg):
        assert '<context-pointer path=".penna/sessions/s1.jsonl"' in truncated[1]["content"]


def test_shrink_for_summary_attaches_session_pointer_when_omitting_old_messages():
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + ("word " * 200)} for i in range(12)]
    shrunk = shrink_for_summary(msgs, max_tokens=400, session_path=".penna/sessions/s1.jsonl")
    assert '<context-pointer path=".penna/sessions/s1.jsonl" kind="conversation_history"' in shrunk[0]["content"]
