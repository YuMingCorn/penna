"""Integration and unit tests for Wave 2: task runner, steering hooks, and Hub-and-Spoke subagents."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from penna.config.defaults import set_constant_overrides
from penna.context.session import PROCESS_ID, Session, SessionLayout
from penna.context.session_inbox import InboxItem
from penna.permission.checkpoint import Checkpoint, CheckpointManager
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.core.hooks import HookOutcome
from penna.runtime.core.loop import inject_turn_inputs, query
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.runtime.subagent.messaging import (
    cleanup_clean_worktree,
    format_priority_notices,
    get_handle,
    make_ask_lead_tool,
    subagent_barrier,
    subagent_send,
    subagent_stop_handle,
    tombstone_worktree_owner,
)
from penna.runtime.subagent.policy import escape_subagent_control_tags
from penna.runtime.subagent.registry import (
    DONE,
    IDLE,
    KEEP_FINISHED,
    STOPPED,
    AgentRegistry,
)
from penna.task.runner import (
    BackgroundTaskRunner,
    InvalidTaskTransitionError,
    NoticePriority,
)
from penna.task.worktree import MergeResult, WorktreeManager
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.worktree import merge_tool
from penna.utils import events as ev


class _ScriptedModel:
    """Minimal scripted model emitting deterministic text or tool call turns."""

    def __init__(
        self,
        steps: list[Callable[[list[dict[str, Any]], int], list[ev.Event]] | list[ev.Event]],
        *,
        name: str = "fake-model",
    ) -> None:
        self._steps = list(steps)
        self.name = name
        self.calls: list[list[dict[str, Any]]] = []
        self._idx = 0

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AsyncIterator[ev.Event]:
        _ = tools
        idx = self._idx
        self._idx += 1
        self.calls.append([dict(m) for m in messages])
        if idx >= len(self._steps):
            items: list[ev.Event] = [
                ev.TextDelta(text="done"),
                ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                ev.StreamDone(finish_reason="stop"),
            ]
        else:
            step = self._steps[idx]
            items = step(messages, idx) if callable(step) else list(step)
        for item in items:
            yield item


class _AsyncScriptedModel:
    """Scripted model whose step callbacks can await synchronization gates."""

    def __init__(
        self,
        step_fn: Callable[[list[dict[str, Any]], int], AsyncIterator[ev.Event]],
        *,
        name: str = "async-model",
    ) -> None:
        self._step_fn = step_fn
        self.name = name
        self.calls: list[list[dict[str, Any]]] = []
        self._idx = 0

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AsyncIterator[ev.Event]:
        _ = tools
        idx = self._idx
        self._idx += 1
        self.calls.append([dict(m) for m in messages])
        async for item in self._step_fn(messages, idx):
            yield item


def _tool_call_events(call_id: str, name: str, args: dict[str, object]) -> list[ev.Event]:
    return [
        ev.ToolCallStart(index=0, id=call_id, name=name),
        ev.ToolCallArgsDelta(index=0, text=json.dumps(args)),
        ev.Usage(prompt_tokens=10, completion_tokens=8, total_tokens=18),
        ev.StreamDone(finish_reason="tool_calls"),
    ]


def _text_events(text: str) -> list[ev.Event]:
    return [
        ev.TextDelta(text=text),
        ev.Usage(prompt_tokens=12, completion_tokens=6, total_tokens=18),
        ev.StreamDone(finish_reason="stop"),
    ]


def _make_lead(
    tmp_path: Path,
    model: _ScriptedModel | _AsyncScriptedModel,
    *,
    persist: bool = True,
    mode: str = "bypassPermissions",
    max_turns: int = 10,
    enable_subagents: bool = True,
    token_budget: int | str = "auto",
    guards: dict[str, bool] | None = None,
) -> tuple[Agent, Session]:
    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True, exist_ok=True)
    wal_dir = tmp_path / "sessions"
    wal_dir.mkdir(parents=True, exist_ok=True)
    layout = SessionLayout.for_new_bundle(wal_dir, "lead_test")
    session = Session(layout.wal_path, persist=persist, workdir=workdir, layout=layout)
    if persist:
        session.acquire_controller("cli")
    services = RuntimeServices.minimal(workdir, model)
    if isinstance(token_budget, int):
        cfg = RunConfig(mode=mode, max_turns=max_turns, deny_asks=True, token_budget=token_budget, guards=guards or {})
    else:
        cfg = RunConfig(mode=mode, max_turns=max_turns, deny_asks=True, guards=guards or {})
    agent = Agent.create(workdir, model, session, config=cfg, services=services)
    if enable_subagents:
        agent.enable_subagents(max_turns=max_turns)
    return agent, session


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _read_wal_records(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj_val = json.loads(line)
            if isinstance(obj_val, dict):
                rows.append(obj_val)
    return rows


def test_inbox_wal_records_include_committed_offset(tmp_path: Path) -> None:
    wal = tmp_path / "audit.jsonl"
    sess = Session(wal, persist=True, workdir=tmp_path)
    try:
        i1 = sess.enqueue_inbox("first")
        i2 = sess.enqueue_inbox("second")
        claimed = sess.claim_inbox_head_steer(max_items=1)
        assert [c.seq for c in claimed] == [i1.seq]
        sess.release_inbox([i1.seq])
        sess.claim_inbox_head_steer(max_items=1)
        sess.ack_inbox([i1.seq])
        sess.cancel_inbox([i2.seq], reason="done")
        sess.flush()
    finally:
        sess.close()

    records = [r for r in _read_wal_records(wal) if str(r.get("kind", "")).startswith("inbox_")]
    by_kind: dict[str, list[dict[str, object]]] = {}
    for rec in records:
        by_kind.setdefault(str(rec["kind"]), []).append(rec)
    assert by_kind["inbox_enqueued"][0]["committed_offset"] == 0
    assert by_kind["inbox_claimed"][0]["committed_offset"] == 0
    assert by_kind["inbox_released"][0]["committed_offset"] == 0
    assert by_kind["inbox_acked"][0]["committed_offset"] == i1.seq
    assert by_kind["inbox_cancelled"][0]["committed_offset"] == i2.seq


def test_escape_subagent_control_tags_covers_all_mailbox_tags() -> None:
    tags = [
        "system-reminder",
        "task-reminder",
        "after-tool-hook",
        "user-steering",
        "background-task-done",
        "assigned-task",
        "lead-message",
        "subagent-question",
        "barrier-resolved",
        "subagent-escalation",
        "user-prompt-submit-hook",
        "user-shell-command",
    ]
    payload = " ".join(f"<{t} x='1'>hi</{t}>" for t in tags)
    escaped = escape_subagent_control_tags(payload)
    for t in tags:
        assert f"<{t}" not in escaped
        assert f"</{t}>" not in escaped
        assert f"&lt;{t}" in escaped
        assert f"&lt;/{t}>" in escaped


def test_loop_guard_export_import_and_cross_wake_steering() -> None:
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    guard.record_call("Read", {"file_path": "a.py"}, "content", is_error=False)
    guard.record_call("Read", {"file_path": "a.py"}, "content", is_error=False)
    guard.on_turn_completed()
    snapshot = guard.export_state()

    restored = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    restored.import_state(snapshot)
    assert restored.export_state() == snapshot

    restored.reset_progress_on_steering(preserve_cross_wake=True)
    after_sub_steer = restored.export_state()
    assert after_sub_steer["window"] == snapshot["window"]

    restored.reset_progress_on_steering(preserve_cross_wake=False)
    after_lead_steer = restored.export_state()
    assert after_lead_steer["window"] == []


@pytest.mark.asyncio
async def test_inner_steering_hooks_allow_block_ack_release_and_checkpoint_reset(tmp_path: Path) -> None:
    acked: list[str] = []
    returned: list[str] = []
    steered_once = [False]
    cp_snapshots: list[str] = []

    class _FakeCheckpoints(CheckpointManager):
        @property
        def disabled_reason(self) -> str:
            return ""

        def snapshot(
            self,
            label: str = "",
            turn: int = 0,
            *,
            undo: bool = False,
            msg_index: int | None = None,
            epoch: int = 0,
        ) -> Checkpoint | None:
            _ = (turn, undo, msg_index, epoch)
            cp_snapshots.append(label)
            return None

    async def write_like(_args: dict[str, object], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput("wrote")

    model = _ScriptedModel([
        _tool_call_events("c1", "FakeWrite", {"p": "a"}),
        _tool_call_events("c2", "FakeWrite", {"p": "b"}),
        _text_events("all set"),
    ])
    agent, session = _make_lead(tmp_path / "allow", model, enable_subagents=False)
    try:
        agent.services.checkpoints = _FakeCheckpoints(agent.scope.workdir)
        agent.scope.tools.add(Tool("FakeWrite", "write", obj({"p": {"type": "string"}}, ["p"]), write_like, kind="edit", read_only=False, auto_allow=True))

        def _steer() -> list[str]:
            if not steered_once[0]:
                steered_once[0] = True
                return ["switch to beta"]
            return []

        agent.scope.steer = _steer
        agent.scope.steer_ack = acked.extend
        agent.scope.steer_return = returned.extend

        async def _ups_hook(payload: dict[str, object]) -> HookOutcome | None:
            prompt = str(payload.get("prompt") or "")
            if "switch to beta" in prompt:
                return HookOutcome(additional_context="beta-hook-ctx")
            return None

        agent.services.hooks.add("user_prompt_submit", _ups_hook, name="ctx_hook")
        events: list[ev.Event] = []
        async for e in query("initial alpha", agent):
            events.append(e)

        assert acked == ["switch to beta"]
        assert returned == []
        assert any(isinstance(e, ev.SteeringInjected) and e.text == "switch to beta" for e in events)
        joined = json.dumps(session.messages, ensure_ascii=False)
        assert "<user-steering>" in joined
        assert "beta-hook-ctx" in joined
        assert "<user-prompt-submit-hook>" in joined
        assert any("switch to beta" in lbl for lbl in cp_snapshots)
    finally:
        session.close()

    blocked_acked: list[str] = []
    block_steered = [False]
    model2 = _ScriptedModel([_text_events("initial answer")])
    agent2, session2 = _make_lead(tmp_path / "block", model2, enable_subagents=False)
    try:
        def _steer2() -> list[str]:
            if not block_steered[0]:
                block_steered[0] = True
                return ["forbidden steer"]
            return []

        agent2.scope.steer = _steer2
        agent2.scope.steer_ack = blocked_acked.extend

        async def _block_hook(payload: dict[str, object]) -> HookOutcome | None:
            if "forbidden steer" in str(payload.get("prompt") or ""):
                return HookOutcome(block=True, reason="policy denied")
            return None

        agent2.services.hooks.add("user_prompt_submit", _block_hook, name="block_hook")
        events2 = [e async for e in query("hello", agent2)]
        assert blocked_acked == ["forbidden steer"]
        assert "forbidden steer" not in json.dumps(session2.messages, ensure_ascii=False)
        assert any(isinstance(e, ev.Notice) and "policy denied" in e.text for e in events2)
        assert len(model2.calls) == 1
    finally:
        session2.close()


@pytest.mark.asyncio
async def test_runner_priority_mailbox_join_barrier_and_tombstone() -> None:
    runner = BackgroundTaskRunner()
    events: dict[str, asyncio.Event] = {"a": asyncio.Event(), "b": asyncio.Event()}

    async def _job(key: str) -> str:
        await events[key].wait()
        return f"result-{key}"

    rec_a = await runner.submit("sub-a", lambda: _job("a"), agent_name="sub1", owner="lead")
    rec_b = await runner.submit("sub-b", lambda: _job("b"), agent_name="sub2", owner="lead")

    resolved_summaries: list[str] = []
    barrier = runner.register_barrier(
        "lead",
        [rec_a.id, rec_b.id],
        on_resolved=lambda _b, s: resolved_summaries.append(s),
    )
    assert not barrier.resolved
    assert len(runner.active_barriers("lead")) == 1

    runner.enqueue_question("lead", rec_a.id, "sub1", "need clarification?")
    assert runner.highest_notice_priority("lead") == NoticePriority.P2_QUESTION
    assert runner.has_notices("lead", min_priority=NoticePriority.P2_QUESTION)

    events["a"].set()
    await asyncio.sleep(0.05)
    assert rec_a.state == "completed"
    drained_mid = runner.drain_priority_notices("lead")
    assert [n.kind for n in drained_mid] == ["question"]
    assert not barrier.resolved

    events["b"].set()
    await asyncio.sleep(0.05)
    assert barrier.resolved
    assert len(resolved_summaries) == 1
    drained_end = runner.drain_priority_notices("lead")
    assert [n.kind for n in drained_end] == ["barrier_resolved"]
    assert drained_end[0].priority == NoticePriority.P3_COMPLETION

    gate_c = asyncio.Event()

    async def _job_c() -> str:
        runner.transition_to_idle(rec_c.id, reason="turn_complete", emit_notice=False)
        await gate_c.wait()
        return "ok"

    rec_c = await runner.submit("sub-c", _job_c, agent_name="sub3", owner="lead")
    await asyncio.sleep(0.02)
    assert rec_c.state == "idle"
    assert runner.mark_cancelled(rec_c.id, reason="user_cancelled")
    gate_c.set()
    assert runner.is_cancelled(rec_c.id)
    assert runner.is_cancelled("sub3")
    with pytest.raises(RuntimeError):
        runner.wake_from_idle(rec_c.id, lambda: asyncio.sleep(0, result="zombie"))


@pytest.mark.asyncio
async def test_ask_lead_idle_wal_close_cold_wake_and_ceilings(tmp_path: Path) -> None:
    set_constant_overrides({"MAX_SUBAGENT_WAKES": 2, "MAX_SUBAGENT_HOPS": 4})
    try:
        child_model = _ScriptedModel([
            _tool_call_events("q1", "Agent", {"action": "ask_lead", "question": "Which branch?"}),
            _text_events("used main branch"),
            _text_events("follow-up complete"),
        ])
        lead, lead_session = _make_lead(tmp_path, child_model, persist=True)
        try:
            agent_t = lead.scope.tools.get("Agent")
            assert agent_t is not None
            spawn_out = await agent_t.run(
                {"action": "spawn", "description": "ask test", "prompt": "check branch", "background": True},
                ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
            )
            assert not spawn_out.is_error
            rec = lead.services.background_tasks.list_records()[0]
            handle = get_handle(lead.services, rec.id)
            assert handle is not None

            deadline = time.monotonic() + 5.0
            while rec.state != "idle" and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert rec.state == "idle"
            assert rec.idle_reason == "question"
            sub_rows = [r for r in lead.services.agent_registry.snapshot(pause_eviction=True) if r.name == handle.name]
            assert sub_rows and sub_rows[0].status == IDLE

            wal_threads = [t.name for t in threading.enumerate() if t.is_alive() and handle.name in t.name]
            assert wal_threads == []

            assert lead.take_session_context() == ""
            ctx_text = format_priority_notices(lead)
            assert "<subagent-question" in ctx_text
            assert "Which branch?" in ctx_text

            ask_tool = make_ask_lead_tool(lead, handle)
            dummy_child = lead.spawn_child("checker", model=child_model)
            try:
                for bad in ("spawn", "send", "barrier", "status", "stop"):
                    res = await ask_tool.run(
                        {"action": bad, "question": "nope"},
                        ToolContext(workdir=lead.scope.workdir, agent_name="checker", jobs=lead.services.jobs, emit=lambda _e: None, agent=dummy_child, session=dummy_child.scope.session),
                    )
                    assert res.is_error
            finally:
                dummy_child.scope.session.close()

            send_out = await subagent_send(lead, handle.name, "Use main branch.")
            assert not send_out.is_error
            deadline = time.monotonic() + 5.0
            while (rec.state != "idle" or rec.idle_reason != "turn_complete") and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert rec.state == "idle"
            assert rec.idle_reason == "turn_complete"
            assert handle.wake_count == 1
            assert rec.wake_count == 1
            assert handle.hop_count == 2
            assert "Use main branch." in json.dumps(child_model.calls[1], ensure_ascii=False)

            send_out2 = await subagent_send(lead, handle.name, "Do one more check.")
            assert not send_out2.is_error
            deadline = time.monotonic() + 5.0
            while (handle.wake_count < 2 or rec.state != "idle") and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert handle.wake_count == 2
            assert rec.wake_count == 2

            send_out3 = await subagent_send(lead, handle.name, "Too many wakes")
            assert send_out3.is_error
            assert "MAX_SUBAGENT_WAKES" in send_out3.content
            esc = format_priority_notices(lead)
            assert "<subagent-escalation" in esc
        finally:
            await lead.services.aclose()
            lead_session.close()
    finally:
        set_constant_overrides({})


@pytest.mark.asyncio
async def test_worktree_retained_on_idle_cleaned_on_stop_and_merge_tombstones(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    child_model = _ScriptedModel([_text_events("no edits made")])
    lead, lead_session = _make_lead(tmp_path, child_model, persist=True)
    wt_mgr = WorktreeManager(repo)
    lead.use_worktrees(wt_mgr)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        spawn_out = await agent_t.run(
            {"action": "spawn", "description": "wt retain", "prompt": "inspect", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not spawn_out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None and handle.wt is not None

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"
        assert handle.wt.path.exists()

        stop_out = await subagent_stop_handle(lead, handle.name)
        assert not stop_out.is_error
        assert not handle.wt.path.exists()
        assert handle.tombstoned
        assert lead.services.background_tasks.is_cancelled(handle.task_id)

        spawn_out2 = await agent_t.run(
            {"action": "spawn", "description": "wt merge", "prompt": "inspect 2", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not spawn_out2.is_error
        rec2 = lead.services.background_tasks.list_records()[-1]
        handle2 = get_handle(lead.services, rec2.id)
        assert handle2 is not None and handle2.wt_id
        assert tombstone_worktree_owner(lead.services, handle2.wt_id)
        assert handle2.tombstoned
        assert lead.services.background_tasks.is_cancelled(handle2.task_id)
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_cancel_supervision_tree_cancels_tasks_barriers_inbox_and_blocks_zombies(tmp_path: Path) -> None:
    gate = asyncio.Event()

    async def _slow_step(messages: list[dict[str, Any]], idx: int) -> AsyncIterator[ev.Event]:
        _ = (messages, idx)
        await gate.wait()
        yield ev.TextDelta(text="never")

    slow = _AsyncScriptedModel(_slow_step, name="slow-model")
    lead, lead_session = _make_lead(tmp_path, slow, persist=True)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "slow worker", "prompt": "wait forever", "background": True},
            ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None

        b_out = subagent_barrier(lead, [rec.id])
        assert not b_out.is_error
        assert len(lead.services.background_tasks.active_barriers(lead.scope.task_owner)) == 1

        enq1 = lead_session.enqueue_inbox("draft one")
        enq2 = lead_session.enqueue_inbox("draft two")

        cancelled_items = await lead.cancel_supervision_tree(reason="user_cancelled")
        assert [c.seq for c in cancelled_items if isinstance(c, InboxItem)] == [enq1.seq, enq2.seq]
        assert lead.services.background_tasks.is_cancelled(rec.id)
        assert lead.services.background_tasks.is_cancelled(handle.name)
        assert lead.services.background_tasks.active_barriers(lead.scope.task_owner) == ()
        assert handle.tombstoned
        assert lead.services.agent_registry.is_tombstoned(handle.name)

        send_after = await subagent_send(lead, handle.name, "wake zombie?")
        assert send_after.is_error
        lead_session.repair()
    finally:
        gate.set()
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_back_to_back_pending_inbox_rewake_transitions_cleanly_with_exact_wake_count(tmp_path: Path) -> None:
    turn1_entered = asyncio.Event()
    turn1_release = asyncio.Event()

    async def _step(messages: list[dict[str, Any]], idx: int) -> AsyncIterator[ev.Event]:
        _ = messages
        if idx == 0:
            turn1_entered.set()
            await turn1_release.wait()
            for item in _text_events("turn 1 done"):
                yield item
            return
        for item in _text_events(f"wake {idx} done"):
            yield item

    model = _AsyncScriptedModel(_step, name="rewake-model")
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "rewake", "prompt": "start", "background": True},
            ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None

        await asyncio.wait_for(turn1_entered.wait(), timeout=3.0)
        assert handle.active_session is not None
        handle.active_session.enqueue_inbox(
            "queued while running",
            source="lead",
            sender="lead",
            workspace_paths=("README.md",),
        )
        turn1_release.set()

        deadline = time.monotonic() + 5.0
        while (len(model.calls) < 2 or rec.state != "idle") and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert len(model.calls) == 2
        assert rec.state == "idle"
        assert rec.wake_count == 1
        assert handle.wake_count == 1
        assert "queued while running" in json.dumps(model.calls[1], ensure_ascii=False)

        send_out = await subagent_send(lead, rec.id, "second cold wake")
        assert not send_out.is_error, send_out.text
        deadline = time.monotonic() + 5.0
        while (len(model.calls) < 3 or rec.state != "idle") and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert len(model.calls) == 3
        assert rec.state == "idle"
        assert rec.wake_count == 2
        assert handle.wake_count == 2
    finally:
        turn1_release.set()
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_idle_subagent_has_no_false_orphan_and_crash_mid_cold_wake_is_orphan(tmp_path: Path) -> None:
    wake_started = asyncio.Event()
    wake_block = asyncio.Event()

    async def _step(messages: list[dict[str, Any]], idx: int) -> AsyncIterator[ev.Event]:
        _ = messages
        if idx == 0:
            for item in _text_events("first done"):
                yield item
            return
        wake_started.set()
        await wake_block.wait()
        for item in _text_events("second done"):
            yield item

    model = _AsyncScriptedModel(_step, name="orphan-model")
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    lead_wal = lead_session.path
    lead_id = lead_session.id
    workdir = lead.scope.workdir
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "orphan check", "prompt": "go", "background": True},
            ToolContext(workdir=workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"
        lead_session.flush_pending_disk()

        prior_proc = "888888-prior"
        assert prior_proc != PROCESS_ID
        idle_copy_dir = tmp_path / "idle_replay"
        idle_copy_dir.mkdir()
        idle_layout = SessionLayout.for_new_bundle(idle_copy_dir, lead_id)
        idle_layout.wal_path.parent.mkdir(parents=True, exist_ok=True)
        rewritten = lead_wal.read_text(encoding="utf-8").replace(PROCESS_ID, prior_proc)
        idle_layout.wal_path.write_text(rewritten, encoding="utf-8")
        from penna.context.session import _load_session_unlocked

        idle_loaded = _load_session_unlocked(Session, workdir, idle_layout.wal_path, None, [])
        try:
            assert idle_loaded.recovery.orphans == ()
            assert idle_loaded.recovery.crashed is False
        finally:
            idle_loaded.close()

        send_out = await subagent_send(lead, handle.name, "continue work")
        assert not send_out.is_error
        await asyncio.wait_for(wake_started.wait(), timeout=3.0)
        lead_session.flush_pending_disk()

        crash_copy_dir = tmp_path / "crash_replay"
        crash_copy_dir.mkdir()
        crash_layout = SessionLayout.for_new_bundle(crash_copy_dir, lead_id)
        crash_layout.wal_path.parent.mkdir(parents=True, exist_ok=True)
        rewritten_crash = lead_wal.read_text(encoding="utf-8").replace(PROCESS_ID, prior_proc)
        crash_layout.wal_path.write_text(rewritten_crash, encoding="utf-8")

        crash_loaded = _load_session_unlocked(Session, workdir, crash_layout.wal_path, None, [])
        try:
            assert crash_loaded.recovery.crashed is True
            assert len(crash_loaded.recovery.orphans) == 1
            assert crash_loaded.recovery.orphans[0].id == rec.id
        finally:
            crash_loaded.close()
    finally:
        wake_block.set()
        await lead.services.aclose()
        lead_session.close()


def test_priority_notices_delivered_at_inner_turn_boundary_not_in_session_start_hook(tmp_path: Path) -> None:
    model = _ScriptedModel([_text_events("ok")])
    lead, lead_session = _make_lead(tmp_path, model, persist=False, enable_subagents=False)
    try:
        lead.services.background_tasks.enqueue_question("lead", "task_1", "worker1", "Which target?")
        lead.services.background_tasks._enqueue_notice(
            priority=NoticePriority.P3_COMPLETION,
            kind="barrier_resolved",
            owner="lead",
            summary="Join barrier b1 resolved",
            barrier_id="b1",
        )
        assert lead.take_session_context() == ""

        events = inject_turn_inputs(lead, turn=1)
        assert any(isinstance(e, ev.Notice) and "worker1" in e.text for e in events)
        assert any(isinstance(e, ev.Notice) and "b1" in e.text for e in events)
        assert len(lead_session.messages) == 1
        content = str(lead_session.messages[-1]["content"])
        assert "<subagent-question" in content
        assert "<barrier-resolved" in content
        assert "<session-start-hook>" not in content
    finally:
        lead_session.close()


@pytest.mark.asyncio
async def test_kill_idle_question_subagent_settles_waiting_join_barrier() -> None:
    runner = BackgroundTaskRunner()
    wal_events: list[tuple[str, dict[str, object]]] = []

    def _wal(kind: str, **fields: object) -> None:
        wal_events.append((kind, dict(fields)))

    async def _ask_and_idle() -> str:
        runner.transition_to_idle(rec.id, reason="question", emit_notice=False)
        return "asked"

    rec = await runner.submit("sub-q", _ask_and_idle, agent_name="workerq", owner="lead", wal=_wal)
    await asyncio.sleep(0.03)
    assert rec.state == "idle"
    assert rec.idle_reason == "question"

    resolved: list[str] = []
    barrier = runner.register_barrier("lead", [rec.id], on_resolved=lambda _b, s: resolved.append(s))
    assert not barrier.resolved

    assert runner.kill(rec.id) is True
    assert rec.state == "killed"
    assert barrier.resolved is True
    assert len(resolved) == 1
    assert any(kind == "bg_task_finished" and fields.get("task_id") == rec.id for kind, fields in wal_events)
    notices = runner.drain_priority_notices("lead")
    assert [n.kind for n in notices] == ["barrier_resolved"]


@pytest.mark.asyncio
async def test_subagent_send_racing_with_child_idle_never_loses_wakeup(tmp_path: Path) -> None:
    for round_idx in range(5):
        gate = asyncio.Event()

        async def _step(messages: list[dict[str, Any]], idx: int, g: asyncio.Event = gate) -> AsyncIterator[ev.Event]:
            _ = messages
            if idx == 0:
                await g.wait()
                for item in _text_events("first"):
                    yield item
                return
            for item in _text_events("second"):
                yield item

        model = _AsyncScriptedModel(_step, name=f"race-{round_idx}")
        lead, lead_session = _make_lead(tmp_path / f"r{round_idx}", model, persist=True)
        try:
            agent_t = lead.scope.tools.get("Agent")
            assert agent_t is not None
            out = await agent_t.run(
                {"action": "spawn", "description": "race", "prompt": "go", "background": True},
                ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
            )
            assert not out.is_error
            rec = lead.services.background_tasks.list_records()[0]
            handle = get_handle(lead.services, rec.id)
            assert handle is not None

            gate.set()
            await asyncio.sleep(round_idx * 0.002)
            send_out = await subagent_send(lead, handle.name, f"race-msg-{round_idx}")
            assert not send_out.is_error

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if rec.state == "idle" and any(f"race-msg-{round_idx}" in json.dumps(c) for c in model.calls):
                    break
                await asyncio.sleep(0.02)
            assert rec.state == "idle"
            assert any(f"race-msg-{round_idx}" in json.dumps(c) for c in model.calls)
        finally:
            gate.set()
            await lead.services.aclose()
            lead_session.close()


@pytest.mark.asyncio
async def test_cancel_supervision_tree_awaits_unwinding_tasks_before_cleanup(tmp_path: Path) -> None:
    started = asyncio.Event()
    unwound = asyncio.Event()

    async def _slow_unwind(messages: list[dict[str, Any]], idx: int) -> AsyncIterator[ev.Event]:
        _ = (messages, idx)
        started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            unwound.set()
            raise
        yield ev.TextDelta(text="never")

    model = _AsyncScriptedModel(_slow_unwind, name="unwind-model")
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "unwind", "prompt": "wait", "background": True},
            ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        await asyncio.wait_for(started.wait(), timeout=3.0)

        await lead.cancel_supervision_tree(reason="user_cancelled")
        assert unwound.is_set()
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_tombstone_worktree_owner_persists_wal_tombstone_for_idle_subagent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    model = _ScriptedModel([_text_events("idle done")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    wt_mgr = WorktreeManager(repo)
    lead.use_worktrees(wt_mgr)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "wt idle tomb", "prompt": "check", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None and handle.wt_id

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"
        assert handle.active_session is None

        assert tombstone_worktree_owner(lead.services, handle.wt_id) is True
        records = _read_wal_records(handle.child_wal_path)
        assert any(r.get("kind") == "agent_tombstone" for r in records)
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_foreground_subagent_closes_child_wal_session_thread_and_registry_cancel_idle(tmp_path: Path) -> None:
    model = _ScriptedModel([_text_events("fg complete")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True, guards={"rules": False, "state": False})
    before = {t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith("penna-wal-")}
    lead_wal_names = {
        f"penna-wal-{lead_session.id[:24]}",
        f"penna-wal-fsync-{lead_session.id[:24]}",
    }
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "fg close", "prompt": "quick check", "background": False},
            ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        after = {t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith("penna-wal-")}
        assert (after - before - lead_wal_names) == set()

        stopped_called = [False]
        entry = lead.services.agent_registry.start("idle-agent", title="idle-agent", background=True)
        entry.stop = lambda: (stopped_called.__setitem__(0, True), True)[1]
        lead.services.agent_registry.set_idle("idle-agent", reason="turn_complete")
        assert lead.services.agent_registry.cancel_activity("idle-agent") is True
        assert stopped_called == [True]

        lead.services.agent_registry.register_activity("idle-sys", kind="summary", summary="idle-sys")
        sys_entry = lead.services.agent_registry._entries["idle-sys"]
        sys_entry.status = IDLE
        assert lead.services.agent_registry.cancel_activity("idle-sys") is True
        assert sys_entry.status == STOPPED
    finally:
        await lead.services.aclose()
        lead_session.close()
        after_close = {t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith("penna-wal-")}
        assert (after_close - before) == set()


@pytest.mark.asyncio
async def test_ce1_reassign_migrates_barrier_owner_and_resolves() -> None:
    runner = BackgroundTaskRunner()
    gate = asyncio.Event()

    async def _job() -> str:
        await gate.wait()
        return "done"

    rec = await runner.submit("sub-1", _job, agent_name="sub1", owner="parent_sub")
    resolved_owners: list[str] = []
    barrier = runner.register_barrier(
        "parent_sub",
        [rec.id],
        on_resolved=lambda b, _s: resolved_owners.append(b.owner),
    )
    assert barrier.owner == "parent_sub"

    moved = runner.reassign("parent_sub", "lead")
    assert moved == [rec.id]
    assert barrier.owner == "lead"
    assert runner.active_barriers("parent_sub") == ()
    assert len(runner.active_barriers("lead")) == 1

    gate.set()
    await asyncio.sleep(0.05)
    assert barrier.resolved is True
    assert resolved_owners == ["lead"]
    notices = runner.drain_priority_notices("lead")
    assert [n.kind for n in notices] == ["barrier_resolved"]


@pytest.mark.asyncio
async def test_ce2_transition_to_idle_is_idempotent() -> None:
    runner = BackgroundTaskRunner()
    gate = asyncio.Event()

    async def _job() -> str:
        await gate.wait()
        return "ok"

    rec = await runner.submit("sub-idle", _job, agent_name="sub_idle", owner="lead")
    runner.transition_to_idle(rec.id, reason="turn_complete", result="first summary")
    runner.transition_to_idle(rec.id, reason="turn_complete", result="duplicate summary")
    gate.set()

    notices = runner.drain_priority_notices("lead")
    assert len(notices) == 1
    assert notices[0].kind == "completion"
    assert runner.drain("lead") == []


@pytest.mark.asyncio
async def test_ce3_cancel_all_preserves_already_terminal_tasks() -> None:
    runner = BackgroundTaskRunner()
    done_gate = asyncio.Event()
    live_gate = asyncio.Event()

    async def _fast() -> str:
        done_gate.set()
        return "finished cleanly"

    async def _slow() -> str:
        await live_gate.wait()
        return "never"

    rec_done = await runner.submit("done-task", _fast, agent_name="done_worker", owner="lead")
    await asyncio.wait_for(done_gate.wait(), timeout=2.0)
    await asyncio.sleep(0.03)
    assert rec_done.state == "completed"

    rec_live = await runner.submit("live-task", _slow, agent_name="live_worker", owner="lead")
    runner.cancel_all("lead", reason="user_cancelled")
    live_gate.set()

    assert rec_done.state == "completed"
    assert rec_done.tombstone_reason == ""
    assert rec_done.error == ""
    assert runner.is_cancelled(rec_done.id) is False
    assert runner.is_cancelled("done_worker") is False
    assert rec_live.state == "cancelled"
    assert runner.is_cancelled(rec_live.id) is True


def test_ce4_wake_from_idle_rejects_pending_task() -> None:
    runner = BackgroundTaskRunner()
    rec = runner.submit_nowait(
        "pending-task",
        lambda: asyncio.sleep(0, result="ok"),
        owner="lead",
        start=False,
    )
    assert rec.state == "pending"
    with pytest.raises(InvalidTaskTransitionError):
        runner.wake_from_idle(rec.id, lambda: asyncio.sleep(0, result="bad"))


@pytest.mark.asyncio
async def test_ce5_kill_purges_stale_notices_and_suppresses_completion() -> None:
    runner = BackgroundTaskRunner()
    gate = asyncio.Event()

    async def _job() -> str:
        await gate.wait()
        return "never"

    rec = await runner.submit("sub-kill", _job, agent_name="sub_kill", owner="lead")
    runner.enqueue_question("lead", rec.id, "sub_kill", "stale question?")
    runner.enqueue_completion("lead", rec.id, "sub_kill", "stale completion")
    assert runner.has_notices("lead") is True

    assert runner.kill(rec.id) is True
    gate.set()
    await asyncio.sleep(0.03)
    assert rec.state == "killed"
    assert runner.drain_priority_notices("lead") == []
    assert runner.drain("lead") == []


def test_ce6_ce7_registry_tombstone_persists_across_clear_eviction_and_blocks_revival() -> None:
    reg = AgentRegistry()
    reg.start("sub1", title="sub1", background=True)
    reg.mark_tombstoned("sub1", reason="cancelled")
    assert reg.is_tombstoned("sub1") is True

    reg.clear("sub1")
    assert reg.is_tombstoned("sub1") is True
    with pytest.raises(RuntimeError, match="tombstoned"):
        reg.start("sub1", title="sub1", background=True)

    reg.start("sub_evict", title="sub_evict", background=True)
    reg.mark_tombstoned("sub_evict", reason="stopped")
    for idx in range(KEEP_FINISHED + 5):
        name = f"filler_{idx}"
        reg.start(name, title=name, background=True)
        reg.finish(name, DONE)
    assert "sub_evict" not in reg._entries
    assert reg.is_tombstoned("sub_evict") is True
    with pytest.raises(RuntimeError, match="tombstoned"):
        reg.start("sub_evict", title="sub_evict", background=True)


@pytest.mark.asyncio
async def test_merge_worktree_fires_on_worktree_merged_when_worktree_already_removed(tmp_path: Path) -> None:
    class _AlreadyRemovedMgr(WorktreeManager):
        def merge(self, task_id: str) -> MergeResult:
            _ = task_id
            return MergeResult(ok=True, message="Already up to date.", conflicts=[])

        def get(self, task_id: str) -> None:
            _ = task_id
            return None

    merged_ids: list[str] = []
    mgr = _AlreadyRemovedMgr(tmp_path)
    tool = merge_tool(mgr, on_worktree_merged=merged_ids.append)
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=RuntimeServices.minimal(tmp_path, _ScriptedModel([])).jobs, emit=lambda _e: None)
    out = await tool.run({"worktree_id": "sub1-deadbeef"}, tctx)
    assert not out.is_error
    assert merged_ids == ["sub1-deadbeef"]


@pytest.mark.asyncio
async def test_tombstone_worktree_owner_persists_wal_first_and_stays_retryable_on_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    model = _ScriptedModel([_text_events("idle done")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    lead.use_worktrees(WorktreeManager(repo))
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "wt retry", "prompt": "check", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None and handle.wt_id

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"

        # Displace controller lease metadata so WAL persistence fails on first attempt.
        real_lease_id = handle.lead_controller_lease_id
        handle.lead_controller_lease_id = "stale-lease-id"
        assert tombstone_worktree_owner(lead.services, handle.wt_id) is False
        assert handle.tombstoned is False
        assert handle.worktree_cleaned is False
        assert lead.services.background_tasks.is_cancelled(handle.task_id) is False

        # Restore valid lease and retry: converges cleanly to tombstoned.
        handle.lead_controller_lease_id = real_lease_id
        assert tombstone_worktree_owner(lead.services, handle.wt_id) is True
        assert handle.tombstoned is True
        assert lead.services.background_tasks.is_cancelled(handle.task_id) is True
        records = _read_wal_records(handle.child_wal_path)
        assert any(r.get("kind") == "agent_tombstone" for r in records)
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_stop_bg_via_registry_tombstones_wal_and_cleans_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    model = _ScriptedModel([_text_events("idle done")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    lead.use_worktrees(WorktreeManager(repo))
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "ui stop", "prompt": "inspect", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None and handle.wt is not None

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"
        assert handle.wt.path.exists()

        assert lead.services.agent_registry.stop(handle.name) is True
        deadline = time.monotonic() + 5.0
        while handle.wt.path.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert not handle.wt.path.exists()
        assert handle.tombstoned is True
        assert lead.services.background_tasks.is_cancelled(handle.task_id) is True
        records = _read_wal_records(handle.child_wal_path)
        assert any(r.get("kind") == "agent_tombstone" for r in records)
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_cleanup_clean_worktree_serializes_concurrent_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    model = _ScriptedModel([_text_events("idle done")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    wt_mgr = WorktreeManager(repo)
    lead.use_worktrees(wt_mgr)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "wt race", "prompt": "inspect", "background": True, "isolation": "worktree"},
            ToolContext(workdir=repo, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None and handle.wt is not None

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"

        remove_calls = [0]
        orig_remove = wt_mgr.remove

        def _counting_remove(task_id: str, *, force: bool = False) -> bool:
            remove_calls[0] += 1
            time.sleep(0.05)
            return orig_remove(task_id, force=force)

        monkeypatch.setattr(wt_mgr, "remove", _counting_remove)
        res1, res2 = await asyncio.gather(
            cleanup_clean_worktree(handle, handle.active_bg_tctx),
            cleanup_clean_worktree(handle, handle.active_bg_tctx),
        )
        assert remove_calls == [1]
        assert sum(1 for r in (res1, res2) if "was removed" in r) == 1
        assert handle.worktree_cleaned is True
    finally:
        await lead.services.aclose()
        lead_session.close()


@pytest.mark.asyncio
async def test_subagent_send_does_not_increment_hop_count_on_enqueue_failure(tmp_path: Path) -> None:
    model = _ScriptedModel([_text_events("idle done")])
    lead, lead_session = _make_lead(tmp_path, model, persist=True)
    try:
        agent_t = lead.scope.tools.get("Agent")
        assert agent_t is not None
        out = await agent_t.run(
            {"action": "spawn", "description": "hop guard", "prompt": "go", "background": True},
            ToolContext(workdir=lead.scope.workdir, agent_name="lead", jobs=lead.services.jobs, emit=lambda _e: None, agent=lead, session=lead_session),
        )
        assert not out.is_error
        rec = lead.services.background_tasks.list_records()[0]
        handle = get_handle(lead.services, rec.id)
        assert handle is not None

        deadline = time.monotonic() + 5.0
        while rec.state != "idle" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert rec.state == "idle"
        assert handle.hop_count == 0

        # Tombstone child WAL on disk directly so enqueue_inbox rejects it while in-memory handle isn't tombstoned.
        child_s = Session(
            handle.child_wal_path,
            persist=True,
            workdir=handle.workdir,
            layout=handle.child_layout,
            lead_wal_path=handle.lead_wal_path,
            lead_controller_lease_id=handle.lead_controller_lease_id,
        )
        try:
            child_s.reload_from_disk()
            child_s.record_tombstone(state="stopped", reason="disk_tomb")
        finally:
            child_s.close()

        res = await subagent_send(lead, handle.name, "should fail enqueue")
        assert res.is_error
        assert handle.hop_count == 0
        assert rec.hop_count == 0
    finally:
        await lead.services.aclose()
        lead_session.close()
