"""Property-based tests for recent bug-fix classes (Part A) and bounded/exhaustive
invariant checks INV-1 through INV-6/7 (Part B).
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from penna.context.compact import clear_old_tool_outputs, select_recent_tail
from penna.context.memory import INDEX_NAME, MemoryLayout, sync_index
from penna.context.session import INTERRUPTED
from penna.runtime import events as ev
from penna.runtime.executor import StreamingToolExecutor
from penna.runtime.loop import query
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.tasks import task_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text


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


# ===========================================================================
# Part A: 5 Recent Bug-Fix Property Classes (Hypothesis @given)
# ===========================================================================

# --- A1: memory.sync_index (commit 2bf0637) --------------------------------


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


# --- A3: Unread tool result batch preserved (commits 3435342, f60fe08) -----
# Note: in src/penna/context/compact.py, tail selection and tool-output clearing
# live in select_recent_tail() and clear_old_tool_outputs() (collect_kept() is
# for Skill/AskUser carry-over items).


# --- A4: Early-launched tool cancel race in StreamingToolExecutor (commit 1a25b39) ---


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


# ===========================================================================
# Part B: Bounded & Exhaustive Invariant Checks (INV-1 through INV-6/7)
# ===========================================================================

# --- INV-1: Compaction fit bound -------------------------------------------


# --- INV-2: Compaction non-shrink guard (commit 2cc4221) -------------------


# --- INV-3: Subagent permission dominance (exhaustive) ---------------------


# --- INV-4: Permission precedence & NTFS stream / path normalization -------


# --- INV-5 (INV-7): Task dependency graph (task/store.py & task_tools) -----


# --- INV-6: Memory recall budget (commit 20fb9d7) --------------------------


