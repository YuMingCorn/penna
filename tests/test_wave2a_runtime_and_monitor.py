"""Wave 2A behavior tests: Monitor job_id attach, JobManager snapshots, async-default subagents,
BackgroundPermissionQueue, worktree isolation, foreground-to-background promotion, individual child stop,
empty ModelPool startup, live ModelRetry events, and memory_select deduplication/lead-only guard."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.context.config import ChildEnv
from penna.context.memory import resolve_stores
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model import client as client_module
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.agent import Agent, BackgroundPermissionDecision, BackgroundPermissionRequest, RuntimeServices
from penna.runtime.compaction import compact_now
from penna.runtime.loop import query
from penna.task.worktree import WorktreeManager
from penna.tools import default_tools
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, JobSnapshot

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .memory_helpers import write_md
from .runner_helpers import wait_task

pytestmark = pytest.mark.asyncio


def _py_cmd(tmp_path: Path, source: str, name: str = "script") -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _assert_pairing_exact(messages: list[dict[str, Any]]) -> None:
    """Every assistant tool_call id has exactly one matching role=tool message immediately following."""
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            call_ids = [c["id"] for c in msg["tool_calls"]]
            seen: list[str] = []
            j = i + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                seen.append(messages[j]["tool_call_id"])
                j += 1
            assert seen == call_ids, f"Mismatched tool pairing: calls={call_ids}, results={seen}"
            i = j
        else:
            assert msg.get("role") != "tool", f"Orphan tool message at index {i}: {msg}"
            i += 1


class RoutedModel:
    name = "routed-wave2a"

    def __init__(self, lead: FakeModel, sub: FakeModel, gate: asyncio.Event | None = None):
        self.lead = lead
        self.sub = sub
        self.gate = gate

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        if is_sub and self.gate is not None:
            await self.gate.wait()
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


# ---- 1. Monitor attaching to existing job_id + JobManager live inspection ------------------------------


async def test_monitor_attaches_to_existing_background_job_and_emits_monitor_events(tmp_path: Path):
    flag = tmp_path / "go.flag"
    cmd = _py_cmd(tmp_path, f"""
        import pathlib, sys, time
        print("before-attach", flush=True)
        flag = pathlib.Path({str(flag)!r})
        deadline = time.monotonic() + 15
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        print("after-line-1", flush=True)
        print("after-line-2", flush=True)
    """, "bg_attach")

    model = FakeModel(
        call("Bash", {"command": cmd, "run_in_background": True}, "b1"),
        call("Monitor", {"job_id": "bg_1", "description": "watch build"}, "m1"),
        text("attached"),
        text("seen monitor events"),
    )
    agent = make_agent(tmp_path, model, mode="bypassPermissions", session=Session.create(tmp_path))
    try:
        events1 = [e async for e in query("start and watch", agent)]
        res_m1 = next(e for e in events1 if isinstance(e, ev.ToolResult) and e.tool_call_id == "m1")
        assert not res_m1.is_error and "Attached monitor to background job bg_1" in res_m1.content

        snap = agent.services.jobs.job_snapshot("bg_1")
        assert snap is not None and snap.running and snap.is_monitor and snap.description == "watch build"

        flag.write_text("go", encoding="utf-8")
        await asyncio.wait_for(agent.services.jobs.jobs["bg_1"].task, 15)

        events2 = [e async for e in query("status?", agent)]
        mon_events = [e for e in events2 if isinstance(e, ev.MonitorEvent)]
        assert mon_events
        line_events = [ln for e in mon_events if not e.final for ln in e.lines]
        assert "after-line-1" in line_events and "after-line-2" in line_events
        assert mon_events[-1].final and mon_events[-1].job_id == "bg_1"

        last_user = [m for m in model.requests[-1] if m["role"] == "user"][-1]["content"]
        assert '<monitor-event id="bg_1" description="watch build">' in last_user
        assert "after-line-1" in last_user
    finally:
        await agent.services.aclose()


async def test_monitor_job_id_validation_exited_job_and_timeout_detaches_without_killing(tmp_path: Path):
    tools = default_tools()
    monitor_tool = tools.get("Monitor")
    assert monitor_tool is not None
    jobs = JobManager()
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=jobs, child_env=ChildEnv())
    try:
        neither = await monitor_tool.run({"description": "bad"}, tctx)
        assert neither.is_error and "either 'command' or 'job_id'" in neither.content

        both = await monitor_tool.run({"command": "echo hi", "job_id": "bg_1", "description": "bad"}, tctx)
        assert both.is_error and "not both" in both.content

        missing = await monitor_tool.run({"job_id": "bg_999", "description": "missing"}, tctx)
        assert missing.is_error and "no background job bg_999" in missing.content

        quick_cmd = _py_cmd(tmp_path, "print('already-done')", "quick")
        quick_job = await jobs.start(quick_cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
        await asyncio.wait_for(quick_job.task, 15)
        exited = await monitor_tool.run({"job_id": quick_job.id, "description": "late"}, tctx)
        assert not exited.is_error and "already exited" in exited.content and "already-done" in exited.content

        long_cmd = _py_cmd(tmp_path, "import time; print('alive', flush=True); time.sleep(30)", "stay")
        long_job = await jobs.start(long_cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
        attached = await monitor_tool.run({"job_id": long_job.id, "description": "brief", "timeout_ms": 1000}, tctx)
        assert not attached.is_error
        await asyncio.sleep(1.4)
        # Attached monitor timed out and detached, while the underlying shell job stays running!
        assert not long_job.done and long_job.monitor is None
        notices = jobs.drain("lead")
        assert any(n.final and n.monitor == "brief" and "timed out" in n.tail for n in notices)
    finally:
        await jobs.shutdown()


async def test_job_manager_snapshots_list_and_kill(tmp_path: Path):
    jobs = JobManager()
    try:
        fast_cmd = _py_cmd(tmp_path, "print('f1'); print('f2')", "fast")
        slow_cmd = _py_cmd(tmp_path, "import time; print('s1', flush=True); time.sleep(30)", "slow")
        j_fast = await jobs.start(fast_cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
        await asyncio.wait_for(j_fast.task, 15)
        j_slow = await jobs.start(slow_cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
        for _ in range(100):
            if "s1" in j_slow.output:
                break
            await asyncio.sleep(0.05)

        listing = jobs.list_jobs()
        assert len(listing) == 2
        assert isinstance(listing[0], JobSnapshot)
        # Running job listed before finished job
        assert listing[0].job_id == j_slow.id and listing[0].running is True and listing[0].exit_code is None
        assert listing[0].started_at > 0 and "s1" in listing[0].tail_lines
        assert listing[1].job_id == j_fast.id and listing[1].running is False and listing[1].exit_code == 0
        assert list(listing[1].tail_lines) == ["f1", "f2"]

        only_live = jobs.list_jobs(include_finished=False)
        assert [s.job_id for s in only_live] == [j_slow.id]
        assert jobs.job_snapshot("bg_missing") is None

        assert jobs.kill(j_slow.id) == f"Killed {j_slow.id}"
        await asyncio.wait_for(j_slow.task, 15)
        after = jobs.job_snapshot(j_slow.id)
        assert after is not None and after.running is False
    finally:
        await jobs.shutdown()


# ---- 2. Subagents: background default, foreground wait, promotion, individual stop, permission queue, worktree ----


async def test_agent_tool_defaults_to_background_and_delivers_report_next_turn(tmp_path: Path):
    gate = asyncio.Event()
    lead = FakeModel(
        call("Agent", {"description": "async work", "prompt": "do async task"}, "a1"),
        text("continuing right away"),
        text("got the async report"),
    )
    sub = FakeModel(text("async report payload"))
    agent = make_agent(tmp_path, RoutedModel(lead, sub, gate), mode="bypassPermissions", session=Session.create(tmp_path))
    agent.enable_subagents()
    bg_events: list[ev.Event] = []
    agent.services.set_background_event_sink(bg_events.append)
    try:
        events1 = [e async for e in query("launch it", agent)]
        res = next(e for e in events1 if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
        assert not res.is_error and "started in background: task_id=task_1" in res.content
        assert events1[-1].final_text == "continuing right away"

        gate.set()
        rec = await wait_task(agent.services.background_tasks, "task_1", timeout=10)
        assert rec.state == "completed" and "async report payload" in str(rec.result)
        assert any(isinstance(e, ev.SubagentFinished) and e.background is True for e in bg_events)

        await asyncio.wait_for(asyncio.gather(*[]), 1)
        events2 = [e async for e in query("next turn", agent)]
        assert events2[-1].final_text == "got the async report"
        last_user = [m for m in lead.requests[-1] if m["role"] == "user"][-1]["content"]
        assert '<background-task-done id="task_1" state="completed">' in last_user
        assert "async report payload" in last_user
        _assert_pairing_exact(agent.scope.session.messages)
    finally:
        await agent.services.aclose()


async def test_agent_tool_explicit_background_false_waits_in_foreground(tmp_path: Path):
    lead = FakeModel(
        call("Agent", {"description": "fg work", "prompt": "sync task", "background": False}, "a1"),
        text("saw foreground report"),
    )
    sub = FakeModel(text("fg report body"))
    agent = make_agent(tmp_path, RoutedModel(lead, sub), mode="bypassPermissions", session=Session.create(tmp_path))
    agent.enable_subagents()
    try:
        events = [e async for e in query("do sync", agent)]
        res = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
        assert "fg report body" in res.content and "started in background" not in res.content
        assert any(isinstance(e, ev.SubagentFinished) and not e.background for e in events)
        _assert_pairing_exact(agent.scope.session.messages)
    finally:
        await agent.services.aclose()


async def test_foreground_subagent_promotion_to_background_preserves_session_pairing(tmp_path: Path):
    gate = asyncio.Event()
    lead = FakeModel(
        call("Agent", {"description": "slow fg", "prompt": "long analysis", "background": False}, "a1"),
        text("lead continued after promotion"),
        text("lead read promoted result"),
    )
    sub = FakeModel(text("promoted analysis complete"))
    agent = make_agent(tmp_path, RoutedModel(lead, sub, gate), mode="bypassPermissions", session=Session.create(tmp_path))
    agent.enable_subagents()
    try:
        run_task = asyncio.create_task(_collect(query("analyze", agent)))
        for _ in range(100):
            if agent.has_foreground_subagents():
                break
            await asyncio.sleep(0.02)
        assert agent.has_foreground_subagents()

        promoted_ids = agent.background_foreground_subagents()
        assert promoted_ids == ["task_1"]

        events1 = await asyncio.wait_for(run_task, 10)
        res = next(e for e in events1 if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
        assert not res.is_error and "Subagent moved to background as task task_1" in res.content
        assert events1[-1].final_text == "lead continued after promotion"
        _assert_pairing_exact(agent.scope.session.messages)

        # Now let the promoted subagent finish in the background
        gate.set()
        rec = await wait_task(agent.services.background_tasks, "task_1", timeout=10)
        assert rec.state == "completed" and "promoted analysis complete" in str(rec.result)

        events2 = [e async for e in query("check results", agent)]
        assert events2[-1].final_text == "lead read promoted result"
        last_user = [m for m in lead.requests[-1] if m["role"] == "user"][-1]["content"]
        assert '<background-task-done id="task_1" state="completed">' in last_user
        assert "promoted analysis complete" in last_user
        _assert_pairing_exact(agent.scope.session.messages)
    finally:
        await agent.services.aclose()


async def test_individual_foreground_subagent_stop_does_not_cancel_lead_turn(tmp_path: Path):
    gate = asyncio.Event()
    lead = FakeModel(
        call("Agent", {"description": "stoppable fg", "prompt": "hang until stopped", "background": False}, "a1"),
        text("lead recovered after subagent stopped"),
    )
    sub = FakeModel(text("never reached"))
    agent = make_agent(tmp_path, RoutedModel(lead, sub, gate), mode="bypassPermissions", session=Session.create(tmp_path))
    agent.enable_subagents()
    try:
        run_task = asyncio.create_task(_collect(query("go", agent)))
        for _ in range(100):
            rows = agent.services.agent_registry.snapshot(0.0)
            if any(r.name == "sub1" and r.stoppable for r in rows):
                break
            await asyncio.sleep(0.02)
        assert agent.services.agent_registry.stop("sub1") is True

        events = await asyncio.wait_for(run_task, 10)
        res = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
        assert res.is_error and "stopped" in res.content
        assert events[-1].stop_reason == "end_turn"
        assert events[-1].final_text == "lead recovered after subagent stopped"
        _assert_pairing_exact(agent.scope.session.messages)
    finally:
        await agent.services.aclose()


async def test_background_permission_queue_approve_and_deny_flows(tmp_path: Path):
    # Approve flow via interactive queue notification + resolve()
    lead = FakeModel(
        call("Agent", {"description": "writer", "prompt": "write ok.txt"}, "a1"),
        text("launched"),
    )
    sub = FakeModel(
        call("Write", {"file_path": "ok.txt", "content": "approved!"}, "w1"),
        text("wrote ok.txt"),
    )
    agent = make_agent(tmp_path, RoutedModel(lead, sub), mode="default", session=Session.create(tmp_path))
    agent.enable_subagents()
    seen: list[BackgroundPermissionRequest] = []
    got_req = asyncio.Event()

    def on_request(req: BackgroundPermissionRequest) -> None:
        seen.append(req)
        got_req.set()

    agent.services.permission_queue.set_handler(on_request)
    try:
        await _collect(query("write in bg", agent))
        await asyncio.wait_for(got_req.wait(), 10)
        assert len(seen) == 1
        req = seen[0]
        assert req.agent_name == "sub1" and req.tool_name == "Write" and req.args["file_path"] == "ok.txt"
        assert agent.services.permission_queue.pending_count() == 1
        assert agent.services.permission_queue.resolve(req.request_id, allow=True) is True

        rec = await wait_task(agent.services.background_tasks, "task_1", timeout=10)
        assert rec.state == "completed" and (tmp_path / "ok.txt").read_text(encoding="utf-8") == "approved!"
        assert agent.services.permission_queue.pending_count() == 0
    finally:
        await agent.services.aclose()

    # Deny flow via async handler returning BackgroundPermissionDecision(allow=False)
    lead2 = FakeModel(call("Agent", {"description": "writer2", "prompt": "write nope.txt"}, "a2"), text("launched2"))
    sub2 = FakeModel(
        call("Write", {"file_path": "nope.txt", "content": "denied"}, "w2"),
        text("could not write"),
    )
    agent2 = make_agent(tmp_path, RoutedModel(lead2, sub2), mode="default", session=Session.create(tmp_path))
    agent2.enable_subagents()

    async def deny_handler(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
        return BackgroundPermissionDecision(allow=False, message="nope from UI")

    agent2.services.permission_queue.set_handler(deny_handler)
    try:
        await _collect(query("write denied", agent2))
        rec2 = await wait_task(agent2.services.background_tasks, "task_1", timeout=10)
        assert rec2.state == "completed" and not (tmp_path / "nope.txt").exists()
    finally:
        await agent2.services.aclose()


async def test_headless_non_interactive_ask_denial_notifies_breaker_and_stops_retry_loop(tmp_path: Path):
    write_args = {"file_path": "blocked.txt", "content": "x"}
    model = FakeModel(*[call("Write", write_args, f"w{i}") for i in range(8)], text("unreachable"))
    agent = make_agent(tmp_path, model, mode="default", session=Session.create(tmp_path))
    events = await _collect(query("try writing headless", agent))
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == agent.config.repeat_failure_limit == 3
    assert all(r.is_error and "Permission denied (non_interactive)" in r.content for r in results)
    assert "[denied_repeat] tool=Write" in results[-1].content
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "error"
    assert not (tmp_path / "blocked.txt").exists()


async def test_background_subagent_without_ui_handler_falls_back_to_non_interactive_denial(tmp_path: Path):
    lead = FakeModel(call("Agent", {"description": "headless bg", "prompt": "try write"}, "a1"), text("started"))
    sub = FakeModel(
        call("Write", {"file_path": "headless.txt", "content": "x"}, "w1"),
        call("Write", {"file_path": "headless.txt", "content": "x"}, "w2"),
        call("Write", {"file_path": "headless.txt", "content": "x"}, "w3"),
        call("Write", {"file_path": "headless.txt", "content": "x"}, "w4"),
        text("never"),
    )
    agent = make_agent(tmp_path, RoutedModel(lead, sub), mode="default", session=Session.create(tmp_path))
    agent.enable_subagents()
    assert agent.services.permission_queue.has_handler is False
    try:
        await _collect(query("go headless", agent))
        rec = await wait_task(agent.services.background_tasks, "task_1", timeout=10)
        assert rec.state == "failed"  # stopped cleanly by breaker instead of looping
        assert not (tmp_path / "headless.txt").exists()
    finally:
        await agent.services.aclose()


async def test_agent_worktree_isolation_keeps_changed_branch_and_cleans_unchanged(tmp_path: Path):
    repo = _git_repo(tmp_path)

    # 1) Subagent with changes in isolated worktree -> kept for review/merge, main repo untouched!
    lead1 = FakeModel(
        call("Agent", {"description": "isolated edit", "prompt": "create feature.txt", "isolation": "worktree", "background": False}, "a1"),
        text("done with worktree"),
    )
    sub1 = FakeModel(
        call("Write", {"file_path": "feature.txt", "content": "from worktree\n"}, "w1"),
        text("created feature.txt"),
    )
    agent1 = make_agent(repo, RoutedModel(lead1, sub1), mode="bypassPermissions", session=Session.create(repo))
    agent1.use_worktrees(WorktreeManager(repo))
    agent1.enable_subagents()
    try:
        events1 = await _collect(query("edit in worktree", agent1))
        created = [e for e in events1 if isinstance(e, ev.WorktreeCreated)]
        assert len(created) == 1
        wt_path = Path(created[0].path)
        assert (wt_path / "feature.txt").read_text(encoding="utf-8") == "from worktree\n"
        assert not (repo / "feature.txt").exists()  # main working tree untouched!
        res1 = next(e for e in events1 if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
        assert created[0].branch in res1.content and "worktree kept for review/merge" in res1.content
    finally:
        await agent1.services.aclose()

    # 2) Subagent with worktree=True and NO changes -> worktree auto-removed!
    lead2 = FakeModel(
        call("Agent", {"description": "readonly check", "prompt": "just inspect", "worktree": True, "background": False}, "a2"),
        text("done clean"),
    )
    sub2 = FakeModel(text("nothing changed"))
    agent2 = make_agent(repo, RoutedModel(lead2, sub2), mode="bypassPermissions", session=Session.create(repo))
    agent2.use_worktrees(WorktreeManager(repo))
    agent2.enable_subagents()
    try:
        events2 = await _collect(query("inspect in worktree", agent2))
        created2 = [e for e in events2 if isinstance(e, ev.WorktreeCreated)]
        removed2 = [e for e in events2 if isinstance(e, ev.WorktreeRemoved)]
        assert len(created2) == 1 and len(removed2) == 1
        assert not Path(created2[0].path).exists()
        res2 = next(e for e in events2 if isinstance(e, ev.ToolResult) and e.tool_call_id == "a2")
        assert "had no changes and was removed" in res2.content
    finally:
        await agent2.services.aclose()


# ---- 3. Empty ModelPool Agent startup, live ModelRetry events, and memory_select fixes -----------------


async def test_empty_model_pool_agent_creation_query_error_and_lazy_recovery(tmp_path: Path):
    empty_pool = ModelPool()
    assert empty_pool.is_configured is False
    services = RuntimeServices(
        permissions=PermissionEngine(),
        hooks=RuntimeServices.minimal(tmp_path).hooks,
        model_pool=empty_pool,
    )
    agent = Agent.create(tmp_path, None, Session.create(tmp_path), services=services)
    assert agent.lead_model is None
    assert agent.window_tokens() == 0

    # Manual /compact on empty pool returns clean CompactionDone without crashing
    compact_events = [e async for e in compact_now(agent)]
    assert any(isinstance(e, ev.CompactionDone) and "/model" in e.detail for e in compact_events)

    # query() yields clean ev.Error + ev.Done with /model setup hint (no unhandled crash)
    events = await _collect(query("hello", agent))
    err_events = [e for e in events if isinstance(e, ev.Error)]
    assert err_events and "/model" in err_events[0].message
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "error"

    # Once a node is configured on the pool, lead_model resolves lazily and query() succeeds!
    fake = FakeModel(text("now configured"))
    empty_pool.configs["default"] = ModelNodeConfig("default", "http://local.test/v1", model="m")
    empty_pool.models["default"] = fake  # type: ignore[assignment]  # test stub
    empty_pool.routing.lead = "default"
    assert agent.lead_model is fake

    events2 = await _collect(query("hello again", agent))
    assert events2[-1].stop_reason == "end_turn" and events2[-1].final_text == "now configured"


async def test_model_retry_events_emitted_live_during_connect_and_stream_retry(tmp_path: Path, monkeypatch):
    # 1) Connect retry inside OpenAIModel emits live ev.ModelRetry before sleep finishes
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()

    async def gated_sleep(seconds: float) -> None:
        sleep_started.set()
        await release_sleep.wait()

    monkeypatch.setattr(client_module.asyncio, "sleep", gated_sleep)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("refused", request=request)
        body = (
            'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    model = OpenAIModel(base_url="http://local.test/v1", api_key="local", model="m",
                        transport=httpx.MockTransport(handler))
    pool = ModelPool(
        {"node1": ModelNodeConfig("node1", "http://local.test/v1", model="m")},
        RoleRouting(lead="node1"),
        instances={"node1": model},
    )
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)

    got_retry: list[ev.ModelRetry] = []
    gen = query("hi", agent)

    async def drive() -> list[ev.Event]:
        out: list[ev.Event] = []
        async for e in gen:
            out.append(e)
            if isinstance(e, ev.ModelRetry):
                got_retry.append(e)
                # Proof it arrived LIVE while connect retry is still sleeping!
                release_sleep.set()
        return out

    events = await asyncio.wait_for(drive(), 10)
    assert len(got_retry) == 1
    assert (got_retry[0].attempt, got_retry[0].node, got_retry[0].role) == (1, "node1", "lead")
    assert got_retry[0].delay_s > 0
    assert events[-1].stop_reason == "end_turn" and events[-1].final_text == "recovered"
    await pool.aclose()


async def test_memory_select_deduplicates_across_turns_resets_on_adopt_session_and_guards_subagents(tmp_path: Path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    store = resolve_stores(work, env={}, config_dir=home / ".penna")[0]
    write_md(store.root / "project_deploy.md", "Run `make deploy` to ship.",
             name="deploy", description="How to deploy the service", type="project")
    write_md(store.root / "project_testing.md", "Run `uv run pytest`.",
             name="testing", description="How to run tests", type="project")

    # Classifier that always tries to select index 0
    class AlwaysFirst:
        name = "clf"

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, messages, tools):
            self.calls += 1
            yield ev.TextDelta(text="[0]")

    clf = AlwaysFirst()
    lead = FakeModel(
        text("turn 1 ok"),
        text("turn 2 ok"),
        call("Agent", {"description": "sub", "prompt": "how to deploy?", "background": False}, "a1"),
        text("lead after sub"),
        text("after clear"),
    )
    sub = FakeModel(text("sub done"))
    pool = ModelPool(
        {"lead": ModelNodeConfig("lead", "http://local.test/v1", model="m"),
         "clf": ModelNodeConfig("clf", "http://local.test/v1", model="c")},
        RoleRouting(lead="lead", subagent="lead", classifier="clf"),
        instances={"lead": RoutedModel(lead, sub), "clf": clf},  # type: ignore[dict-item]
    )
    agent = make_agent(work, pool.for_role("lead"), model_pool=pool, memory_select=True,
                       mode="bypassPermissions", session=Session.create(work))
    agent.use_project(ProjectContext.load(work, home, memory_stores=[store]))
    agent.enable_subagents()

    # Turn 1: injects one memory
    ev1 = await _collect(query("how to deploy?", agent))
    sel1 = [e for e in ev1 if isinstance(e, ev.MemorySelected)]
    assert len(sel1) == 1 and len(sel1[0].memories) == 1
    first_slug = sel1[0].memories[0]["slug"]
    assert clf.calls == 1

    # Turn 2: injects the OTHER memory (not the first one again!)
    ev2 = await _collect(query("how to deploy?", agent))
    sel2 = [e for e in ev2 if isinstance(e, ev.MemorySelected)]
    assert len(sel2) == 1 and sel2[0].memories[0]["slug"] != first_slug
    assert clf.calls == 2

    # Turn 3 (spawns foreground subagent): both memories already injected -> 0 classifier calls for lead AND 0 for subagent!
    ev3 = await _collect(query("delegate deploy", agent))
    assert not [e for e in ev3 if isinstance(e, ev.MemorySelected)]
    assert clf.calls == 2
    # Subagent prompt never received <selected-memories>
    assert "<selected-memories>" not in str(sub.requests[0][-1]["content"])

    # After adopt_session (/clear): injected_memories is cleared, so memory can be selected fresh again!
    agent.adopt_session(Session.create(work))
    assert agent.scope.injected_memories == set()
    ev4 = await _collect(query("how to deploy?", agent))
    sel4 = [e for e in ev4 if isinstance(e, ev.MemorySelected)]
    assert len(sel4) == 1 and clf.calls == 3


async def test_memory_select_handles_empty_model_pool_without_crashing(tmp_path: Path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    store = resolve_stores(work, env={}, config_dir=home / ".penna")[0]
    write_md(store.root / "project_deploy.md", "Run make deploy.",
             name="deploy", description="How to deploy the api", type="project")

    empty_pool = ModelPool()
    lead = FakeModel(text("answered"))
    services = RuntimeServices(
        permissions=PermissionEngine(),
        hooks=RuntimeServices.minimal(work).hooks,
        model_pool=empty_pool,
    )
    agent = Agent.create(work, lead, Session.create(work), services=services)
    agent.use_project(ProjectContext.load(work, home, memory_stores=[store]))

    events = await _collect(query("how to deploy the api?", agent))
    sel = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert len(sel) == 1 and sel[0].method == "keyword"
    assert sel[0].memories[0]["slug"] == "project_deploy.md"
    assert events[-1].final_text == "answered"


async def _collect(gen) -> list[ev.Event]:
    return [e async for e in gen]
