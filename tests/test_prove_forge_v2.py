"""Executable invariant proofs for Forge v2 (Pass 2: prove).

Covers:
1. StreamingToolExecutor + TurnRunner concurrency invariants (TLC-verified):
   - NoConcurrentWithWrite & NoDuplicateExecution under late ToolCallArgsDelta
     (both trailing-whitespace and corrupting-suffix cases).
   - NoConcurrentWithWrite under StreamRestart while a thread-backed read-only
     tool is actively executing.
2. Bounded exhaustive heredoc security matrix across command heads, heredoc forms,
   and all 6 permission modes.
3. Bounded exhaustive Session.model_messages() tool-argument sanitization.
4. Bounded exhaustive clear_old_tool_outputs() token monotonicity, unread preservation,
   protected-tool preservation, and idempotence.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import KEPT_TOOLS, clear_old_tool_outputs, estimate_tokens
from penna.context.session import Session
from penna.permission.engine import MODES, deny_ask_match_views
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import default_tools
from penna.tools.base import Tool, _async, obj

from .agent_factory import make_agent, scoped_engine
from .fake import text


# ---- 1 & 2. Async concurrency replay proofs (TLC-verified fixes) --------------------------------


def _make_probe_tools(
    loop: asyncio.AbstractEventLoop,
    read_started: asyncio.Event,
    *,
    read_delay_s: float = 0.08,
) -> tuple[Tool, Tool, dict[str, Any]]:
    lock = threading.Lock()
    state: dict[str, Any] = {
        "active_reads": 0,
        "active_writes": 0,
        "overlap": False,
        "read_exec_count": 0,
        "write_exec_count": 0,
        "timeline": [],
    }

    def slow_read_sync(args: dict[str, Any], ctx: Any) -> str:
        with lock:
            state["read_exec_count"] += 1
            state["active_reads"] += 1
            if state["active_writes"] > 0:
                state["overlap"] = True
            state["timeline"].append("read_start")
        loop.call_soon_threadsafe(read_started.set)
        try:
            time.sleep(read_delay_s)
            return f"read:{args.get('path', '')}"
        finally:
            with lock:
                if state["active_writes"] > 0:
                    state["overlap"] = True
                state["active_reads"] -= 1
                state["timeline"].append("read_end")

    async def slow_write(args: dict[str, Any], ctx: Any) -> str:
        with lock:
            state["write_exec_count"] += 1
            state["active_writes"] += 1
            if state["active_reads"] > 0:
                state["overlap"] = True
            state["timeline"].append("write_start")
        try:
            await asyncio.sleep(0.01)
            return f"wrote:{args.get('path', '')}"
        finally:
            with lock:
                if state["active_reads"] > 0:
                    state["overlap"] = True
                state["active_writes"] -= 1
                state["timeline"].append("write_end")

    read_tool = Tool(
        "SlowRead",
        "slow thread-backed read tool",
        obj({"path": {"type": "string"}}, ["path"]),
        _async(slow_read_sync),
        kind="read",
        read_only=True,
        auto_allow=True,
    )
    write_tool = Tool(
        "SlowWrite",
        "write tool",
        obj({"path": {"type": "string"}}, ["path"]),
        slow_write,
        kind="edit",
        read_only=False,
        auto_allow=True,
    )
    return read_tool, write_tool, state


@pytest.mark.asyncio
@pytest.mark.parametrize("late_suffix, expect_read_error", [
    ("   ", False),
    ("}{corrupt", True),
], ids=["trailing_whitespace", "corrupting_suffix"])
async def test_prove_late_args_delta_no_concurrent_with_write_and_no_duplicate_exec(
    tmp_path: Path, late_suffix: str, expect_read_error: bool,
):
    loop = asyncio.get_running_loop()
    read_started = asyncio.Event()
    read_tool, write_tool, state = _make_probe_tools(loop, read_started)

    class LateDeltaModel:
        name = "late-delta-fake"

        def __init__(self) -> None:
            self._turn = 0

        async def stream(self, messages, tools):
            self._turn += 1
            if self._turn == 1:
                yield ev.ToolCallStart(index=0, id="c0", name="SlowRead")
                yield ev.ToolCallArgsDelta(index=0, text='{"path": "a.txt"}')
                # Call 1 starts -> triggers maybe_launch(0) on SlowRead
                yield ev.ToolCallStart(index=1, id="c1", name="SlowWrite")
                async with asyncio.timeout(2.0):
                    await read_started.wait()
                # Late delta mutates call 0 raw_args while early thread is actively running
                yield ev.ToolCallArgsDelta(index=0, text=late_suffix)
                yield ev.ToolCallArgsDelta(index=1, text='{"path": "b.txt"}')
                yield ev.StreamDone(finish_reason="tool_calls")
            else:
                for item in text("done"):
                    yield item

    agent = make_agent(tmp_path, LateDeltaModel(), tools=[read_tool, write_tool], mode="bypassPermissions")
    events = [e async for e in query("go", agent)]
    results = {e.tool_call_id: e for e in events if isinstance(e, ev.ToolResult)}

    assert state["overlap"] is False, f"read overlapped with write: {state['timeline']}"
    assert state["read_exec_count"] <= 1, f"duplicate execution: {state['read_exec_count']}"
    assert state["read_exec_count"] == 1
    assert state["write_exec_count"] == 1
    assert state["timeline"].index("read_end") < state["timeline"].index("write_start"), state["timeline"]
    assert results["c0"].is_error is expect_read_error
    assert results["c1"].is_error is False and results["c1"].content == "wrote:b.txt"


@pytest.mark.asyncio
async def test_prove_stream_restart_settles_thread_backed_read_before_write(tmp_path: Path):
    loop = asyncio.get_running_loop()
    read_started = asyncio.Event()
    read_tool, write_tool, state = _make_probe_tools(loop, read_started)

    class StreamRestartModel:
        name = "stream-restart-fake"

        def __init__(self) -> None:
            self._turn = 0

        async def stream(self, messages, tools):
            self._turn += 1
            if self._turn == 1:
                yield ev.ToolCallStart(index=0, id="old0", name="SlowRead")
                yield ev.ToolCallArgsDelta(index=0, text='{"path": "a.txt"}')
                # Call 1 starts -> triggers maybe_launch(0) on thread-backed SlowRead
                yield ev.ToolCallStart(index=1, id="old1", name="SlowRead")
                async with asyncio.timeout(2.0):
                    await read_started.wait()
                # Mid-stream restart while SlowRead worker thread is still running
                yield ev.StreamRestart(attempt=1, node="backup", reason="mid-stream disconnect")
                yield ev.ToolCallStart(index=0, id="new0", name="SlowWrite")
                yield ev.ToolCallArgsDelta(index=0, text='{"path": "b.txt"}')
                yield ev.StreamDone(finish_reason="tool_calls")
            else:
                for item in text("done"):
                    yield item

    agent = make_agent(tmp_path, StreamRestartModel(), tools=[read_tool, write_tool], mode="bypassPermissions")
    events = [e async for e in query("go", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]

    assert state["overlap"] is False, f"abandoned read overlapped with write: {state['timeline']}"
    assert state["read_exec_count"] == 1
    assert state["write_exec_count"] == 1
    assert state["timeline"].index("read_end") < state["timeline"].index("write_start"), state["timeline"]
    assert len(results) == 1 and results[0].tool_call_id == "new0" and not results[0].is_error


# ---- 3. Bounded exhaustive heredoc security matrix ----------------------------------------------


HEREDOC_HEADS = ("python", "cat", "bash", "sh", "eval", "xargs", "env", "nice")
SHELL_OR_OPAQUE_HEADS = frozenset({"bash", "sh", "eval", "xargs"})
LAUNCHER_HEADS = frozenset({"env", "nice"})


def _heredoc_variants(head: str) -> dict[str, str]:
    return {
        "quoted_closed": f"{head} << 'EOF'\nrm -rf target\nEOF",
        "unquoted_closed": f"{head} << EOF\nrm -rf target\nEOF",
        "unterminated": f"{head} << 'EOF'\nrm -rf target",
        "trailing_pipe_bash": f"{head} << 'EOF' | bash\nrm -rf target\nEOF",
    }


def test_prove_heredoc_security_matrix(tmp_path: Path):
    bash = default_tools().get("Bash")
    assert bash is not None
    violations: list[tuple[str, str, str, str]] = []

    for head, form_name, mode in itertools.product(
        HEREDOC_HEADS,
        ("quoted_closed", "unquoted_closed", "unterminated", "trailing_pipe_bash"),
        MODES,
    ):
        cmd = _heredoc_variants(head)[form_name]
        views = deny_ask_match_views(cmd)
        verdict = scoped_engine(tmp_path, mode, deny=["Bash(rm:*)"]).check(bash, {"command": cmd}).verdict

        must_be_opaque = head in SHELL_OR_OPAQUE_HEADS or form_name in ("unterminated", "trailing_pipe_bash")
        if must_be_opaque and not views.opaque:
            violations.append((head, form_name, mode, "expected opaque=True"))

        must_deny = head in SHELL_OR_OPAQUE_HEADS or form_name in ("unquoted_closed", "unterminated", "trailing_pipe_bash")
        if must_deny and verdict != "deny":
            violations.append((head, form_name, mode, f"denied rm slipped through with verdict={verdict}"))

    # Launchers (env, nice) wrapping a shell with a quoted heredoc must also stay opaque and denied,
    # and any command head followed by a chained rm after a quoted heredoc header must be denied.
    for head, mode in itertools.product(HEREDOC_HEADS, MODES):
        chained = f"{head} << 'EOF' && rm -rf target\nhello\nEOF"
        verdict = scoped_engine(tmp_path, mode, deny=["Bash(rm:*)"]).check(bash, {"command": chained}).verdict
        if verdict != "deny":
            violations.append((head, "chained_rm", mode, f"chained rm slipped through with verdict={verdict}"))
    for launcher, shell, mode in itertools.product(LAUNCHER_HEADS, ("bash", "sh"), MODES):
        wrapped = f"{launcher} {shell} << 'EOF'\nrm -rf target\nEOF"
        views = deny_ask_match_views(wrapped)
        verdict = scoped_engine(tmp_path, mode, deny=["Bash(rm:*)"]).check(bash, {"command": wrapped}).verdict
        if not views.opaque:
            violations.append((f"{launcher} {shell}", "quoted_closed", mode, "launcher+shell heredoc not opaque"))
        if verdict != "deny":
            violations.append((f"{launcher} {shell}", "quoted_closed", mode, f"verdict={verdict}"))

    assert violations == []


# ---- 4. Bounded exhaustive Session.model_messages() argument sanitization -----------------------


MALFORMED_ARGUMENT_SHAPES: tuple[Any, ...] = (
    None,
    "",
    "   ",
    "\n\t",
    "{}",
    '{"a": 1}',
    '{"text": "中文"}',
    ' { "ok": true } ',
    "{",
    '{"a": 1',
    '{"a":',
    '{"a": "unterminated',
    "not json at all",
    "{'single': 'quoted'}",
    '{"trailing": 1,}',
    '{"a": 1} extra',
    '{"a": 1}{"b": 2}',
    "{" * 500 + "}" * 500,
    "[" * 500 + "]" * 500,
    "[]",
    "[1, 2, 3]",
    "123",
    "-0.5",
    "true",
    "false",
    "null",
    '"plain string"',
    '"{\\"nested\\": 1}"',
    123,
    True,
    False,
    [1, 2],
    {"already": "dict"},
    "\ud800",
    '{"surrogate": "\ud800"}',
    '{"sep": "a\u2028b\u2029c\u0085d"}',
)


def test_prove_session_model_messages_always_valid_json_dicts(tmp_path: Path):
    session = Session(tmp_path / "sanitize.jsonl", persist=False)
    for idx, raw in enumerate(MALFORMED_ARGUMENT_SHAPES):
        session.messages.append({
            "role": "assistant",
            "content": None,
            "_thinking": "hidden",
            "tool_calls": [{
                "id": f"call_{idx}",
                "type": "function",
                "function": {"name": "Read", "arguments": raw},
            }],
        })
        session.messages.append({"role": "tool", "tool_call_id": f"call_{idx}", "content": "ok"})

    model_msgs = session.model_messages()
    assistant_msgs = [m for m in model_msgs if m.get("role") == "assistant"]
    assert len(assistant_msgs) == len(MALFORMED_ARGUMENT_SHAPES)

    for idx, (raw, msg) in enumerate(zip(MALFORMED_ARGUMENT_SHAPES, assistant_msgs)):
        assert "_thinking" not in msg
        args_str = msg["tool_calls"][0]["function"]["arguments"]
        assert isinstance(args_str, str), (idx, raw, type(args_str))
        parsed = json.loads(args_str)
        assert isinstance(parsed, dict), (idx, raw, args_str, type(parsed))


# ---- 5. Bounded exhaustive clear_old_tool_outputs() invariants ----------------------------------


COMPACT_TOOLS = ("Read", "Bash", "Edit", "Skill", "AskUser")
COMPACT_OUTPUTS = (
    "short ascii",
    "a" * 210,
    "1\t" + "x" * 215,
    "1\tfirst line\n2\t" + "y" * 600,
    "z" * 1500,
    "短中文輸出" * 15,
    "中" * 220,
    "\n".join(f"{n}\tvalue_{n} = {n * 2}" for n in range(1, 18)),
)


def _tool_args_for(name: str) -> str:
    if name == "Read":
        return json.dumps({"file_path": "src/example.py", "offset": 1, "limit": 20})
    if name == "Bash":
        return json.dumps({"command": "ls"})
    if name == "Edit":
        return json.dumps({"file_path": "src/example.py", "old_string": "a", "new_string": "b"})
    if name == "Skill":
        return json.dumps({"name": "demo"})
    return json.dumps({"questions": [{"question": "proceed?"}]})


def test_prove_clear_compaction_monotonic_and_preserves_unread_and_protected():
    path_fns = (
        None,
        lambda cid: f".penna/traces/20261207-161010-abcd1234/outputs/{cid}.txt",
    )

    for tool_pair, output, keep, path_fn, has_unread in itertools.product(
        itertools.product(COMPACT_TOOLS, repeat=2),
        COMPACT_OUTPUTS,
        (0, 1, 2, 3),
        path_fns,
        (False, True),
    ):
        t0, t1 = tool_pair
        msgs: list[dict[str, Any]] = [{"role": "user", "content": "work"}]
        # Older read-by-model turns
        for turn_i, tname in enumerate((t0, t1, t0)):
            cid = f"old_{turn_i}"
            msgs.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": cid,
                    "type": "function",
                    "function": {"name": tname, "arguments": _tool_args_for(tname)},
                }],
            })
            msgs.append({"role": "tool", "tool_call_id": cid, "content": output})
        msgs.append({"role": "assistant", "content": "acknowledged"})

        unread_ids: set[str] = set()
        if has_unread:
            unread_calls = []
            for u_i, uname in enumerate((t1, "Bash")):
                ucid = f"unread_{u_i}"
                unread_ids.add(ucid)
                unread_calls.append({
                    "id": ucid,
                    "type": "function",
                    "function": {"name": uname, "arguments": _tool_args_for(uname)},
                })
            msgs.append({"role": "assistant", "content": None, "tool_calls": unread_calls})
            for ucid in sorted(unread_ids):
                msgs.append({"role": "tool", "tool_call_id": ucid, "content": output})

        snapshot = copy.deepcopy(msgs)
        before_tokens = estimate_tokens(msgs)
        cleared = clear_old_tool_outputs(msgs, keep=keep, path_for=path_fn)
        after_tokens = estimate_tokens(msgs)

        # 1. Monotonicity: never increases token count; strictly decreases if anything cleared
        assert after_tokens <= before_tokens, (tool_pair, len(output), keep, before_tokens, after_tokens)
        if cleared:
            assert after_tokens < before_tokens, (tool_pair, len(output), keep, before_tokens, after_tokens)

        # Map each tool_call_id to its tool name
        id_to_name: dict[str, str] = {}
        for m in snapshot:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    id_to_name[tc["id"]] = tc["function"]["name"]

        for orig, cur in zip(snapshot, msgs):
            if orig.get("role") != "tool":
                assert cur == orig
                continue
            cid = orig["tool_call_id"]
            # 2. Protected tools are never mutated
            if id_to_name.get(cid) in KEPT_TOOLS:
                assert cur["content"] == orig["content"], (cid, id_to_name.get(cid), keep)
                assert cid not in cleared
            # 3. Unread results are never mutated when keep > 0
            if keep > 0 and cid in unread_ids:
                assert cur["content"] == orig["content"], (cid, keep)
                assert cid not in cleared

        # 4. Idempotence: a second clear pass changes nothing
        after_first = copy.deepcopy(msgs)
        second_cleared = clear_old_tool_outputs(msgs, keep=keep, path_for=path_fn)
        assert second_cleared == []
        assert msgs == after_first
