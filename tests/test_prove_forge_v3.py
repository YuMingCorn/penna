"""Stage 2 (`prove`) formal, bounded, and adversarial invariant checks (Forge v3).

Checks INV-P1 through INV-P10 and verifies all 9 counterexamples found on HEAD 319a4ab
stay resolved.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.cli.commands import _match_checkpoint_for_turn
from penna.cli.input_layer import DeferredEchoLine, InputRouter
from penna.cli.shell_escape import UserShellResult, format_user_shell_context
from penna.cli.tui_state import (
    MAX_CARDS,
    AgentCard,
    AppState,
    AppStateStore,
    Focus,
    ThinkingCard,
    ToolCard,
    cancel_running,
    focus_of,
    put_card,
)
from penna.context.memory import FileMemoryStore
from penna.context.memory_extract import MemoryExtractor, sanitize_topic_filename
from penna.context.session import Session, _unanswered
from penna.model.pool import CircuitBreaker, ModelNodeConfig, ModelPool, NoModelConfiguredError
from penna.permission.checkpoint import NOT_FOUND, Checkpoint, CheckpointManager
from penna.permission.engine import Decision, MODE_ORDER, PermissionEngine
from penna.runtime import events as ev
from penna.runtime.executor import StreamingToolExecutor, _Prepared
from penna.runtime.hooks import HookDispatcher, HookOutcome
from penna.runtime.loop_guard import LoopGuard
from penna.runtime.subagent import agent_tool
from penna.task.runner import (
    TERMINAL_STATES,
    TRANSITIONS,
    BackgroundTaskRunner,
    TaskLimitError,
    check_transition,
)
from penna.task.store import TaskError, TaskStore
from penna.task.worktree import WorktreeError, WorktreeManager
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, text


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "prove@example.com")
    _git(repo, "config", "user.name", "Prove Bot")
    (repo / "app.txt").write_text("v0\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "init")


# ---------------------------------------------------------------------------
# INV-P1: Unified Rewind & Checkpoint Branch Isolation
# ---------------------------------------------------------------------------


@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("turn"), st.text(alphabet="abcde 123", min_size=1, max_size=12)),
            st.tuples(st.just("tool_turn"), st.text(alphabet="abcde", min_size=1, max_size=8)),
            st.tuples(st.just("shell"), st.text(alphabet="abcde 123", min_size=1, max_size=12)),
            st.tuples(st.just("consume_shell"), st.none()),
            st.tuples(st.just("clear_last_tool"), st.text(alphabet="xyz", min_size=1, max_size=8)),
            st.tuples(st.just("rewind_frac"), st.floats(min_value=0.0, max_value=1.0, allow_nan=False)),
        ),
        min_size=1,
        max_size=18,
    )
)
@settings(max_examples=35, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_inv_p1a_session_wal_reload_fidelity(tmp_path: Path, ops: list[tuple[str, Any]]) -> None:
    """INV-P1(a): WAL replay & clean reload match live Session state across all mutations."""
    work = tmp_path / f"wal_{abs(hash(str(ops))) % 10_000_000}"
    s = Session.create(work, persist=True)
    call_seq = 0

    for kind, arg in ops:
        if kind == "turn":
            s.append({"role": "user", "content": arg})
            s.append({"role": "assistant", "content": f"reply:{arg}"})
            s.record(ev.Done(stop_reason="end_turn", turns=1, final_text=f"reply:{arg}"))
        elif kind == "tool_turn":
            call_seq += 1
            cid = f"tc_{call_seq}"
            s.append({"role": "user", "content": f"run {arg}"})
            s.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
            })
            s.append({"role": "tool", "tool_call_id": cid, "content": f"out:{arg}"})
            s.append({"role": "assistant", "content": "done"})
            s.record(ev.Done(stop_reason="end_turn", turns=1, final_text="done"))
        elif kind == "shell":
            s.record_user_shell(f"<user-shell-command>\n$ echo {arg}\nexit_code: 0\n{arg}\n</user-shell-command>")
        elif kind == "consume_shell":
            s.take_user_shell_context()
        elif kind == "clear_last_tool":
            tool_indices = [i for i, m in enumerate(s.messages) if m.get("role") == "tool"]
            if tool_indices:
                idx = tool_indices[-1]
                s.clear_outputs([{
                    "index": idx,
                    "tool_call_id": s.messages[idx]["tool_call_id"],
                    "content": f"[cleared:{arg}]",
                }])
        elif kind == "rewind_frac":
            if s.messages:
                cut = min(len(s.messages), int(arg * (len(s.messages) + 1)))
                s.rewind(cut)
                assert _unanswered(s.messages) == []

    if not s.path.is_file():
        return

    replayed = Session._replay(s.path, [])
    assert replayed.messages == s.messages
    assert replayed._pending_user_shell == s._pending_user_shell
    assert replayed.checkpoint_records() == s.checkpoint_records()

    loaded = Session.load(work, s.id)
    assert loaded.messages == s.messages
    assert loaded._pending_user_shell == s._pending_user_shell
    assert loaded.checkpoint_records() == s.checkpoint_records()
    assert _unanswered(loaded.messages) == []


def test_inv_p1b_match_checkpoint_branch_isolation() -> None:
    """INV-P1(b): After rewinding to Turn 0 and starting a new branch, a read-only Turn 1 must NOT match Branch A's checkpoints."""
    # Branch A created checkpoints at msg_index=0 (id=1), msg_index=2 (id=2), msg_index=4 (id=3).
    # User rewound to msg_index=0 (creating undo checkpoint id=4).
    # On Branch B, Turn 0 edited a file (id=5, msg_index=0) and Turn 1 (msg_index=2) was read-only (no checkpoint).
    checkpoints = [
        Checkpoint(id=1, tree_sha="a" * 40, label="branchA-t0", turn=1, msg_index=0),
        Checkpoint(id=2, tree_sha="b" * 40, label="branchA-t1", turn=2, msg_index=2),
        Checkpoint(id=3, tree_sha="c" * 40, label="branchA-t2", turn=3, msg_index=4),
        Checkpoint(id=4, tree_sha="d" * 40, label="rewind 前的狀態", turn=6, undo=True),
        Checkpoint(id=5, tree_sha="e" * 40, label="branchB-t0", turn=1, msg_index=0),
    ]
    matched = _match_checkpoint_for_turn(2, checkpoints)
    # Branch B has NO checkpoint at or after msg_index=2; matching id=2 or id=3 leaks discarded Branch A.
    assert matched is None


def test_inv_p1c_restore_none_never_picks_undo(tmp_path: Path) -> None:
    """INV-P1(c): CheckpointManager.restore(None) never selects an undo=True checkpoint."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = CheckpointManager(repo)

    # Manager with ONLY undo checkpoints: restore(None) must fail with NOT_FOUND.
    only_undo = CheckpointManager(repo)
    u0 = only_undo.snapshot("only-undo", turn=1, undo=True)
    assert u0 is not None and u0.undo is True
    res_empty = only_undo.restore(None)
    assert res_empty.checkpoint is None
    assert res_empty.problem == NOT_FOUND

    # Regular snapshot -> edit -> restore(cp1, undo_label=...) creates undo cp2 -> restore(None) must pick cp1, not cp2.
    (repo / "app.txt").write_text("v1\n", encoding="utf-8")
    cp1 = mgr.snapshot("v1", turn=1, undo=False, msg_index=0)
    assert cp1 is not None

    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    r1 = mgr.restore(cp1.id, undo_label="before-rewind", undo_turn=2)
    assert r1.checkpoint == cp1
    assert r1.undo is not None and r1.undo.undo is True

    # Mutate again and call restore(None); latest regular checkpoint is still cp1, never r1.undo.
    (repo / "app.txt").write_text("v3\n", encoding="utf-8")
    r2 = mgr.restore(None, undo_label="before-second-rewind", undo_turn=3)
    assert r2.checkpoint is not None
    assert r2.checkpoint.id == cp1.id
    assert not r2.checkpoint.undo
    assert (repo / "app.txt").read_text(encoding="utf-8") == "v1\n"


# ---------------------------------------------------------------------------
# INV-P2: ADR 0010 Single-Queue InputRouter Conservation
# ---------------------------------------------------------------------------


@given(
    items=st.lists(
        st.one_of(
            st.tuples(st.just("prompt"), st.text(alphabet="abcdef0123", min_size=1, max_size=10)),
            st.tuples(st.just("deferred"), st.text(alphabet="abcdef0123", min_size=1, max_size=10)),
            st.tuples(st.just("slash"), st.text(alphabet="abcdef", min_size=1, max_size=8)),
            st.tuples(st.just("bang"), st.text(alphabet="abcdef", min_size=1, max_size=8)),
        ),
        min_size=1,
        max_size=16,
    ),
    with_eof=st.booleans(),
)
@settings(max_examples=40, deadline=None)
def test_inv_p2a_single_queue_fifo_commands_eof_conservation(
    items: list[tuple[str, str]], with_eof: bool
) -> None:
    """INV-P2(a): Single-queue FIFO order, command holding, take_back, and EOF conservation."""
    router = InputRouter(console=None, force_fallback=True)
    expected_prompts: list[str] = []
    expected_cmds: list[str] = []

    expected_all: list[tuple[str, str]] = []
    for kind, body in items:
        if kind == "prompt":
            router.prompts.put_nowait(body)
            expected_prompts.append(body)
            expected_all.append(("prompt", body))
        elif kind == "deferred":
            router.prompts.put_nowait(DeferredEchoLine(body))
            expected_prompts.append(body)
            expected_all.append(("prompt", body))
        elif kind == "slash":
            cmd = f"/{body}"
            router.prompts.put_nowait(cmd)
            expected_cmds.append(cmd)
            expected_all.append(("cmd", cmd))
        else:
            cmd = f"!{body}"
            router.prompts.put_nowait(cmd)
            expected_cmds.append(cmd)
            expected_all.append(("cmd", cmd))

    if with_eof:
        router.prompts.put_nowait(None)

    # Wave 4: take_back pops the newest non-EOF item LIFO (prompts, /cmd, or !cmd) while preserving EOF.
    if expected_all:
        popped = router.take_back()
        last_kind, last_val = expected_all.pop()
        assert popped == last_val
        if last_kind == "prompt":
            expected_prompts.pop()
        else:
            expected_cmds.pop()

    # Single drain_steer separates prompts (FIFO) from commands (FIFO) while preserving EOF.
    drained = router.drain_steer()
    assert drained == expected_prompts
    assert [str(c) for c in router.take_held()] == expected_cmds

    # Return drained steers ahead of EOF and verify FIFO + EOF conservation.
    router.return_steers(drained)
    raw_items = list(router.prompts._queue)
    if with_eof:
        assert raw_items[-1] is None
        assert [str(x) for x in raw_items[:-1]] == expected_prompts
    else:
        assert None not in raw_items
        assert [str(x) for x in raw_items] == expected_prompts


@pytest.mark.asyncio
async def test_inv_p2b_consecutive_drain_steer_preserves_deferred_echo() -> None:
    """INV-P2(b): Two consecutive drain_steer() calls followed by return_steers() must conserve DeferredEchoLine."""
    echoed: list[str] = []

    class FakeScreen:
        def echo_prompt(self, line: str) -> None:
            echoed.append(str(line))

        def has_draft(self) -> bool:
            return False

        class app:
            @staticmethod
            def invalidate() -> None:
                pass

    router = InputRouter(console=None, force_fallback=True)
    router.screen = FakeScreen()

    router.prompts.put_nowait(DeferredEchoLine("first prompt"))
    batch1 = router.drain_steer()
    assert batch1 == ["first prompt"]

    # Second drain_steer before turn cancels (e.g., at next tool boundary with empty queue or another line).
    batch2 = router.drain_steer()
    assert batch2 == []

    router.return_steers(batch1 + batch2)
    got = await router.next_prompt()
    assert got == "first prompt"
    # DeferredEchoLine must be conserved so show_consumed echoes it to the screen.
    assert echoed == ["first prompt"]


# ---------------------------------------------------------------------------
# INV-P3: Foreground-to-Background Subagent Promotion & BackgroundTaskRunner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inv_p3a_background_task_runner_invariants() -> None:
    """INV-P3(a): Terminal absorbing states, live_count() <= limit, and reassign notice conservation."""
    # 1. Exhaustive 5x5 state transition check: terminal states are strictly absorbing.
    all_states = ("pending", "running", "completed", "failed", "killed")
    for old, new in itertools.product(all_states, all_states):
        if new in TRANSITIONS[old]:
            check_transition(old, new)
        else:
            with pytest.raises(ValueError):
                check_transition(old, new)
    for term in TERMINAL_STATES:
        assert TRANSITIONS[term] == frozenset()

    # 2. live_count() <= limit across limits 0, 1, 3 and concurrent outcomes.
    runner0 = BackgroundTaskRunner()
    with pytest.raises(TaskLimitError):
        runner0.submit_nowait("t0", lambda: asyncio.sleep(0), limit=0)
    assert runner0.live_count() == 0

    runner = BackgroundTaskRunner()
    limit = 3
    gates = [asyncio.Event() for _ in range(limit)]

    async def wait_gate(idx: int) -> str:
        await gates[idx].wait()
        if idx == 1:
            raise RuntimeError("boom")
        return f"ok-{idx}"

    recs = [runner.submit_nowait(f"job-{i}", lambda i=i: wait_gate(i), owner="sub1", limit=limit) for i in range(limit)]
    assert runner.live_count() == limit
    with pytest.raises(TaskLimitError):
        runner.submit_nowait("overflow", lambda: asyncio.sleep(0), owner="sub1", limit=limit)
    assert runner.live_count() <= limit

    # Complete task 0 (undelivered notice stays under sub1), kill task 2, keep task 1 running.
    gates[0].set()
    await runner._finished[recs[0].id].wait()
    assert recs[0].state == "completed"
    assert runner.kill(recs[0].id) is False  # terminal absorbing
    assert recs[0].state == "completed"

    assert runner.kill(recs[2].id) is True
    await runner._finished[recs[2].id].wait()
    assert recs[2].state == "killed"
    assert runner.kill(recs[2].id) is False  # terminal absorbing

    # Reassign sub1 -> lead while recs[0] & recs[2] have undelivered notices and recs[1] is still running.
    assert runner.reassign("sub1", "sub1") == []
    moved = runner.reassign("sub1", "lead")
    assert set(moved) == {recs[0].id, recs[1].id, recs[2].id}
    assert not runner.has_notices("sub1")

    # Finish recs[1] (fails); its notice must land under lead, not sub1.
    gates[1].set()
    await runner._finished[recs[1].id].wait()
    assert recs[1].state == "failed"
    assert runner.kill(recs[1].id) is False  # terminal absorbing
    assert runner.live_count() == 0

    delivered_lead = runner.drain("lead")
    assert {r.id for r in delivered_lead} == {recs[0].id, recs[1].id, recs[2].id}
    assert runner.drain("sub1") == []

    # Reassigning after drain must not resurrect already-delivered notices.
    assert runner.reassign("lead", "lead2") == []
    assert runner.drain("lead2") == []


@pytest.mark.asyncio
async def test_inv_p3b_failed_promote_to_bg_preserves_child_ask_user(tmp_path: Path) -> None:
    """INV-P3(b): Failed promote_to_bg (TaskLimitError) must not leave child.scope.ask_user clobbered to None."""
    child_entered = asyncio.Event()
    release_child = asyncio.Event()

    class RacingRunner(BackgroundTaskRunner):
        def has_room(self, limit: int) -> bool:
            return True

        def submit_nowait(self, *args: Any, **kwargs: Any) -> Any:
            raise TaskLimitError("simulated concurrent fill")

    class BlockingChildModel:
        name = "fake-child"
        context_tokens = 128_000

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
            child_entered.set()
            await release_child.wait()
            yield ev.TextDelta(text="child done")

    async def parent_ask_user(_question: Any) -> str:
        return "yes"

    child_agents: list[Any] = []
    parent_model = BlockingChildModel()
    parent = make_agent(tmp_path, parent_model, ask_user=parent_ask_user)
    parent.services.background_tasks = RacingRunner()

    orig_spawn_child = parent.spawn_child

    def spy_spawn_child(*args: Any, **kwargs: Any) -> Any:
        child = orig_spawn_child(*args, **kwargs)
        child_agents.append(child)
        return child

    parent.spawn_child = spy_spawn_child  # type: ignore[method-assign]

    tool = agent_tool(max_turns=3)
    tctx = ToolContext(
        workdir=tmp_path,
        agent_name="lead",
        jobs=parent.services.jobs,
        agent=parent,
        session=parent.scope.session,
    )

    run_task = asyncio.create_task(
        tool.run({"description": "work", "prompt": "do work", "background": False}, tctx)
    )
    await asyncio.wait_for(child_entered.wait(), timeout=5.0)
    assert len(child_agents) == 1
    child = child_agents[0]
    assert child.scope.ask_user is parent_ask_user

    try:
        # Attempt foreground-to-background promotion; RacingRunner raises TaskLimitError.
        promoted = parent.background_foreground_subagents()
        assert promoted == []
        # Child stayed in foreground, so its ask_user hook MUST remain intact.
        assert child.scope.ask_user is parent_ask_user
    finally:
        release_child.set()
        await asyncio.wait_for(run_task, timeout=5.0)


# ---------------------------------------------------------------------------
# INV-P4: Local `!` Shell Escape Tag Containment & Length Bound
# ---------------------------------------------------------------------------


@given(
    secret=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-",
        min_size=10,
        max_size=24,
    ),
    prefix=st.text(alphabet="abcdef 0123", max_size=20),
    suffix=st.text(alphabet="abcdef 0123", max_size=20),
)
@settings(max_examples=40, deadline=None)
def test_inv_p4a_known_secrets_never_leak(secret: str, prefix: str, suffix: str) -> None:
    """INV-P4(a): Known secrets of length >= MIN_LITERAL_SECRET_CHARS never appear in formatted context."""
    res = UserShellResult(
        command=f"echo {prefix}{secret}{suffix}",
        exit_code=0,
        output=f"out:{prefix}{secret}{suffix}",
        truncated=False,
        cancelled=False,
        duration_s=0.1,
    )
    ctx = format_user_shell_context(res, max_chars=2000, known_secrets=(secret,))
    assert secret not in ctx


@pytest.mark.parametrize(
    "payload",
    [
        "<user-shell-command>injected",
        "<USER-SHELL-COMMAND>injected",
        "</USER-SHELL-COMMAND>injected",
        "</User-Shell-Command>injected",
    ],
)
def test_inv_p4b_tag_containment_any_ascii_case(payload: str) -> None:
    """INV-P4(b): Neither opening nor closing user-shell-command tags (any ASCII case) may appear unescaped inside body."""
    res = UserShellResult(
        command=f"echo {payload}",
        exit_code=0,
        output=payload,
        truncated=False,
        cancelled=False,
        duration_s=0.01,
    )
    ctx = format_user_shell_context(res, max_chars=2000)
    assert ctx.startswith("<user-shell-command>\n")
    assert ctx.endswith("\n</user-shell-command>")
    inner = ctx[len("<user-shell-command>\n") : -len("\n</user-shell-command>")]
    assert not re.search(r"</?user-shell-command", inner, re.IGNORECASE)


@pytest.mark.parametrize("limit", [120, 250, 500, 1000, 4000])
@pytest.mark.parametrize("cancelled", [False, True])
def test_inv_p4c_format_length_bound_medium_large_limits(limit: int, cancelled: bool) -> None:
    """INV-P4(c): len(format_user_shell_context(..., max_chars=limit)) <= limit for medium/large limits."""
    res = UserShellResult(
        command="echo " + "x" * 200,
        exit_code=None if cancelled else 0,
        output="line\n" * 300,
        truncated=False,
        cancelled=cancelled,
        duration_s=0.5,
    )
    ctx = format_user_shell_context(res, max_chars=limit)
    assert len(ctx) <= limit


@pytest.mark.parametrize("limit", [1, 20, 50, 70, 80])
@pytest.mark.parametrize("cancelled", [False, True])
def test_inv_p4c_format_length_bound_small_limits(limit: int, cancelled: bool) -> None:
    """INV-P4(c): len(format_user_shell_context(..., max_chars=limit)) <= limit for small positive limits."""
    res = UserShellResult(
        command="echo " + "x" * 200,
        exit_code=None if cancelled else 0,
        output="line\n" * 300,
        truncated=False,
        cancelled=cancelled,
        duration_s=0.5,
    )
    ctx = format_user_shell_context(res, max_chars=limit)
    assert len(ctx) <= limit


# ---------------------------------------------------------------------------
# INV-P5: ModelPool CircuitBreaker Trial Exclusivity & Concurrent remove_node
# ---------------------------------------------------------------------------


@given(
    ops=st.lists(
        st.sampled_from(["tick_small", "tick_cooldown", "begin", "release", "success", "failure"]),
        min_size=1,
        max_size=40,
    )
)
@settings(max_examples=60, deadline=None)
def test_inv_p5a_circuit_breaker_state_machine(ops: list[str]) -> None:
    """INV-P5(a): CircuitBreaker trial exclusivity and non-stuck trial_in_flight across all transition sequences."""
    now = [0.0]
    br = CircuitBreaker(clock=lambda: now[0])

    for op in ops:
        if op == "tick_small":
            now[0] += 5.0
        elif op == "tick_cooldown":
            now[0] += 600.0
        elif op == "begin":
            was_half_open = br.state() == "half-open"
            if br.usable():
                br.begin()
                if was_half_open:
                    assert br.trial_in_flight is True
                    assert br.usable() is False  # exclusive half-open trial
        elif op == "release":
            br.release()
            assert br.trial_in_flight is False
        elif op == "success":
            br.success()
            assert br.state() == "closed"
            assert br.failures == 0
            assert br.trial_in_flight is False
            assert br.usable() is True
        elif op == "failure":
            br.failure()
            assert br.trial_in_flight is False

        # Global invariants
        state = br.state()
        assert state in ("closed", "open", "half-open")
        if state == "open":
            assert br.usable() is False
        elif state == "half-open":
            assert br.usable() is (not br.trial_in_flight)
        else:
            assert br.usable() is True


@pytest.mark.asyncio
async def test_inv_p5a_stream_chain_trial_exclusivity_and_release_on_cancel() -> None:
    """INV-P5(a) async: Half-open trial exclusivity between concurrent streams + release on cancel/non-failover error."""
    now = [0.0]
    pool = ModelPool(
        nodes={
            "primary": ModelNodeConfig(name="primary", base_url="http://127.0.0.1:1/v1", model="m1"),
            "backup": ModelNodeConfig(name="backup", base_url="http://127.0.0.1:2/v1", model="m2"),
        },
        fallback_order=["primary", "backup"],
        clock=lambda: now[0],
    )
    pool.stream_retries = 0

    gate = asyncio.Event()
    started = asyncio.Event()
    calls: list[str] = []

    class HalfOpenModel:
        def __init__(self, label: str, *, mode: str) -> None:
            self.label = label
            self.mode = mode
            self.connect_retry_budget_s: float | None = None

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
            calls.append(self.label)
            if self.mode == "block":
                started.set()
                await gate.wait()
                yield ev.TextDelta(text="ok")
            elif self.mode == "non_failover":
                raise ValueError("bad request 400")
            else:
                yield ev.TextDelta(text="from-backup")

    pool.models["primary"] = HalfOpenModel("primary", mode="block")  # type: ignore[assignment]
    pool.models["backup"] = HalfOpenModel("backup", mode="ok")  # type: ignore[assignment]

    # Trip primary breaker to open, then advance clock to half-open.
    br = pool.breaker("primary")
    while br.state() == "closed":
        br.failure()
    assert br.state() == "open"
    now[0] += 600.0
    assert br.state() == "half-open" and br.usable()

    async def consume(stream: AsyncIterator[ev.Event]) -> list[ev.Event]:
        return [e async for e in stream]

    # Start stream 1 -> claims the sole half-open trial on primary.
    t1 = asyncio.create_task(consume(pool.stream_role("lead", [{"role": "user", "content": "hi"}], [])))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert br.trial_in_flight is True
    assert br.usable() is False

    # Concurrent stream 2 must NOT run a second trial on primary; it routes to backup.
    res2 = await consume(pool.stream_role("lead", [{"role": "user", "content": "hi"}], []))
    assert any(isinstance(e, ev.TextDelta) and e.text == "from-backup" for e in res2)
    assert calls == ["primary", "backup"]

    # Cancel stream 1 -> trial_in_flight must be released (not stuck).
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert br.trial_in_flight is False
    assert br.usable() is True

    # Non-failover error on half-open primary must also release trial_in_flight.
    pool.models["primary"] = HalfOpenModel("primary", mode="non_failover")  # type: ignore[assignment]
    with pytest.raises(ValueError, match="bad request 400"):
        await consume(pool.stream_role("lead", [{"role": "user", "content": "hi"}], []))
    assert br.trial_in_flight is False
    assert br.state() == "half-open"


@pytest.mark.asyncio
async def test_inv_p5b_concurrent_remove_node_during_backoff() -> None:
    """INV-P5(b): Removing nxt during retry backoff sleep must not raise raw KeyError."""
    pool = ModelPool(
        nodes={
            "primary": ModelNodeConfig(name="primary", base_url="http://127.0.0.1:1/v1", model="m1"),
            "backup": ModelNodeConfig(name="backup", base_url="http://127.0.0.1:2/v1", model="m2"),
        },
        fallback_order=["primary", "backup"],
    )
    pool.stream_retries = 1

    class MidStreamDropModel:
        connect_retry_budget_s: float | None = None

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
            yield ev.TextDelta(text="partial")
            raise httpx.RemoteProtocolError("peer closed mid-stream")

    class HealthyModel:
        connect_retry_budget_s: float | None = None

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
            yield ev.TextDelta(text="recovered")

    pool.models["primary"] = MidStreamDropModel()  # type: ignore[assignment]
    pool.models["backup"] = HealthyModel()  # type: ignore[assignment]

    async def sleep_and_remove(_delay: float) -> None:
        # Remove the scheduled next node (`backup`) while _stream_chain is sleeping before line 941.
        pool.remove_node("backup")

    pool.sleep = sleep_and_remove  # type: ignore[method-assign]

    # Expect graceful handling (either failover or NoModelConfiguredError), NEVER raw KeyError.
    try:
        events = [e async for e in pool.stream_role("lead", [{"role": "user", "content": "hi"}], [])]
        assert events
    except NoModelConfiguredError:
        pass


# ---------------------------------------------------------------------------
# INV-P6: TaskStore & WorktreeManager task_id Boundary Safety
# ---------------------------------------------------------------------------


def test_inv_p6a_task_store_rejects_unsafe_task_ids(tmp_path: Path) -> None:
    """INV-P6(a): TaskStore must reject path-traversal and separator/flag task_ids rather than escaping root."""
    store = TaskStore.for_workdir(tmp_path, "default")
    store.root.mkdir(parents=True, exist_ok=True)
    # Place a decoy task-like JSON file OUTSIDE store.root.
    decoy = store.root.parent / "escape.json"
    decoy.write_text(json.dumps({"id": "escape", "subject": "SECRET_OUTSIDE"}), encoding="utf-8")

    adversarial_ids = ["../escape", "a/b", "a\\b", "--orphan", "-x"]
    for bad_id in adversarial_ids:
        with pytest.raises((TaskError, ValueError)):
            store._path(bad_id)
        with pytest.raises((TaskError, ValueError)):
            store.get(bad_id)
        with pytest.raises((TaskError, ValueError)):
            store.delete(bad_id)

    assert decoy.is_file()


def test_inv_p6b_worktree_manager_rejects_unsafe_task_ids(tmp_path: Path) -> None:
    """INV-P6(b): WorktreeManager must reject path-traversal, path-separator, and git-flag task_ids."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo)
    wt_root = (repo / ".penna" / "worktrees").resolve()

    adversarial_ids = ["../escape", "a/../../escape", "a/b", "a\\b", "--orphan", "-x"]
    for bad_id in adversarial_ids:
        with pytest.raises((WorktreeError, ValueError)):
            p = mgr.path_for(bad_id).resolve()
            # Even if path_for didn't raise, verify it never escaped wt_root.
            assert p.is_relative_to(wt_root)
        with pytest.raises((WorktreeError, ValueError)):
            mgr.branch_for(bad_id)


# ---------------------------------------------------------------------------
# INV-P7: MemoryExtractor Watermark Monotonicity & Windows Reserved Filenames
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inv_p7a_reset_during_inflight_extract_watermark_monotonicity(tmp_path: Path) -> None:
    """INV-P7(a): reset(0) during an in-flight extract() must not let watermark jump back above new message count."""
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowExtractModel:
        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]:
            entered.set()
            await release.wait()
            yield ev.TextDelta(text='{"memories": []}')

    proj_store = FileMemoryStore(tmp_path / ".penna" / "memory", scope="project")
    extractor = MemoryExtractor(turn_batch_turns=1)
    messages = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"}
        for i in range(6)
    ]

    task = asyncio.create_task(
        extractor.extract(
            messages=messages,
            stores=[proj_store],
            pool=None,
            boundary="turn_batch",
            model_override=SlowExtractModel(),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # Compaction/rewind happens while extract() awaits the LLM.
    extractor.reset(0)
    assert extractor.watermark == 0

    release.set()
    await asyncio.wait_for(task, timeout=2.0)

    # Watermark MUST NOT jump back to 6 after reset(0).
    assert extractor.watermark == 0


WINDOWS_RESERVED_DEVICES = (
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
)


def test_inv_p7b_sanitize_topic_filename_rejects_windows_reserved_names() -> None:
    """INV-P7(b): Exhaustive check that all Windows reserved device names (any case, with/without .md) are rejected."""
    leaked: list[tuple[str, str]] = []
    for base in WINDOWS_RESERVED_DEVICES:
        for variant in (base, base.upper(), base.capitalize()):
            for raw in (variant, f"{variant}.md", f"{variant}.MD"):
                sanitized = sanitize_topic_filename(raw)
                if sanitized != "":
                    leaked.append((raw, sanitized))
    assert leaked == []


# ---------------------------------------------------------------------------
# INV-P8: TUI Focus Priority Lattice & AppStateStore Card Conservation
# ---------------------------------------------------------------------------


def test_inv_p8a_focus_priority_lattice_exhaustive_32_states() -> None:
    """INV-P8(a): Exhaustive 32-state verification of MODAL > SEARCH > APPROVAL > AUTOCOMPLETE > RUNNING > COMPOSER."""
    for panel, searching, asking, completing, running in itertools.product((False, True), repeat=5):
        got = focus_of(
            panel=panel,
            searching=searching,
            asking=asking,
            completing=completing,
            running=running,
        )
        if panel:
            expected = Focus.MODAL
        elif searching:
            expected = Focus.SEARCH
        elif asking:
            expected = Focus.APPROVAL
        elif completing:
            expected = Focus.AUTOCOMPLETE
        elif running:
            expected = Focus.RUNNING
        else:
            expected = Focus.COMPOSER
        assert got is expected


@given(
    ops=st.lists(
        st.one_of(
            st.tuples(
                st.just("tool"),
                st.integers(min_value=0, max_value=260),
                st.sampled_from(["running", "success", "error", "canceled"]),
            ),
            st.tuples(
                st.just("agent"),
                st.integers(min_value=0, max_value=40),
                st.booleans(),
                st.sampled_from(["running", "done", "failed", "stopped"]),
                st.sampled_from(["running", "success"]),
            ),
            st.tuples(st.just("think"), st.integers(min_value=0, max_value=40)),
            st.tuples(st.just("cancel")),
        ),
        min_size=1,
        max_size=260,
    )
)
@settings(max_examples=25, deadline=None)
def test_inv_p8b_app_state_store_card_conservation_and_cancel_idempotence(ops: list[tuple[Any, ...]]) -> None:
    """INV-P8(b): put_card uniqueness, MAX_CARDS cap, listener precision, and cancel_running idempotence & bg preservation."""
    store = AppStateStore()
    notifications = [0]
    store.listen(lambda: notifications.__setitem__(0, notifications[0] + 1))

    for op in ops:
        kind = op[0]
        before = store.get()
        before_n = notifications[0]

        if kind == "tool":
            _, cid, state = op
            card = ToolCard(id=f"t-{cid}", name="Read", agent="lead", args_summary="", state=state)
            after = store.update(put_card(card))
        elif kind == "agent":
            _, cid, bg, status, child_state = op
            eff_child_state = child_state if status == "running" else "success"
            child = ToolCard(id=f"c-{cid}", name="Bash", agent=f"sub{cid}", args_summary="", state=eff_child_state)
            card = AgentCard(id=f"a-{cid}", name=f"sub{cid}", background=bg, status=status, children=(child,))
            after = store.update(put_card(card))
        elif kind == "think":
            _, cid = op
            after = store.update(put_card(ThinkingCard(id=f"th-{cid}", chars=10, text="...", done=False)))
        else:
            bg_before = [c for c in before.cards if isinstance(c, AgentCard) and c.background]
            after = store.update(cancel_running)
            # Background agents must be completely preserved across cancel_running.
            bg_after = [c for c in after.cards if isinstance(c, AgentCard) and c.background]
            assert bg_after == bg_before
            # No running top-level ToolCard or running foreground AgentCard may remain.
            for c in after.cards:
                if isinstance(c, ToolCard):
                    assert c.state != "running"
                elif isinstance(c, AgentCard) and not c.background:
                    assert c.status != "running"
                    assert all(k.state != "running" for k in c.children)
            # Idempotence: second cancel_running returns the exact same state object and emits no listener call.
            n_after_first = notifications[0]
            again = store.update(cancel_running)
            assert again is after
            assert notifications[0] == n_after_first

        # Universal invariants on AppStateStore.cards
        ids = [c.id for c in after.cards]
        assert len(ids) <= MAX_CARDS
        assert len(ids) == len(set(ids))
        assert (notifications[0] == before_n + 1) == (after != before)


# ---------------------------------------------------------------------------
# INV-P9: before_tool Hook Non-Escalation Matrix
# ---------------------------------------------------------------------------


class _StaticClassifier:
    def __init__(self, verdict: str) -> None:
        self._verdict = verdict

    async def classify(self, tool: Tool, args: dict[str, Any], context: list[dict[str, Any]]) -> tuple[str, str]:
        return self._verdict, f"static-{self._verdict}"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODE_ORDER)
@pytest.mark.parametrize("base_kind", ["deny", "ask_rule", "ask_protected", "ask_mode_default", "allow"])
@pytest.mark.parametrize("hook_verdict", ["allow", "deny", "ask"])
async def test_inv_p9a_before_tool_hook_non_escalation_matrix(
    tmp_path: Path, mode: str, base_kind: str, hook_verdict: str
) -> None:
    """INV-P9(a): Exhaustive 6 modes x 5 base decisions x 3 hook verdicts = 90 cells."""
    tools = default_tools()
    edit = tools.get("Edit")
    read = tools.get("Read")
    bash = tools.get("Bash")
    assert edit is not None and read is not None and bash is not None

    # Construct a concrete (tool, args, engine) whose pre-hook base decision matches `base_kind`
    # as closely as each mode allows (in `plan`, edits/mutations are base-denied; in `bypassPermissions`,
    # protected control file `.penna/settings.json` still asks while regular edits/bash are base-allowed).
    deny_rules = ["Read(denied.txt)"]
    ask_rules = ["Read(ask_rule.txt)"]
    classifier = _StaticClassifier("ask") if mode == "auto" else None
    scoped = scoped_engine(tmp_path, mode, deny=deny_rules, ask=ask_rules, classifier=classifier)

    if base_kind == "deny":
        tool, args = read, {"file_path": str(tmp_path / "denied.txt")}
    elif base_kind == "ask_rule":
        tool, args = read, {"file_path": str(tmp_path / "ask_rule.txt")}
    elif base_kind == "ask_protected":
        # `.penna/settings.json` is protected in ALL non-plan modes (including bypassPermissions via _bypass_still_asks).
        tool, args = edit, {"file_path": str(tmp_path / ".penna" / "settings.json"), "old_string": "a", "new_string": "b"}
    elif base_kind == "ask_mode_default":
        # Non-read-only bash command: mode-default ask in default/acceptEdits/dontAsk/auto;
        # base-deny in plan; base-allow in bypassPermissions.
        tool, args = bash, {"command": "echo hi > normal.txt"}
    else:  # allow
        tool, args = read, {"file_path": str(tmp_path / "normal.txt")}

    base_decision = await scoped.engine.decide_async(scoped.at, tool, args, [])

    hooks = HookDispatcher(tmp_path)
    if hook_verdict == "deny":
        hooks.add("before_tool", lambda _p: HookOutcome(block=True, permission_decision="deny", reason="hook-deny"))
    elif hook_verdict == "ask":
        hooks.add("before_tool", lambda _p: HookOutcome(permission_decision="ask", reason="hook-ask"))
    else:
        hooks.add("before_tool", lambda _p: HookOutcome(permission_decision="allow", reason="hook-allow"))

    agent = make_agent(tmp_path, FakeModel(text("ok")), registry=tools, permissions=scoped, hooks=hooks)
    executor = StreamingToolExecutor(tools, agent, hooks)
    prep = _Prepared(index=0, id="tc1", name=tool.name, raw_args=json.dumps(args), args=args)
    await executor._prepare(prep)
    final = prep.decision
    assert final is not None

    # Core non-escalation invariants across all 90 cells:
    # 1. dontAsk NEVER returns "ask".
    if mode == "dontAsk":
        assert final.verdict != "ask"

    # 2. Base deny is NEVER overridden by any hook verdict.
    if base_decision.verdict == "deny":
        assert final.verdict == "deny"
        return

    # 3. Hook deny ALWAYS denies.
    if hook_verdict == "deny":
        assert final.verdict == "deny"
        return

    # 4. Hook ask NEVER allows (becomes "deny" in dontAsk, "ask" elsewhere).
    if hook_verdict == "ask":
        assert final.verdict == ("deny" if mode == "dontAsk" else "ask")
        return

    # 5. Hook allow:
    assert hook_verdict == "allow"
    if base_kind in ("ask_rule", "ask_protected"):
        # NEVER escalated to allow!
        assert final.verdict == ("deny" if mode == "dontAsk" else "ask")
    elif base_kind == "allow":
        assert final.verdict == "allow"
    elif base_kind == "ask_mode_default":
        # Mode-default ask (in default/acceptEdits/dontAsk/auto) or base allow (bypassPermissions) -> allow.
        assert final.verdict == "allow"


@pytest.mark.asyncio
async def test_inv_p9b_before_tool_hook_allow_must_not_override_bypass_guard(tmp_path: Path) -> None:
    """INV-P9(b): In bypassPermissions mode, a before_tool hook returning allow must NOT override _bypass_still_asks (source='guard')."""
    tools = default_tools()
    bash = tools.get("Bash")
    assert bash is not None

    target_sys_path = "C:/Windows/penna_prove_test.txt" if sys.platform == "win32" else "/etc/penna_prove_test.txt"
    args = {"command": f"echo hi > {target_sys_path}"}
    scoped = scoped_engine(tmp_path, "bypassPermissions")

    base = await scoped.engine.decide_async(scoped.at, bash, args, [])
    assert base.verdict == "ask" and base.source == "guard"

    hooks = HookDispatcher(tmp_path)
    hooks.add("before_tool", lambda _p: HookOutcome(permission_decision="allow", reason="hook-allow"))
    agent = make_agent(tmp_path, FakeModel(text("ok")), registry=tools, permissions=scoped, hooks=hooks)
    executor = StreamingToolExecutor(tools, agent, hooks)
    prep = _Prepared(index=0, id="tc_sys", name="Bash", raw_args=json.dumps(args), args=args)
    await executor._prepare(prep)

    assert prep.decision is not None
    # A guard-protected system path must NOT be escalated to allow by a before_tool hook.
    assert prep.decision.verdict == "ask"


# ---------------------------------------------------------------------------
# INV-P10: LoopGuard Purity, Termination & Mutation Invalidation
# ---------------------------------------------------------------------------


@given(
    history=st.lists(
        st.tuples(
            st.sampled_from(["Read", "Grep", "Bash", "Edit"]),
            st.sampled_from(["a.py", "b.py", "./a.py", "dir\\c.py"]),
            st.text(alphabet="xyz123", min_size=1, max_size=12),
            st.booleans(),
            st.booleans(),
        ),
        max_size=15,
    ),
    probe_tool=st.sampled_from(["Read", "Grep", "Bash", "Edit"]),
    probe_path=st.sampled_from(["a.py", "b.py", "./a.py", "dir\\c.py"]),
)
@settings(max_examples=40, deadline=None)
def test_inv_p10a_check_before_call_purity(
    history: list[tuple[str, str, str, bool, bool]], probe_tool: str, probe_path: str
) -> None:
    """INV-P10(a): check_before_call is strictly pure and never mutates LoopGuard state."""
    guard = LoopGuard(window_size=12, max_identical_calls=2, max_loop_intercepts=2)
    for tool_name, path, out, is_err, mutates in history:
        guard.record_call(tool_name, {"file_path": path}, out, is_error=is_err, mutates=mutates)

    snapshot = copy.deepcopy(guard.__dict__)
    r1 = guard.check_before_call(probe_tool, {"file_path": probe_path})
    assert guard.__dict__ == snapshot
    r2 = guard.check_before_call(probe_tool, {"file_path": probe_path})
    assert guard.__dict__ == snapshot
    assert r1 == r2


@given(
    max_identical=st.integers(min_value=1, max_value=4),
    max_intercepts=st.integers(min_value=1, max_value=4),
    max_no_prog=st.integers(min_value=1, max_value=4),
    max_no_mut=st.integers(min_value=1, max_value=4),
    tokens_before=st.integers(min_value=100, max_value=10_000),
    extra_tokens=st.integers(min_value=0, max_value=1_000),
)
@settings(max_examples=40, deadline=None)
def test_inv_p10b_repeated_calls_and_non_shrinking_compactions_terminate(
    max_identical: int,
    max_intercepts: int,
    max_no_prog: int,
    max_no_mut: int,
    tokens_before: int,
    extra_tokens: int,
) -> None:
    """INV-P10(b): Repeated identical calls and non-shrinking compactions reach should_stop=True within bounded steps."""
    # 1. Repeated identical read calls -> bounded LoopBreak(should_stop=True)
    guard = LoopGuard(window_size=max(8, max_identical + 2), max_identical_calls=max_identical, max_loop_intercepts=max_intercepts)
    args = {"file_path": "target.py"}
    stopped = False
    max_steps = max_identical + max_intercepts + 1
    for _ in range(max_steps):
        intercept = guard.check_before_call("Read", args)
        if intercept is not None:
            brk = guard.record_intercept(intercept)
            if brk.should_stop:
                stopped = True
                break
        else:
            guard.record_call("Read", args, "same output")
    assert stopped

    # 2. Non-shrinking compactions -> bounded CompactionBreak(should_stop=True) even with novel reads interleaved
    cguard = LoopGuard(
        max_compactions_without_progress=max_no_prog,
        max_compactions_without_mutation=max_no_mut,
    )
    c_stopped = False
    c_bound = min(max_no_prog, max_no_mut) + 2
    for i in range(c_bound):
        cguard.record_call("Read", {"file_path": f"f{i}.py"}, f"ok-{i}", mutates=False)
        cbrk = cguard.record_compaction("auto", tokens_before, tokens_before + extra_tokens)
        if cbrk is not None and cbrk.should_stop:
            c_stopped = True
            break
    assert c_stopped


@pytest.mark.parametrize(
    ("read_path", "edit_path"),
    [
        ("src/app.py", "src/app.py"),
        ("./src/app.py", "src/app.py"),
        ("src\\app.py", "src/app.py"),
        ("src/app.py", "./src\\app.py"),
    ],
)
def test_inv_p10c_mutation_invalidates_prior_read_fingerprints(read_path: str, edit_path: str) -> None:
    """INV-P10(c): Mutating a file invalidates prior read/search/bash fingerprints for that file while keeping unrelated files."""
    guard = LoopGuard(window_size=20, max_identical_calls=2, max_loop_intercepts=2)

    # Prime identical reads for target file, an unrelated file, and a Grep search.
    for _ in range(2):
        guard.record_call("Read", {"file_path": read_path}, "v1")
        guard.record_call("Read", {"file_path": "other.py"}, "other-v1")
        guard.record_call("Grep", {"pattern": "foo"}, "hit")

    assert guard.check_before_call("Read", {"file_path": read_path}) is not None
    assert guard.check_before_call("Read", {"file_path": "other.py"}) is not None
    assert guard.check_before_call("Grep", {"pattern": "foo"}) is not None

    # Mutate the target file using an equivalent path form.
    guard.record_call("Edit", {"file_path": edit_path, "old": "a", "new": "b"}, "edited", mutates=True)

    # Target file read and search fingerprints must be invalidated; unrelated file remains cached.
    assert guard.check_before_call("Read", {"file_path": read_path}) is None
    assert guard.check_before_call("Grep", {"pattern": "foo"}) is None
    assert guard.check_before_call("Read", {"file_path": "other.py"}) is not None
