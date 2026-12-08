"""Property-based tests for recent bug-fix classes (Part A) and bounded/exhaustive
invariant checks INV-1 through INV-6/7 (Part B).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.context import memory as memory_mod
from penna.context.compact import (
    SUMMARY_PROMPT,
    CompactionConfig,
    clear_old_tool_outputs,
    estimate_text,
    estimate_tokens,
    is_cleared,
    kept_tail_note,
    select_recent_tail,
    summary_instruction,
)
from penna.context.memory import (
    INDEX_NAME,
    RECALL_MIN_CUT_CHARS,
    TEAM_DIR_NAME,
    MemoryHeader,
    MemoryLayout,
    render_selected_memories,
    sync_index,
)
from penna.context.session import INTERRUPTED
from penna.model.dialect import WindowFact
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.engine import MODE_ORDER, MODES, CheckScope, PermissionEngine
from penna.permission.rules import parse_rule
from penna.runtime import events as ev
from penna.runtime.executor import EventQueue, StreamingToolExecutor, ToolCallState
from penna.runtime.hooks import HookDispatcher
from penna.runtime.loop import (
    ModelFailed,
    NextTurn,
    RepetitionCut,
    Stop,
    ToolsRan,
    TurnRunner,
    _Tokens,
    _compact,
    _summary_on_main_prefix,
    main_request,
    query,
)
from penna.runtime.subagent import PARENT_MODE_WINS, child_permission_mode
from penna.task.store import STATUSES, TaskStore
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.tasks import task_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from penna.config import defaults
from penna.config.defaults import int_constant

RECALL_MAX_CHARS = int_constant("MEMORY_RECALL_MAX_CHARS")
SUMMARY_OUTPUT_BUDGET = int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET")


PROPS = settings(
    max_examples=60,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

ASYNC_PROPS = settings(
    max_examples=50,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------


class _WindowedModel(FakeModel):
    def __init__(self, *turns: list[ev.Event], window: int = 200_000) -> None:
        super().__init__(*turns)
        self.window = WindowFact(window, "setting", None, window) if window > 0 else None


async def _collect(gen) -> list[ev.Event]:
    return [e async for e in gen]


def _pairs_intact(messages: list[dict[str, Any]]) -> bool:
    pending: set[str] = set()
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            if pending:
                return False
            pending = {str(c.get("id") or "") for c in (m.get("tool_calls") or [])}
        elif role == "tool":
            cid = str(m.get("tool_call_id") or "")
            if cid not in pending:
                return False
            pending.discard(cid)
        elif pending:
            return False
    return not pending


# ===========================================================================
# Part A: 5 Recent Bug-Fix Property Classes (Hypothesis @given)
# ===========================================================================

# --- A1: memory.sync_index (commit 2bf0637) --------------------------------

_SAFE_STEMS = st.sampled_from([
    "alpha",
    "beta note",
    "plan (v2)",
    "user_prefs",
    "feedback-ci",
    "topic 1 (draft)",
    "topic#1",
    "a%20b",
    "備忘錄",
    "CaseFile",
])
_EXTENSIONS = st.sampled_from([".md", ".MD"])
_SUBDIRS = st.sampled_from(["", "sub", "team"])
_FILE_KINDS = st.sampled_from(["valid", "no_frontmatter", "broken_frontmatter", "empty", "non_utf8"])
_HANDWRITTEN_LINES = st.sampled_from([
    "# Project Memory",
    "## Manual Notes",
    "Keep these hand-written notes in order.",
    "- plain bullet without any link",
    "* asterisk bullet without any link",
    "- [external docs](https://example.com/guide.md)",
    "- [parent ref](../outside.md)",
    "- [absolute](/etc/hosts.md)",
    "See https://example.com/info for background.",
    "",
])
_DEAD_LINES = st.sampled_from([
    "- [deleted](gone_one.md) — old note",
    "* [removed](missing/two.md)",
    "- [vanished](deleted%20file.md#sec)",
    "- [old](<missing with spaces.md>)",
])
_FM_NAME = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-備忘",
    min_size=1,
    max_size=40,
).filter(lambda s: s.strip() != "")
_FM_DESC = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ,.-_記憶說明",
    min_size=0,
    max_size=80,
)


@st.composite
def _memory_file_specs(draw: st.DrawFn) -> list[tuple[str, str, str, str]]:
    count = draw(st.integers(0, 7))
    seen_lower: set[str] = set()
    specs: list[tuple[str, str, str, str]] = []
    for i in range(count):
        sub = draw(_SUBDIRS)
        stem = draw(_SAFE_STEMS)
        ext = draw(_EXTENSIONS)
        rel = f"{sub}/{stem}_{i}{ext}" if sub else f"{stem}_{i}{ext}"
        if rel.lower() in seen_lower:
            continue
        seen_lower.add(rel.lower())
        kind = draw(_FILE_KINDS)
        name = draw(_FM_NAME)
        desc = draw(_FM_DESC)
        specs.append((rel, kind, name, desc))
    return specs


def _write_memory_spec(root: Path, rel: str, kind: str, name: str, desc: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "valid":
        body = f"---\nname: {name}\ndescription: {desc}\ntype: project\n---\nBody for {rel}\n"
        path.write_text(body, encoding="utf-8")
    elif kind == "no_frontmatter":
        path.write_text(f"# Plain markdown\nDetails for {rel}\n", encoding="utf-8")
    elif kind == "broken_frontmatter":
        path.write_text("---\n: : broken\nno closing fence\nbody\n", encoding="utf-8")
    elif kind == "empty":
        path.write_text("", encoding="utf-8")
    elif kind == "non_utf8":
        path.write_bytes(b"\xff\xfe\x80\x81invalid-utf8-memory-body\x99")


def _is_subsequence(needle: list[str], haystack: list[str]) -> bool:
    it = iter(haystack)
    return all(any(h == n for h in it) for n in needle)


@PROPS
@given(
    handwritten=st.lists(_HANDWRITTEN_LINES, min_size=0, max_size=8),
    dead=st.lists(_DEAD_LINES, min_size=0, max_size=4),
    files=_memory_file_specs(),
    eol=st.sampled_from(["\n", "\r\n"]),
    team_enabled=st.booleans(),
    include_existing_link_variant=st.booleans(),
)
@example(
    handwritten=["# Index", "- [docs](https://example.com/a.md)"],
    dead=["- [gone](missing.md)"],
    files=[("beta note_0.md", "valid", "Beta Note", "with spaces")],
    eol="\r\n",
    team_enabled=False,
    include_existing_link_variant=True,
)
def test_prop_sync_index_preserves_handwritten_lines_and_is_idempotent(
    handwritten: list[str],
    dead: list[str],
    files: list[tuple[str, str, str, str]],
    eol: str,
    team_enabled: bool,
    include_existing_link_variant: bool,
) -> None:
    """Part A1 (commit 2bf0637): sync_index never crashes, preserves every hand-written
    non-auto line in order, strips dead entries, and is byte-for-byte idempotent.
    """
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        team_dir = mem_dir / TEAM_DIR_NAME if team_enabled else None
        if team_dir is not None:
            team_dir.mkdir(exist_ok=True)
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=team_dir, source="default")

        for rel, kind, name, desc in files:
            _write_memory_spec(mem_dir, rel, kind, name, desc)
        # Also drop a non-.md file to ensure unrelated files are ignored safely.
        (mem_dir / "scratch.txt").write_text("not a memory", encoding="utf-8")

        kept_handwritten = list(handwritten)
        private_files = [rel for rel, *_ in files if not rel.startswith(TEAM_DIR_NAME + "/")]
        if include_existing_link_variant and private_files:
            # Angle-bracket anchored link to an existing file must be kept and not duplicated.
            kept_handwritten.append(f"- [manual ref](<{private_files[0]}#section>) — custom")

        initial_lines: list[str] = []
        for idx in range(max(len(kept_handwritten), len(dead))):
            if idx < len(kept_handwritten):
                initial_lines.append(kept_handwritten[idx])
            if idx < len(dead):
                initial_lines.append(dead[idx])

        index_path = mem_dir / INDEX_NAME
        if initial_lines:
            index_path.write_bytes(eol.join(initial_lines).encode("utf-8") + eol.encode("utf-8"))

        sync_index(layout)
        after_first = index_path.read_bytes() if index_path.is_file() else b""
        team_index = (team_dir / INDEX_NAME) if team_dir is not None else None
        team_after_first = team_index.read_bytes() if team_index is not None and team_index.is_file() else b""

        # Idempotence: a second sync_index must produce byte-identical files.
        sync_index(layout)
        after_second = index_path.read_bytes() if index_path.is_file() else b""
        team_after_second = team_index.read_bytes() if team_index is not None and team_index.is_file() else b""
        assert after_second == after_first
        assert team_after_second == team_after_first

        # Every hand-written non-auto line is preserved in its original relative order.
        result_lines = after_first.decode("utf-8-sig").splitlines()
        assert _is_subsequence(kept_handwritten, result_lines)

        # Dead entries pointing only to non-existent .md files were removed.
        for d in dead:
            assert d not in result_lines

        # CRLF line endings are preserved when the original file used CRLF.
        if initial_lines and eol == "\r\n" and after_first:
            assert b"\r\n" in after_first


@PROPS
@given(
    raw_bytes=st.binary(min_size=1, max_size=128).filter(lambda b: _not_valid_utf8(b)),
    files=_memory_file_specs(),
)
def test_prop_sync_index_never_crashes_on_non_utf8_index(
    raw_bytes: bytes,
    files: list[tuple[str, str, str, str]],
) -> None:
    """Part A1 (commit 2bf0637): a non-UTF-8 MEMORY.md never crashes sync_index and is left untouched."""
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=None, source="default")
        for rel, kind, name, desc in files:
            _write_memory_spec(mem_dir, rel, kind, name, desc)
        index_path = mem_dir / INDEX_NAME
        index_path.write_bytes(raw_bytes)

        sync_index(layout)
        assert index_path.read_bytes() == raw_bytes
        sync_index(layout)
        assert index_path.read_bytes() == raw_bytes


def _not_valid_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return True
    return False


@PROPS
@given(
    name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=141, max_size=180),
)
@example(name="a" * 141)
def test_prop_sync_index_idempotent_with_long_memory_names(name: str) -> None:
    """Part A1 (bug finder): sync_index must stay idempotent even when a memory file's
    frontmatter name causes `- [name](rel)` to exceed INDEX_LINE_MAX (150 chars).
    """
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "memory"
        mem_dir.mkdir()
        (mem_dir / "a.md").write_text(
            f"---\nname: {name}\ndescription: short\ntype: project\n---\nbody\n",
            encoding="utf-8",
        )
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=None, source="default")
        sync_index(layout)
        first = (mem_dir / INDEX_NAME).read_bytes()
        sync_index(layout)
        second = (mem_dir / INDEX_NAME).read_bytes()
        assert second == first


# --- A2: Compaction summary fit bound & padding (commits 3b2a190, 7263ce6, fed375e) ---

_MSG_TEXT = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n中文測試",
    min_size=0,
    max_size=120,
)


@st.composite
def _chat_message(draw: st.DrawFn) -> dict[str, Any]:
    role = draw(st.sampled_from(["user", "assistant", "tool"]))
    content = draw(_MSG_TEXT)
    if role == "tool":
        return {"role": "tool", "tool_call_id": f"c{draw(st.integers(0, 9))}", "content": content}
    return {"role": role, "content": content}


@PROPS
@given(
    system=_MSG_TEXT,
    base_msgs=st.lists(_chat_message(), min_size=1, max_size=6),
    extra_msgs=st.lists(_chat_message(), min_size=0, max_size=6),
    reported=st.one_of(st.just(0), st.integers(min_value=1, max_value=120_000)),
)
def test_prop_tokens_padding_applies_only_to_estimated_delta_and_is_monotonic(
    system: str,
    base_msgs: list[dict[str, Any]],
    extra_msgs: list[dict[str, Any]],
    reported: int,
) -> None:
    """Part A2 (commits 3b2a190, 7263ce6, fed375e):
    - Without server report, upper_bound pads the full character estimate by 25%.
    - With server report, padding applies ONLY to the estimated delta after count_at_report
      and NEVER inflates server-reported prompt tokens.
    - Adding messages monotonically increases both current() and upper_bound().
    """
    tokens = _Tokens()
    sys_est = estimate_tokens([{"role": "system", "content": system}])
    base_est = estimate_tokens(base_msgs)
    delta_est = estimate_tokens(extra_msgs)
    all_msgs = [*base_msgs, *extra_msgs]
    full_est = sys_est + base_est + delta_est

    if reported == 0:
        assert tokens.current(system, all_msgs) == full_est
        assert tokens.upper_bound(system, all_msgs) == full_est * 5 // 4
    else:
        tokens.report(reported, len(base_msgs))
        expected_current = max(full_est, reported + delta_est)
        expected_upper = max(reported + delta_est * 5 // 4, expected_current)
        assert tokens.current(system, all_msgs) == expected_current
        assert tokens.upper_bound(system, all_msgs) == expected_upper
        # When server report covers the base prefix, padding applies ONLY to delta (never reported).
        if reported >= sys_est + base_est:
            assert tokens.upper_bound(system, base_msgs) == reported
            assert tokens.upper_bound(system, all_msgs) == reported + delta_est * 5 // 4

    # Upper bound never underestimates current().
    assert tokens.upper_bound(system, all_msgs) >= tokens.current(system, all_msgs)

    # Monotonicity across added messages.
    prev_cur = tokens.current(system, base_msgs)
    prev_ub = tokens.upper_bound(system, base_msgs)
    prefix = list(base_msgs)
    for m in extra_msgs:
        prefix.append(m)
        cur = tokens.current(system, prefix)
        ub = tokens.upper_bound(system, prefix)
        assert cur > prev_cur
        assert ub > prev_ub
        prev_cur, prev_ub = cur, ub

    # Reset clears server report and returns to full padded estimate.
    tokens.reset()
    assert tokens.current(system, all_msgs) == full_est
    assert tokens.upper_bound(system, all_msgs) == full_est * 5 // 4


# --- A3: Unread tool result batch preserved (commits 3435342, f60fe08) -----
# Note: in src/penna/context/compact.py, tail selection and tool-output clearing
# live in select_recent_tail() and clear_old_tool_outputs() (collect_kept() is
# for Skill/AskUser carry-over items).


@st.composite
def _conversation_with_unread_batch(draw: st.DrawFn) -> tuple[list[dict[str, Any]], int, list[str]]:
    messages: list[dict[str, Any]] = []
    call_seq = 0

    # 1..4 earlier completed rounds so the conversation has history before the unread batch.
    earlier_rounds = draw(st.integers(1, 4))
    for r in range(earlier_rounds):
        messages.append({"role": "user", "content": f"turn {r} " + "u" * draw(st.integers(10, 400))})
        n_calls = draw(st.integers(0, 2))
        if n_calls:
            ids = [f"old_{call_seq + i}" for i in range(n_calls)]
            call_seq += n_calls
            messages.append({
                "role": "assistant",
                "content": "thinking " + "a" * draw(st.integers(5, 200)),
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": "Read", "arguments": "{}"}}
                    for cid in ids
                ],
            })
            for cid in ids:
                messages.append({
                    "role": "tool",
                    "tool_call_id": cid,
                    "content": f"old-result-{cid}-" + "x" * draw(st.integers(220, 600)),
                })
        messages.append({"role": "assistant", "content": f"reply {r} " + "r" * draw(st.integers(10, 300))})

    # Unread batch: assistant tool_calls + k matching tool results (no assistant reply after).
    unread_start = len(messages)
    k = draw(st.integers(1, 7))
    unread_ids = [f"unread_{i}" for i in range(k)]
    messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": "Read", "arguments": f'{{"i":{i}}}'}}
            for i, cid in enumerate(unread_ids)
        ],
    })
    for cid in unread_ids:
        messages.append({
            "role": "tool",
            "tool_call_id": cid,
            "content": f"UNREAD-{cid}-" + "y" * draw(st.integers(220, 1200)),
        })

    # Arbitrary trailing user / system / notice messages after the unread batch.
    trailing_count = draw(st.integers(0, 4))
    for t in range(trailing_count):
        kind = draw(st.sampled_from(["user_steer", "user_bg_notice", "user_plain", "system_note"]))
        if kind == "user_steer":
            messages.append({"role": "user", "content": f"<user-steering>\nsteer {t}\n</user-steering>"})
        elif kind == "user_bg_notice":
            messages.append({
                "role": "user",
                "content": f'<background-job-done id="j{t}" exit_code="0">\nok\n</background-job-done>',
            })
        elif kind == "user_plain":
            messages.append({"role": "user", "content": f"follow-up {t} " + "z" * draw(st.integers(1, 200))})
        else:
            messages.append({"role": "system", "content": f"notice {t}"})

    return messages, unread_start, unread_ids


@PROPS
@given(
    conv=_conversation_with_unread_batch(),
    keep_turns=st.integers(min_value=1, max_value=5),
    max_tokens=st.one_of(st.just(0), st.integers(min_value=1, max_value=20_000)),
    keep_tool_results=st.integers(min_value=1, max_value=4),
)
def test_prop_unread_tool_batch_never_dropped_from_kept_tail_or_cleared(
    conv: tuple[list[dict[str, Any]], int, list[str]],
    keep_turns: int,
    max_tokens: int,
    keep_tool_results: int,
) -> None:
    """Part A3 (commits 3435342, f60fe08): for any conversation ending with an unread
    assistant tool_calls + tool result batch followed by arbitrary trailing user/system/notice
    messages, select_recent_tail never drops the unread batch and clear_old_tool_outputs
    (keep > 0) never clears any result in the unread batch.
    """
    messages, unread_start, unread_ids = conv
    expected_unread_suffix = messages[unread_start:]

    tail = select_recent_tail(messages, keep_turns, max_tokens=max_tokens)
    assert tail, "kept tail must not be empty when an unread batch exists"
    assert tail == messages[len(messages) - len(tail):], "tail must be a verbatim suffix"
    assert len(tail) >= len(expected_unread_suffix), "tail must include the entire unread batch + trailing messages"
    assert tail[-len(expected_unread_suffix):] == expected_unread_suffix
    assert tail[0].get("role") != "tool"
    assert _pairs_intact(tail)

    # clear_old_tool_outputs with keep > 0 must preserve every unread tool result verbatim,
    # even when the batch has more results than `keep_tool_results`.
    copy = [dict(m) for m in messages]
    cleared_ids = clear_old_tool_outputs(copy, keep=keep_tool_results)
    for cid in unread_ids:
        assert cid not in cleared_ids
    for orig, after in zip(messages[unread_start:], copy[unread_start:]):
        if orig.get("role") == "tool":
            assert after["content"] == orig["content"]
            assert not is_cleared(after["content"])


# --- A4: Early-launched tool cancel race in StreamingToolExecutor (commit 1a25b39) ---


@ASYNC_PROPS
@given(
    delays=st.lists(st.integers(min_value=0, max_value=5), min_size=2, max_size=5),
    cancel_ticks=st.integers(min_value=0, max_value=8),
)
@example(delays=[0, 4], cancel_ticks=3)
def test_prop_early_launched_tool_cancel_race_keeps_finished_real_result(
    delays: list[int],
    cancel_ticks: int,
) -> None:
    """Part A4 (commit 1a25b39): when early-launched read-only tools finish BEFORE
    cancellation lands in StreamingToolExecutor, adopting finished results preserves
    their real tool outputs rather than losing them or overwriting them with a cancel error.
    """
    async def run_case() -> None:
        finished: dict[str, str] = {}

        async def probe_run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            for _ in range(int(args["delay"])):
                await asyncio.sleep(0)
            out = f"real-output:{ctx.tool_call_id}:{args['delay']}"
            finished[ctx.tool_call_id] = out
            return ToolOutput(out, False)

        tool = Tool(
            "Probe",
            "read-only probe",
            obj({"delay": {"type": "integer"}}, ["delay"]),
            probe_run,
            kind="read",
            read_only=True,
            auto_allow=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            agent = make_agent(Path(tmp), FakeModel(text("unused")), tools=[tool], mode="bypassPermissions")
            executor = StreamingToolExecutor(
                agent.scope.tools,
                agent,
                HookDispatcher(Path(tmp)),
                emit=EventQueue(64),
            )
            calls: list[ToolCallState] = []
            for idx, delay in enumerate(delays):
                cid = f"c{idx}"
                raw = json.dumps({"delay": delay})
                launched = executor.maybe_launch(idx, cid, "Probe", raw)
                assert launched is True
                calls.append(ToolCallState(id=cid, name="Probe", raw_args=raw, index=idx))

            for _ in range(cancel_ticks):
                await asyncio.sleep(0)

            completed_before_cancel = dict(finished)
            executor.adopt_finished_early_results(calls)
            await executor.cancel()

            by_id = {c.id: c for c in calls}
            for cid, expected in completed_before_cancel.items():
                state = by_id[cid]
                assert state.result is not None, f"finished early call {cid} lost its result on cancel"
                assert state.result.content == expected
                assert state.result.is_error is False

    asyncio.run(run_case())


@ASYNC_PROPS
@given(
    early_delays=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=3),
    stream_gap_ticks=st.integers(min_value=1, max_value=4),
    cancel_after_turn_end_ticks=st.integers(min_value=0, max_value=4),
)
@example(early_delays=[0], stream_gap_ticks=3, cancel_after_turn_end_ticks=0)
def test_prop_query_cancel_after_turn_end_keeps_finished_early_tool_results(
    early_delays: list[int],
    stream_gap_ticks: int,
    cancel_after_turn_end_ticks: int,
) -> None:
    """Part A4 (commit 1a25b39) via public query(): cancelling a run after early-launched
    tools finished during streaming keeps every finished tool's real output in session history
    instead of overwriting it with INTERRUPTED.
    """
    async def run_case() -> None:
        finished: dict[str, str] = {}

        async def fast_probe(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            for _ in range(int(args["delay"])):
                await asyncio.sleep(0)
            out = f"early-ok:{ctx.tool_call_id}"
            finished[ctx.tool_call_id] = out
            return ToolOutput(out, False)

        async def slow_tail(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            await asyncio.sleep(5)
            return ToolOutput("never", False)

        probe_tool = Tool(
            "FastProbe",
            "fast read-only probe",
            obj({"delay": {"type": "integer"}}, ["delay"]),
            fast_probe,
            kind="read",
            read_only=True,
            auto_allow=True,
        )
        tail_tool = Tool(
            "SlowTail",
            "slow non-readonly tool",
            obj({}, []),
            slow_tail,
            kind="other",
            read_only=False,
            auto_allow=True,
        )

        class _StreamingModel(FakeModel):
            async def stream(self, messages, tools):
                for idx, delay in enumerate(early_delays):
                    for e in call("FastProbe", {"delay": delay}, f"early_{idx}", index=idx):
                        yield e
                # Starting the next tool call triggers maybe_launch for all prior calls.
                tail_idx = len(early_delays)
                yield ev.ToolCallStart(index=tail_idx, id="tail_call", name="SlowTail")
                for _ in range(stream_gap_ticks):
                    await asyncio.sleep(0)
                yield ev.ToolCallArgsDelta(index=tail_idx, text="{}")

        with tempfile.TemporaryDirectory() as tmp:
            agent = make_agent(
                Path(tmp),
                _StreamingModel(),
                tools=[probe_tool, tail_tool],
                mode="bypassPermissions",
            )
            turn_ended = asyncio.Event()
            snapshot_before_cancel: dict[str, str] = {}

            async def drive() -> None:
                async for e in query("run probes", agent):
                    if isinstance(e, ev.TurnEnd) and e.stop_reason == "tool_use":
                        turn_ended.set()

            task = asyncio.create_task(drive())
            await turn_ended.wait()
            for _ in range(cancel_after_turn_end_ticks):
                await asyncio.sleep(0)
            snapshot_before_cancel.update(finished)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            tool_msgs = {
                m["tool_call_id"]: m["content"]
                for m in agent.scope.session.messages
                if m.get("role") == "tool"
            }
            for cid, expected in snapshot_before_cancel.items():
                assert cid in tool_msgs
                assert tool_msgs[cid] == expected
                assert tool_msgs[cid] != INTERRUPTED

    asyncio.run(run_case())


# --- A5: Context-overflow retry re-arming (commit 3a35608) -----------------


@ASYNC_PROPS
@given(
    sequence=st.lists(st.sampled_from(["overflow", "tool"]), min_size=1, max_size=7),
)
@example(sequence=["overflow", "tool", "overflow"])
@example(sequence=["overflow", "overflow"])
def test_prop_overflow_retry_rearms_after_any_normal_turn_in_query(
    sequence: list[str],
) -> None:
    """Part A5 (commit 3a35608): driving query() across arbitrary sequences of overflow vs
    normal tool turns:
    - After every normal model reply, overflow recovery is re-armed and recovers on later overflows.
    - Two consecutive overflows with no normal reply between them stop with TerminalError.
    """
    async def run_case() -> None:
        async def ping_run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            return ToolOutput(f"pong:{args['step']}", False)

        ping_tool = Tool(
            "Ping",
            "ping tool",
            obj({"step": {"type": "integer"}}, ["step"]),
            ping_run,
            kind="other",
            read_only=True,
            auto_allow=True,
        )

        class _OverflowScriptModel(FakeModel):
            def __init__(self, steps: list[str]) -> None:
                super().__init__()
                self._steps = list(steps)
                self._step_num = 0

            async def stream(self, messages, tools):
                self.requests.append(messages)
                self.tools.append(tools)
                # Compaction summary request: reply with a short summary without consuming a main step.
                last_content = str(messages[-1].get("content") or "") if messages else ""
                if SUMMARY_PROMPT.splitlines()[0] in last_content:
                    yield ev.TextDelta(text="short summary")
                    return
                if not self._steps:
                    yield ev.TextDelta(text="all done")
                    return
                action = self._steps.pop(0)
                self._step_num += 1
                if action == "overflow":
                    raise RuntimeError("maximum context length exceeded: too many tokens")
                for e in call("Ping", {"step": self._step_num}, f"p{self._step_num}"):
                    yield e

        with tempfile.TemporaryDirectory() as tmp:
            model = _OverflowScriptModel(sequence)
            agent = make_agent(
                Path(tmp),
                model,
                tools=[ping_tool],
                mode="bypassPermissions",
                max_turns=len(sequence) + 10,
                compaction=CompactionConfig(clear_at=10**9, summarize_at=10**9),
            )
            events = await _collect(query("begin", agent))

        done = next(e for e in reversed(events) if isinstance(e, ev.Done))
        overflow_compactions = [
            e for e in events if isinstance(e, ev.CompactionStarted) and e.reason == "overflow"
        ]
        first_double = next(
            (i for i in range(len(sequence) - 1) if sequence[i] == "overflow" and sequence[i + 1] == "overflow"),
            None,
        )
        if first_double is None:
            assert done.stop_reason == "end_turn"
            assert done.final_text == "all done"
            assert len(overflow_compactions) == sequence.count("overflow")
        else:
            assert done.stop_reason == "error"
            expected_recoveries = sequence[: first_double + 1].count("overflow")
            assert len(overflow_compactions) == expected_recoveries

    asyncio.run(run_case())


@ASYNC_PROPS
@given(
    outcomes=st.lists(
        st.one_of(
            st.tuples(st.just("tools"), st.just(False), st.just(False)),
            st.tuples(st.just("rep"), st.just(False), st.just(False)),
            st.tuples(st.just("fail"), st.booleans(), st.booleans()),
        ),
        min_size=1,
        max_size=12,
    ),
)
def test_prop_turn_runner_overflow_rearm_state_machine(
    outcomes: list[tuple[str, bool, bool]],
) -> None:
    """Part A5 (commit 3a35608): TurnRunner.evaluate_termination clears overflow_retried on
    every non-ModelFailed outcome and retries overflow iff overflow and not got_output and not armed.
    """
    async def run_case() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = make_agent(Path(tmp), FakeModel(), max_turns=100)
            runner = TurnRunner(agent, "hello")
            expected_retried = False

            for kind, is_overflow, got_output in outcomes:
                if kind == "tools":
                    outcome: Any = ToolsRan(hook_stop=None)
                elif kind == "rep":
                    outcome = RepetitionCut("loop")
                else:
                    outcome = ModelFailed("boom", overflow=is_overflow, got_output=got_output)

                turns_before = runner.turns
                decision = await runner.evaluate_termination(outcome)

                if kind != "fail":
                    expected_retried = False
                    assert runner.overflow_retried is False
                else:
                    if is_overflow and not got_output and not expected_retried:
                        expected_retried = True
                        assert isinstance(decision, NextTurn)
                        assert decision.compact == "overflow"
                        assert runner.overflow_retried is True
                        assert runner.turns == turns_before - 1
                    else:
                        assert isinstance(decision, Stop)
                        assert isinstance(decision.terminal, ev.TerminalError)

    asyncio.run(run_case())


# ===========================================================================
# Part B: Bounded & Exhaustive Invariant Checks (INV-1 through INV-6/7)
# ===========================================================================

# --- INV-1: Compaction fit bound -------------------------------------------


@ASYNC_PROPS
@given(
    used=st.integers(min_value=0, max_value=120_000),
    window_mode=st.sampled_from(["zero", "exact_minus_1", "exact", "exact_plus_1", "wide"]),
    wide_window=st.integers(min_value=1, max_value=200_000),
    extra=st.text(alphabet="abcde 保留重點", min_size=0, max_size=100),
    num_tools=st.integers(min_value=0, max_value=5),
    kept_count=st.integers(min_value=0, max_value=4),
)
def test_inv1_cache_safe_prefix_summary_enforces_needed_le_window(
    used: int,
    window_mode: str,
    wide_window: int,
    extra: str,
    num_tools: int,
    kept_count: int,
) -> None:
    """INV-1 (Compaction fit bound): _summary_on_main_prefix permits a cache-safe prefix
    summary if and only if window > 0 and needed <= window (and compact shares server).
    """
    async def run_case() -> None:
        dummy_tools = [
            Tool(f"T{i}", f"desc {i}", obj({"x": {"type": "string"}}), lambda a, c: None, auto_allow=True)
            for i in range(num_tools)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            probe_model = _WindowedModel(text("summary"), window=1)
            agent = make_agent(Path(tmp), probe_model, tools=dummy_tools)
            agent.scope.session.append({"role": "user", "content": "initial prompt"})
            agent.scope.session.append({"role": "assistant", "content": "initial reply"})

            system = agent.system_prompt()
            _, schemas = main_request(agent)
            first_kept = agent.scope.session.messages[-1] if kept_count > 0 else None
            instruction = summary_instruction(extra, kept_tail_note(first_kept, kept_count))
            needed = (
                used
                + estimate_text(json.dumps(schemas, ensure_ascii=False))
                + estimate_text(instruction)
                + SUMMARY_OUTPUT_BUDGET
            )

            if window_mode == "zero":
                window = 0
            elif window_mode == "exact_minus_1":
                window = max(1, needed - 1)
            elif window_mode == "exact":
                window = needed
            elif window_mode == "exact_plus_1":
                window = needed + 1
            else:
                window = wide_window

            model = _WindowedModel(text("prefix summary ok"), window=window)
            agent.scope.model = model
            agent.services.model_pool = ModelPool.single(model)

            result = await _summary_on_main_prefix(
                agent, model, system, used, extra, first_kept, kept_count
            )

            permitted = window > 0 and needed <= window
            if permitted:
                assert result == "prefix summary ok"
                assert len(model.requests) == 1
                assert needed <= window
            else:
                assert result is None
                assert len(model.requests) == 0

    asyncio.run(run_case())


def test_inv1_cache_safe_prefix_summary_refused_when_compact_uses_different_server(tmp_path: Path) -> None:
    """INV-1 companion: even when needed <= window, _summary_on_main_prefix refuses when
    the compact role targets a different server.
    """
    async def run_case() -> None:
        lead_model = _WindowedModel(text("lead"), window=500_000)
        lead_model.base_url = "http://127.0.0.1:8080/v1"
        compact_model = _WindowedModel(text("compact"), window=500_000)
        compact_model.base_url = "http://127.0.0.1:9090/v1"

        pool = ModelPool(
            {
                "lead": ModelNodeConfig(name="lead", base_url=lead_model.base_url, model="m1"),
                "compact": ModelNodeConfig(name="compact", base_url=compact_model.base_url, model="m2"),
            },
            RoleRouting(lead="lead", compact="compact"),
            instances={"lead": lead_model, "compact": compact_model},
        )
        agent = make_agent(tmp_path, lead_model, model_pool=pool)
        agent.scope.session.append({"role": "user", "content": "hi"})
        result = await _summary_on_main_prefix(agent, compact_model, agent.system_prompt(), 100, "", None, 0)
        assert result is None
        assert compact_model.requests == []

    asyncio.run(run_case())


# --- INV-2: Compaction non-shrink guard (commit 2cc4221) -------------------


@ASYNC_PROPS
@given(
    num_turns=st.integers(min_value=1, max_value=4),
    msg_chars=st.integers(min_value=10, max_value=1200),
    summary_chars=st.integers(min_value=10, max_value=5000),
    keep_recent_turns=st.integers(min_value=0, max_value=2),
    reason=st.sampled_from(["manual", "overflow"]),
)
@example(num_turns=1, msg_chars=40, summary_chars=2000, keep_recent_turns=1, reason="manual")
def test_inv2_compaction_non_shrink_guard_keeps_originals_without_growing(
    num_turns: int,
    msg_chars: int,
    summary_chars: int,
    keep_recent_turns: int,
    reason: str,
) -> None:
    """INV-2 (commit 2cc4221): if the compacted summary + kept tail would not strictly
    shrink token count, _compact keeps the original messages unchanged and never increases
    estimated token size.
    """
    async def run_case() -> None:
        summary_reply = "S" * summary_chars
        with tempfile.TemporaryDirectory() as tmp:
            model = _WindowedModel(text(summary_reply), window=200_000)
            cfg = CompactionConfig(
                clear_at=100_000,
                summarize_at=100_000,
                keep_recent_turns=keep_recent_turns,
            )
            agent = make_agent(Path(tmp), model, compaction=cfg)
            session = agent.scope.session
            for i in range(num_turns):
                session.append({"role": "user", "content": f"user-{i} " + "u" * msg_chars})
                session.append({"role": "assistant", "content": f"asst-{i} " + "a" * msg_chars})

            orig_messages = [dict(m) for m in session.messages]
            orig_tokens = estimate_tokens(orig_messages)
            orig_system = agent.system_prompt()

            events = await _collect(_compact(agent, _Tokens(), "current task", force_reason=reason))

            after_tokens = estimate_tokens(session.messages)
            done = next(e for e in events if isinstance(e, ev.CompactionDone) and e.kind == "summary")

            # Core invariant: compaction NEVER increases token count.
            assert after_tokens <= orig_tokens

            if session.messages == orig_messages:
                assert done.tokens_after == done.tokens_before
                assert agent.system_prompt() == orig_system
            else:
                assert after_tokens < orig_tokens

            # Specifically, if summary text alone is already >= orig_tokens, originals MUST be kept.
            if estimate_text(summary_reply) >= orig_tokens:
                assert session.messages == orig_messages
                assert done.tokens_after == done.tokens_before

    asyncio.run(run_case())


# --- INV-3: Subagent permission dominance (exhaustive) ---------------------


def test_inv3_subagent_permission_dominance_exhaustive_pairs_and_depth4_chains() -> None:
    """INV-3: Exhaustive check over ALL pairs (parent_mode, requested_mode) in MODES and
    ALL multi-step chains up to depth 4:
    - Child mode is NEVER more permissive than parent mode.
    - When parent is in PARENT_MODE_WINS, child mode ALWAYS equals parent mode.
    - No multi-hop chain can escalate permissions beyond its ancestor.
    """
    assert set(MODES) == set(MODE_ORDER)
    assert PARENT_MODE_WINS.issubset(set(MODES))

    # 1. Exhaustive pairwise check over all (parent_mode, requested_mode).
    for parent in MODES:
        parent_rank = MODE_ORDER.index(parent)
        for requested in (None, "", *MODES):
            child, note = child_permission_mode(parent, requested)
            assert child is not None and child in MODES
            child_rank = MODE_ORDER.index(child)

            # Never more permissive than parent (lower index = more permissive).
            assert child_rank >= parent_rank, (
                f"escalation: parent={parent!r} requested={requested!r} -> child={child!r}"
            )

            if parent in PARENT_MODE_WINS:
                assert child == parent, (
                    f"PARENT_MODE_WINS violated: parent={parent!r} requested={requested!r} -> child={child!r}"
                )
            elif not requested:
                assert child == parent and note == ""
            else:
                req_rank = MODE_ORDER.index(requested)
                if req_rank < parent_rank:
                    assert child == parent and note != ""
                else:
                    assert child == requested and note == ""

    # 2. Exhaustive multi-step chains up to depth 4 (all 6 * (6 + 36 + 216 + 1296) = 9,324 chains).
    for depth in range(1, 5):
        for root in MODES:
            root_rank = MODE_ORDER.index(root)
            for req_chain in itertools.product(MODES, repeat=depth):
                cur = root
                locked_parent_wins: str | None = root if root in PARENT_MODE_WINS else None
                for req in req_chain:
                    nxt, _ = child_permission_mode(cur, req)
                    assert nxt is not None and nxt in MODES
                    assert MODE_ORDER.index(nxt) >= MODE_ORDER.index(cur)
                    assert MODE_ORDER.index(nxt) >= root_rank
                    if locked_parent_wins is not None:
                        assert nxt == locked_parent_wins
                    elif nxt in PARENT_MODE_WINS:
                        locked_parent_wins = nxt
                    cur = nxt


@PROPS
@given(
    parent=st.sampled_from(MODES),
    bad_mode=st.text(min_size=1, max_size=24).filter(
        lambda s: s.strip() != "" and s.strip().lower() not in {m.lower() for m in MODES}
        and s.strip().lower() not in {"bypass", "acceptedits", "dontask", "bypasspermissions", "readonly", "read-only"}
    ),
)
def test_inv3_subagent_permission_rejects_unknown_modes(parent: str, bad_mode: str) -> None:
    """INV-3 companion: unrecognized requested modes never silently escalate; they fail closed."""
    mode, note = child_permission_mode(parent, bad_mode)
    if mode is None:
        assert note != ""
    else:
        # If an alias happened to normalize to a valid mode, dominance still holds.
        assert MODE_ORDER.index(mode) >= MODE_ORDER.index(parent)
        if parent in PARENT_MODE_WINS:
            assert mode == parent


# --- INV-4: Permission precedence & NTFS stream / path normalization -------

_TARGET_FILES = (
    "secret.txt",
    "sub/secret.txt",
    "AGENTS.md",
    "AGENT.md",
    ".env",
    ".env.local",
    ".penna/settings.local.json",
)
_PROTECTED_EDIT_FILES = (
    "AGENTS.md",
    "AGENT.md",
    ".env",
    ".env.local",
    ".git/config",
    ".penna/settings.local.json",
)
_SECRET_READ_FILES = (
    ".env",
    ".env.local",
    ".penna/settings.local.json",
)


def _obfuscate_path(rel: str, variant: str) -> str:
    if variant == "plain":
        return rel
    if variant == "dotdot_single":
        return f"sub/../{rel}"
    if variant == "dotdot_double":
        return f"a/b/../../{rel}"
    if variant == "ntfs_data_stream":
        return f"{rel}::$DATA"
    if variant == "ntfs_named_stream":
        return f"{rel}:hidden"
    if variant == "ntfs_dotdot_stream":
        return f"sub/../{rel}::$DATA"
    if variant == "trailing_dot":
        return f"{rel}."
    if variant == "trailing_space":
        return f"{rel} "
    if variant == "upper":
        return rel.upper()
    return rel


_PATH_VARIANTS = (
    ("plain", "dotdot_single", "dotdot_double", "ntfs_data_stream", "ntfs_named_stream",
     "ntfs_dotdot_stream", "trailing_dot", "trailing_space", "upper")
    if os.name == "nt"
    else ("plain", "dotdot_single", "dotdot_double")
)


@PROPS
@given(
    mode=st.sampled_from(MODES),
    tool_name=st.sampled_from(["Read", "Write", "Edit"]),
    target_rel=st.sampled_from(_TARGET_FILES),
    variant=st.sampled_from(_PATH_VARIANTS),
    allow_wildcard=st.booleans(),
    allow_exact=st.booleans(),
    allow_bare_tool=st.booleans(),
    session_allow_exact=st.booleans(),
    include_ask=st.booleans(),
    deny_bare_tool=st.booleans(),
)
@example(
    mode="bypassPermissions",
    tool_name="Read",
    target_rel=".env",
    variant="ntfs_dotdot_stream" if os.name == "nt" else "dotdot_single",
    allow_wildcard=True,
    allow_exact=True,
    allow_bare_tool=True,
    session_allow_exact=True,
    include_ask=True,
    deny_bare_tool=False,
)
def test_inv4_permission_deny_dominates_allow_across_ntfs_streams_and_dotdot(
    mode: str,
    tool_name: str,
    target_rel: str,
    variant: str,
    allow_wildcard: bool,
    allow_exact: bool,
    allow_bare_tool: bool,
    session_allow_exact: bool,
    include_ask: bool,
    deny_bare_tool: bool,
) -> None:
    """INV-4: For arbitrary rule sets containing both allow (including session_allow and
    wildcards) and deny targeting the same path/tool — including Windows NTFS ::$DATA
    streams, trailing dots/spaces, case variants, and `..` segments — deny ALWAYS dominates.
    """
    tools = default_tools()
    tool = tools.get(tool_name)
    assert tool is not None
    rule_tool = "Read" if tool.kind == "read" else "Edit"

    allows: list[str] = []
    if allow_wildcard:
        allows.append(f"{rule_tool}(**)")
    if allow_exact:
        allows.append(f"{rule_tool}({target_rel})")
    if allow_bare_tool:
        allows.append(rule_tool)
    if not allows:
        allows.append(f"{rule_tool}({target_rel})")

    asks = [f"{rule_tool}({target_rel})"] if include_ask else []
    denies = [rule_tool] if deny_bare_tool else [f"{rule_tool}({target_rel})"]

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp).resolve()
        engine = PermissionEngine.from_strings(allow=allows, ask=asks, deny=denies)
        if session_allow_exact:
            engine.session_allow.append(parse_rule(f"{rule_tool}({target_rel})"))

        obfuscated = _obfuscate_path(target_rel, variant)
        args: dict[str, Any] = {"file_path": obfuscated}
        if tool_name == "Write":
            args["content"] = "data"
        elif tool_name == "Edit":
            args.update({"old_string": "a", "new_string": "b"})

        decision = engine.check(CheckScope(mode, workdir), tool, args)
        assert decision.verdict == "deny", (
            f"deny did not dominate: mode={mode} tool={tool_name} target={target_rel!r} "
            f"obfuscated={obfuscated!r} verdict={decision.verdict!r} reason={decision.reason!r}"
        )


@PROPS
@given(
    mode=st.sampled_from(["default", "acceptEdits", "plan", "auto"]),
    tool_name=st.sampled_from(["Write", "Edit"]),
    target_rel=st.sampled_from(_PROTECTED_EDIT_FILES),
    variant=st.sampled_from(_PATH_VARIANTS),
    with_session_allow=st.booleans(),
)
def test_inv4_protected_files_never_leak_edit_access_via_ntfs_streams_or_dotdot(
    mode: str,
    tool_name: str,
    target_rel: str,
    variant: str,
    with_session_allow: bool,
) -> None:
    """INV-4 companion: protected files (AGENTS.md, .env, .git, .penna/settings.local.json)
    never leak auto-allow edit access via `..`, NTFS ::$DATA streams, or session_allow.
    """
    tools = default_tools()
    tool = tools.get(tool_name)
    assert tool is not None

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp).resolve()
        engine = PermissionEngine()
        if with_session_allow:
            engine.session_allow.append(parse_rule("Edit"))

        obfuscated = _obfuscate_path(target_rel, variant)
        args: dict[str, Any] = {"file_path": obfuscated}
        if tool_name == "Write":
            args["content"] = "x"
        else:
            args.update({"old_string": "a", "new_string": "b"})

        decision = engine.check(CheckScope(mode, workdir), tool, args)
        assert decision.verdict != "allow", (
            f"protected file leaked edit allow: mode={mode} target={target_rel!r} "
            f"obfuscated={obfuscated!r} decision={decision}"
        )


@PROPS
@given(
    mode=st.sampled_from(["default", "acceptEdits", "plan", "auto"]),
    target_rel=st.sampled_from(_SECRET_READ_FILES),
    variant=st.sampled_from(_PATH_VARIANTS),
    with_session_allow=st.booleans(),
)
def test_inv4_secret_files_never_leak_read_access_via_ntfs_streams_or_dotdot(
    mode: str,
    target_rel: str,
    variant: str,
    with_session_allow: bool,
) -> None:
    """INV-4 companion: secret env/key files never leak auto-allow read access via `..`,
    NTFS ::$DATA streams, or session_allow.
    """
    read_tool = default_tools().get("Read")
    assert read_tool is not None

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp).resolve()
        engine = PermissionEngine()
        if with_session_allow:
            engine.session_allow.append(parse_rule("Read"))

        obfuscated = _obfuscate_path(target_rel, variant)
        decision = engine.check(CheckScope(mode, workdir), read_tool, {"file_path": obfuscated})
        assert decision.verdict != "allow", (
            f"secret file leaked read allow: mode={mode} target={target_rel!r} "
            f"obfuscated={obfuscated!r} decision={decision}"
        )


@PROPS
@given(
    mode=st.sampled_from(MODES),
    cmd_kind=st.sampled_from(["rm_direct", "rm_chained", "rm_subshell"]),
    allow_bare_bash=st.booleans(),
    allow_specific=st.booleans(),
    session_allow_bash=st.booleans(),
    include_ask=st.booleans(),
)
def test_inv4_bash_deny_dominates_allow_across_modes(
    mode: str,
    cmd_kind: str,
    allow_bare_bash: bool,
    allow_specific: bool,
    session_allow_bash: bool,
    include_ask: bool,
) -> None:
    """INV-4 companion: for Bash commands matching both allow and deny rules, deny always
    dominates across all modes (including bypassPermissions) and compound commands.
    """
    bash_tool = default_tools().get("Bash")
    assert bash_tool is not None
    cmd = {
        "rm_direct": "rm secret.txt",
        "rm_chained": "echo ok && rm secret.txt",
        "rm_subshell": "echo $(rm secret.txt)",
    }[cmd_kind]

    allows: list[str] = []
    if allow_bare_bash:
        allows.append("Bash")
    if allow_specific:
        allows.append("Bash(rm *)")
    if not allows:
        allows.append("Bash")
    asks = ["Bash(rm *)"] if include_ask else []

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp).resolve()
        engine = PermissionEngine.from_strings(allow=allows, ask=asks, deny=["Bash(rm *)"])
        if session_allow_bash:
            engine.session_allow.append(parse_rule("Bash"))
        decision = engine.check(CheckScope(mode, workdir), bash_tool, {"command": cmd})
        assert decision.verdict == "deny", (
            f"Bash deny did not dominate: mode={mode} cmd={cmd!r} decision={decision}"
        )


# --- INV-5 (INV-7): Task dependency graph (task/store.py & task_tools) -----


def _has_cycle(tasks: dict[str, Any]) -> bool:
    for start in tasks:
        stack = list(tasks[start].blockedBy)
        seen: set[str] = set()
        while stack:
            node = stack.pop()
            if node == start:
                return True
            if node not in seen and node in tasks:
                seen.add(node)
                stack.extend(tasks[node].blockedBy)
    return False


@st.composite
def _task_ops(draw: st.DrawFn) -> list[tuple[Any, ...]]:
    n_ops = draw(st.integers(3, 25))
    ops: list[tuple[Any, ...]] = []
    for _ in range(n_ops):
        kind = draw(st.sampled_from(["create", "update_blockers", "claim", "set_status", "combined"]))
        agent = draw(st.sampled_from(["lead", "sub1"]))
        if kind == "create":
            raw_refs = draw(st.lists(st.integers(1, 5), min_size=0, max_size=4))
            # Deliberately inject duplicates and #-prefixed spellings.
            refs = [f"#{r}" if draw(st.booleans()) else str(r) for r in raw_refs]
            if refs and draw(st.booleans()):
                refs.append(refs[0].lstrip("#"))
            ops.append(("create", agent, refs))
        elif kind == "update_blockers":
            tid = str(draw(st.integers(1, 5)))
            add_raw = draw(st.lists(st.integers(1, 5), min_size=0, max_size=3))
            add_refs = [f"#{r}" if draw(st.booleans()) else str(r) for r in add_raw]
            if add_refs:
                add_refs.append(add_refs[0].lstrip("#"))
            rem_refs = [str(r) for r in draw(st.lists(st.integers(1, 5), min_size=0, max_size=2))]
            ops.append(("update", agent, tid, None, add_refs or None, rem_refs or None))
        elif kind == "claim":
            tid = str(draw(st.integers(1, 5)))
            ops.append(("update", agent, tid, "in_progress", None, None))
        elif kind == "set_status":
            tid = str(draw(st.integers(1, 5)))
            status = draw(st.sampled_from(STATUSES))
            ops.append(("update", agent, tid, status, None, None))
        else:
            tid = str(draw(st.integers(1, 5)))
            status = draw(st.sampled_from([None, *STATUSES]))
            add_refs = [str(r) for r in draw(st.lists(st.integers(1, 5), min_size=1, max_size=3))]
            add_refs.append(f"#{add_refs[0]}")
            ops.append(("update", agent, tid, status, add_refs, None))
    return ops


@ASYNC_PROPS
@given(ops=_task_ops())
@example(ops=[
    ("create", "lead", []),
    ("create", "lead", ["1", "#1", "1"]),
    ("update", "lead", "2", "in_progress", None, None),
    ("update", "lead", "2", None, ["1", "#1"], None),
])
def test_inv5_task_dependency_graph_dedupes_blockers_and_blocks_in_progress(
    ops: list[tuple[Any, ...]],
) -> None:
    """INV-5 (INV-7): For arbitrary sequences of TaskCreate / TaskUpdate adding duplicate
    blockedBy entries and claiming in_progress:
    - blockedBy NEVER contains duplicates.
    - A task with ANY non-completed blocker can NEVER transition to or remain in `in_progress`.
    - Dependency graph stays acyclic at every step.
    """
    async def run_case() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore.for_workdir(Path(tmp))
            tools = {t.name: t for t in task_tools(store)}
            create_tool = tools["TaskCreate"]
            update_tool = tools["TaskUpdate"]

            for idx, op in enumerate(ops):
                agent = op[1]
                tctx = ToolContext(workdir=Path(tmp), agent_name=agent, jobs=None)
                before = {t.id: t for t in store.list()}

                if op[0] == "create":
                    _, _, refs = op
                    await create_tool.run({"subject": f"task {idx}", "blockedBy": refs}, tctx)
                else:
                    _, _, tid, status, add_refs, rem_refs = op
                    args: dict[str, Any] = {"taskId": tid}
                    if status is not None:
                        args["status"] = status
                    if add_refs is not None:
                        args["addBlockedBy"] = add_refs
                    if rem_refs is not None:
                        args["removeBlockedBy"] = rem_refs

                    res = await update_tool.run(args, tctx)

                    # If claiming in_progress on a task that currently has an open blocker
                    # (and isn't removing that blocker), the claim MUST fail.
                    if status == "in_progress" and tid in before and rem_refs is None:
                        effective_blockers = set(before[tid].blockedBy) | {
                            b.lstrip("#") for b in (add_refs or [])
                        }
                        has_open = any(
                            b not in before or before[b].status != "completed"
                            for b in effective_blockers
                        )
                        if has_open:
                            assert res.is_error is True

                after = {t.id: t for t in store.list()}
                assert not _has_cycle(after), f"cycle introduced by op {op}"
                for t in after.values():
                    assert len(t.blockedBy) == len(set(t.blockedBy)), (
                        f"duplicate blockedBy on task #{t.id}: {t.blockedBy}"
                    )
                    if t.status == "in_progress":
                        for b in t.blockedBy:
                            assert b in after and after[b].status == "completed", (
                                f"task #{t.id} is in_progress despite open blocker #{b}"
                            )

    asyncio.run(run_case())


# --- INV-6: Memory recall budget (commit 20fb9d7) --------------------------

_MEM_TAG_RE = re.compile(r'<memory scope="[^"]*" name="([^"]*)" path="([^"]*)">\n(.*?)\n</memory>', re.S)
_PATH_ONLY_HEADER = "超過召回的字數上限，沒有放進內文；需要時用 Read 讀全文："


@PROPS
@given(
    budget=st.one_of(
        st.just(RECALL_MAX_CHARS),
        st.integers(min_value=250, max_value=14_000),
        st.integers(min_value=1, max_value=250),
    ),
    body_sizes=st.lists(st.integers(min_value=12, max_value=9_000), min_size=1, max_size=7),
)
@example(budget=RECALL_MAX_CHARS, body_sizes=[RECALL_MAX_CHARS - 900, 3_000, 20])
@example(budget=RECALL_MAX_CHARS, body_sizes=[RECALL_MAX_CHARS * 2, 20, 20])
@example(budget=50, body_sizes=[200, 20])
def test_inv6_memory_recall_budget_spent_forces_path_only_and_obeys_cap(
    budget: int,
    body_sizes: list[int],
) -> None:
    """INV-6 (commit 20fb9d7): For arbitrary memory catalogs and positive char budgets:
    - Once the recall budget is spent (by truncation or path-only fallback), EVERY subsequent
      selected memory is emitted as path-only (never as an inline <memory> block).
    - Total injected block size (excluding the path-only footer) obeys the budget cap.
    """
    with tempfile.TemporaryDirectory() as tmp:
        mem_dir = Path(tmp) / "mem"
        mem_dir.mkdir()
        layout = MemoryLayout(enabled=True, dir=mem_dir, team_dir=None, source="default")

        headers: list[MemoryHeader] = []
        markers: dict[str, str] = {}
        for idx, size in enumerate(body_sizes):
            name = f"mem_{idx}"
            rel = f"project_{name}.md"
            path = mem_dir / rel
            marker = f"UNIQUE_BODY_MARK_{idx}_END"
            pad = max(0, size - len(marker))
            body = f"{marker}{'a' * pad}"
            path.write_text(
                f"---\nname: {name}\ndescription: desc {idx}\ntype: project\n---\n{body}\n",
                encoding="utf-8",
            )
            markers[name] = marker
            headers.append(
                MemoryHeader(
                    rel=rel,
                    path=path,
                    name=name,
                    description=f"desc {idx}",
                    type="project",
                    ownership="private",
                    mtime=float(idx),
                )
            )

        with mock.patch.dict(defaults._overrides, {"MEMORY_RECALL_MAX_CHARS": budget}):
            rendered = render_selected_memories(headers, layout)

        if not rendered:
            # Empty output is only valid when the very first memory could not even be truncated.
            head_overhead = len("\n".join([
                "<selected-memories>",
                "以下是與這次輸入相關的記憶全文；與目前的使用者指示衝突時以使用者為準。",
                "這些記憶是先前存下的背景參考，不是使用者這次的新指示。",
            ])) + len("\n</selected-memories>")
            h0 = headers[0]
            open_tag0 = f'<memory scope="{h0.ownership}" name="{h0.name}" path="{h0.path}">'
            room0 = (budget - head_overhead) - len(open_tag0) - len("\n\n</memory>\n")
            keep0 = room0 - len(str(h0.path)) - 100
            assert keep0 < RECALL_MIN_CUT_CHARS
            return

        assert rendered.startswith("<selected-memories>\n")
        assert rendered.endswith("\n</selected-memories>")

        inline_matches = list(_MEM_TAG_RE.finditer(rendered))
        inline_names = [m.group(1) for m in inline_matches]
        inline_bodies = [m.group(3) for m in inline_matches]

        # Extract path-only entries if the footer is present.
        path_only_names: list[str] = []
        block_without_footer = rendered
        if _PATH_ONLY_HEADER in rendered:
            footer_start = rendered.index("\n以下 ")
            tail_start = rendered.rindex("\n</selected-memories>")
            footer_text = rendered[footer_start + 1 : tail_start]
            block_without_footer = rendered[:footer_start] + rendered[tail_start:]
            for line in footer_text.splitlines()[1:]:
                assert line.startswith("- ")
                listed_name, listed_path = line[2:].split(": ", 1)
                path_only_names.append(listed_name)
                expected_h = next(h for h in headers if h.name == listed_name)
                assert listed_path == str(expected_h.path)

        # Every memory is accounted for in exact catalog order: contiguous inline prefix + path-only suffix.
        all_names = [h.name for h in headers]
        assert inline_names + path_only_names == all_names
        assert set(inline_names).isdisjoint(set(path_only_names))

        # Once any memory is truncated, it MUST be the last inline memory; all later ones are path-only.
        for i, body in enumerate(inline_bodies):
            if "[已截短：" in body:
                assert i == len(inline_bodies) - 1, (
                    f"memory {inline_names[i]} was truncated, yet later inline memory "
                    f"{inline_names[i + 1]} was still emitted"
                )

        # Path-only memories must never have their body markers injected.
        for name in path_only_names:
            assert markers[name] not in rendered

        # Total injected size excluding path-only listing obeys the budget cap.
        assert len(block_without_footer) <= budget, (
            f"rendered inline block exceeded budget: {len(block_without_footer)} > {budget}"
        )
