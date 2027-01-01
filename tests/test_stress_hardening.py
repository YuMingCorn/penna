"""Zero-mock behavioral regression tests for Stress Exams #1, #2, and #5 hardening."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens
from penna.context.session import Session
from penna.runtime.core.compaction import _recovery_header
from penna.runtime.core.loop import query
from penna.runtime.core.turn_inputs import background_task_text
from penna.runtime.core.steering import MAX_BG_NOTICE_BATCH_CHARS
from penna.runtime.subagent.policy import SubagentReport, format_subagent_report
from penna.runtime.subagent.runner import _abort_spawn
from penna.task.runner import TaskRecord
from penna.task.store import MAX_TASKS_PER_STORE, TaskError, TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools import default_tools
from penna.tools.base import ToolContext
from penna.tools.tasks import task_reminder_hook, task_tools
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


def _tool_ctx(agent: object, events_out: list[ev.Event], call_id: str = "call_1", tool_name: str = "Agent") -> ToolContext:
    from penna.runtime.agent.agent import Agent

    assert isinstance(agent, Agent)
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        emit=events_out.append,
        agent=agent,
        session=agent.scope.session,
        child_env=agent.services.child_env,
        tool_call_id=call_id,
        tool_name=tool_name,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _git_branches(repo: Path) -> list[str]:
    out = subprocess.run(
        ["git", "branch", "--list", "--format=%(refname:short)"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _git_worktree_count(repo: Path) -> int:
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return sum(1 for line in out.stdout.splitlines() if line.startswith("worktree "))


class _CountingTaskStore(TaskStore):
    all_calls: int = 0

    def _all(self):
        self.all_calls += 1
        return super()._all()


class _SlowCreateTaskStore(TaskStore):
    def create(self, *args, **kwargs):
        import time

        time.sleep(0.08)
        return super().create(*args, **kwargs)


class _BlockingModel:
    name = "blocking-model"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, started: asyncio.Event, gate: asyncio.Event) -> None:
        self.started = started
        self.gate = gate

    async def stream(self, messages, tools):
        self.started.set()
        await self.gate.wait()
        yield ev.TextDelta(text="done")


def _extract_pointer_path(text_blob: str) -> Path:
    match = re.search(r"saved to:\s*(.+?)\s*(?:\(\d+\s*chars|\u2014|--)", text_blob)
    assert match is not None, f"missing context pointer path in: {text_blob[-400:]!r}"
    return Path(match.group(1).strip())


# ==================================================================================================
# 1. TaskStore hard cap, single _all() scan in create(), non-blocking TaskCreate
# ==================================================================================================


def test_task_store_cap_and_single_all_scan(tmp_path: Path) -> None:
    assert MAX_TASKS_PER_STORE == 200
    store = _CountingTaskStore(tmp_path / "tasks", max_tasks=3)

    t1 = store.create("task 1")
    t2 = store.create("task 2")
    t3 = store.create("task 3")
    assert [t1.id, t2.id, t3.id] == ["1", "2", "3"]
    # Exactly one _all() scan per create(); _next_id() must not scan a second time.
    assert store.all_calls == 3

    with pytest.raises(TaskError, match="上限（3）"):
        store.create("task 4")

    # Deleting frees a slot and monotonic ID continues cleanly.
    store.delete(t1.id)
    t4 = store.create("task 4")
    assert t4.id == "4"
    assert store.all_calls == 6  # +1 for cap error check, +1 for delete(), +1 for create("task 4")


@pytest.mark.asyncio
async def test_task_create_runs_off_event_loop(tmp_path: Path) -> None:
    store = _SlowCreateTaskStore(tmp_path / "tasks")
    create_tool = next(t for t in task_tools(store) if t.name == "TaskCreate")
    agent = make_agent(tmp_path, FakeModel(), registry=default_tools(), mode="bypassPermissions")

    ticks = 0
    stop = asyncio.Event()

    async def heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.01)
            ticks += 1

    hb = asyncio.create_task(heartbeat())
    try:
        out = await create_tool.run({"subject": "slow task"}, _tool_ctx(agent, [], tool_name="TaskCreate"))
    finally:
        stop.set()
        await hb

    assert not out.is_error
    assert "Created task #1: slow task" in out.content
    assert ticks >= 2, f"event loop starved during TaskCreate (ticks={ticks})"


# ==================================================================================================
# 2. Compaction emits bounded tasks ONCE (no duplicate in <structured-state>) + 16k window fit
# ==================================================================================================


def test_compaction_header_emits_bounded_tasks_once_and_fits_16k(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks", max_tasks=200)
    in_prog = store.create("Active refactor")
    store.update(in_prog.id, status="in_progress", agent="lead")
    attn = store.create("Needs review")
    store.update(attn.id, status="needs_attention", agent="lead")
    for i in range(148):
        store.create(f"Backlog item {i:03d} " + ("detail " * 8))

    agent = make_agent(tmp_path, FakeModel(), registry=default_tools(), mode="bypassPermissions")
    agent.services.tasks = store
    cfg = CompactionConfig(summarize_at=8_000, keep_recent_turns=2)
    originals = [{"role": "user", "content": "keep working on backlog"}]
    hdr = _recovery_header(
        agent,
        "## 1. Primary Request and Intent\nComplete backlog",
        originals,
        [],
        1,
        "keep working on backlog",
        cfg,
        overflow=False,
        nine=True,
    )
    content = str(hdr["content"])

    assert content.count("<current-tasks>") == 1
    assert content.count("Active refactor") == 1
    assert content.count("Needs review") == 1
    assert "active_tasks_and_blockers" not in content

    task_section = content.split("<current-tasks>\n", 1)[1].split("\n</current-tasks>", 1)[0]
    lines = [line for line in task_section.splitlines() if line.strip()]
    assert len(lines) == 26  # 25 prioritized items + 1 overflow summary line
    assert lines[-1] == "... (+125 more tasks; call TaskList)"
    assert lines[0].startswith("✱ #1 Active refactor")
    assert lines[1].startswith("! #2 Needs review")
    assert estimate_tokens([hdr]) < 16_000


# ==================================================================================================
# 3. task_reminder_hook caps rendered open tasks at 20 items
# ==================================================================================================


@pytest.mark.asyncio
async def test_task_reminder_hook_caps_at_20_open_tasks(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks", max_tasks=200)
    for i in range(100):
        store.create(f"Open task {i:03d}")

    hook = task_reminder_hook(store, every=3)
    msg = await hook({"turn": 3, "tool_name": "Read", "agent": "lead", "depth": 0})
    assert msg is not None
    body = msg.split("目前的任務：\n", 1)[1].split("\n開始做某項時", 1)[0]
    lines = [line for line in body.splitlines() if line.strip()]
    assert len(lines) == 21  # 20 open items + overflow summary line
    assert lines[-1] == "... (+80 more; call TaskList)"


# ==================================================================================================
# 4. Worktree pre-check, zero wasted worktrees, abort branch cleanup, accurate live_count()
# ==================================================================================================


@pytest.mark.asyncio
async def test_parallel_worktree_spawns_above_cap_waste_zero_worktrees_and_abort_cleans_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    started = asyncio.Event()
    gate = asyncio.Event()
    blocking = _BlockingModel(started, gate)
    parent = make_agent(repo, blocking, registry=default_tools(), mode="bypassPermissions")
    wt_mgr = WorktreeManager(repo)
    parent.services.worktrees = wt_mgr
    parent.config = parent.config.__class__(**{**parent.config.__dict__, "max_background_tasks": 1})
    parent.enable_subagents(max_turns=2)

    agent_tool = parent.scope.tools.get("Agent")
    assert agent_tool is not None

    initial_branches = set(_git_branches(repo))
    initial_wt_count = _git_worktree_count(repo)
    results = await asyncio.gather(
        agent_tool.run(
            {"description": "wt worker 1", "prompt": "noop", "background": True, "isolation": "worktree"},
            _tool_ctx(parent, [], call_id="c1"),
        ),
        agent_tool.run(
            {"description": "wt worker 2", "prompt": "noop", "background": True, "isolation": "worktree"},
            _tool_ctx(parent, [], call_id="c2"),
        ),
        agent_tool.run(
            {"description": "wt worker 3", "prompt": "noop", "background": True, "isolation": "worktree"},
            _tool_ctx(parent, [], call_id="c3"),
        ),
    )

    ok = [r for r in results if not r.is_error]
    errs = [r for r in results if r.is_error]
    assert len(ok) == 1, results
    assert len(errs) == 2, results
    for err in errs:
        assert "0 background tasks" not in err.content
        assert "max_background_tasks 1" in err.content

    # Only 1 worktree and 1 subagent branch created across all 3 parallel spawns!
    created_branches = set(_git_branches(repo)) - initial_branches
    assert len(created_branches) == 1, f"expected 1 branch, got {created_branches}"
    assert _git_worktree_count(repo) == initial_wt_count + 1

    # Release and stop the single active background subagent.
    gate.set()
    runner = parent.services.background_tasks
    for _ in range(100):
        if runner.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    await runner.shutdown()

    # Explicitly verify _abort_spawn deletes both the untouched worktree AND its empty branch.
    wt = wt_mgr.ensure("abort-empty-check")
    assert wt.created is True
    assert wt.branch in _git_branches(repo)
    parent.scope.run.claim_subagent()
    await _abort_spawn(
        parent,
        _tool_ctx(parent, [], call_id="abort1"),
        release_reservation=lambda: None,
        name="sub99",
        wt_mgr=wt_mgr,
        wt=wt,
        wt_id="abort-empty-check",
    )
    assert not wt.path.exists()
    assert wt.branch not in _git_branches(repo)


# ==================================================================================================
# 5. Single 150k-char subagent report preserves full text via real Context Pointer
# ==================================================================================================


def test_single_150k_subagent_report_writes_context_pointer(tmp_path: Path) -> None:
    canary = "CANARY_AT_110K_EXACT_VALUE"
    payload = ("A" * 110_000) + canary + ("Z" * (150_000 - 110_000 - len(canary)))
    assert len(payload) == 150_000
    done = ev.Done(stop_reason="end_turn", final_text=payload, turns=2)
    session = Session.create(tmp_path, persist=True)
    try:
        report, stop, turns, _preview = format_subagent_report("sub1", done, "", child_session=session)
        assert stop == "end_turn"
        assert turns == 2
        assert len(report) < 101_000
        assert canary not in report

        ptr_path = _extract_pointer_path(report)
        assert ptr_path.is_file()
        saved = ptr_path.read_text(encoding="utf-8")
        assert len(saved) == 150_000
        assert canary in saved
        assert saved.endswith("Z" * 100)
    finally:
        session.close()


# ==================================================================================================
# 6. 8 simultaneous 40k-char background subagents stay inside batch budget & preserve all canaries
# ==================================================================================================


@pytest.mark.asyncio
async def test_eight_40k_bg_subagents_fit_budget_and_preserve_all_pointers(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    try:
        records: list[TaskRecord] = []
        expected: dict[str, tuple[str, str, str]] = {}

        for i in range(1, 9):
            head_c = f"HEAD_CANARY_{i}"
            mid_c = f"MID_CANARY_{i}"
            tail_c = f"TAIL_CANARY_{i}"
            body = (
                head_c
                + ("H" * 19_000)
                + mid_c
                + ("M" * 20_000)
                + tail_c
                + ("T" * (40_000 - len(head_c) - 19_000 - len(mid_c) - 20_000 - len(tail_c)))
            )
            assert len(body) == 40_000
            tid = f"task_{i}"
            expected[tid] = (head_c, mid_c, tail_c)
            records.append(TaskRecord(id=tid, name=f"Agent sub{i}: worker {i}", state="completed", result=SubagentReport(body)))

        rendered = background_task_text(records, session=session)
        assert len(rendered) <= MAX_BG_NOTICE_BATCH_CHARS

        blocks = re.findall(r'<background-task-done id="(task_\d+)" state="completed">(.*?)</background-task-done>', rendered, re.S)
        assert len(blocks) == 8
        seen_ids = {tid for tid, _ in blocks}
        assert seen_ids == set(expected)

        for tid, block in blocks:
            head_c, mid_c, tail_c = expected[tid]
            assert head_c in block
            ptr = _extract_pointer_path(block)
            assert ptr.is_file()
            full = ptr.read_text(encoding="utf-8")
            assert head_c in full and mid_c in full and tail_c in full

        # Also verify full_output_path reuse for a 150k report already spilled by format_subagent_report_with_spill.
        big_canary = "BG_150K_CANARY_AT_110K"
        big_full = ("B" * 110_000) + big_canary + ("E" * (150_000 - 110_000 - len(big_canary)))
        big_path = tmp_path / "already-spilled-150k.txt"
        big_path.write_text(big_full, encoding="utf-8")
        big_rec = TaskRecord(
            id="task_99",
            name="Agent sub99: giant",
            state="completed",
            result=SubagentReport(big_full[:100_000] + "\n…(truncated)", full_output_path=big_path),
        )
        big_rendered = background_task_text([big_rec], session=session)
        assert str(big_path) in big_rendered
        assert "150000 chars" in big_rendered
        assert big_canary in big_path.read_text(encoding="utf-8")

        # End-to-end drain inside query() into a lead with a 64k-char budget succeeds without error.
        model = FakeModel(text("All 8 reports received with pointers."))
        agent = make_agent(tmp_path, model, registry=default_tools(), mode="bypassPermissions", session=session)
        runner = agent.services.background_tasks
        for i in range(1, 9):
            head_c, mid_c, tail_c = expected[f"task_{i}"]
            body = f"{head_c}" + ("x" * 19_900) + mid_c + ("y" * 19_900) + tail_c
            await runner.submit(f"Agent sub{i}: bg {i}", lambda b=body: asyncio.sleep(0, result=SubagentReport(b)), owner=agent.scope.task_owner)
        for _ in range(100):
            if runner.live_count() == 0:
                break
            await asyncio.sleep(0.01)
        assert runner.live_count() == 0

        out_events = [e async for e in query("Summarize results", agent)]
        done_ev = next(e for e in out_events if isinstance(e, ev.Done))
        assert done_ev.stop_reason == "end_turn"
        user_msg = str(model.requests[0][-1]["content"])
        assert len(user_msg) <= MAX_BG_NOTICE_BATCH_CHARS + 500
        for i in range(1, 9):
            assert f"HEAD_CANARY_{i}" in user_msg
            assert f"task_{i}" in user_msg
    finally:
        session.close()
