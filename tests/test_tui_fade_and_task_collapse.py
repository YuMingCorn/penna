"""Behavioral tests for Phase 2.3: uniform 10s subagent/shell fade (including FAILED) and Task auto-collapse."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from penna.cli.app import project_shell_rows
from penna.cli.task_list import TASK_DONE_GRACE_S, all_tasks_completed, task_list_lines
from penna.runtime.agent_registry import AgentRegistry, DONE, DONE_VISIBLE_S, FAILED, STOPPED


@dataclass
class _TaskStub:
    id: str
    subject: str
    status: str
    activeForm: str = ""


def test_failed_and_done_subagents_fade_after_10s_while_history_remains():
    assert DONE_VISIBLE_S == 10.0
    reg = AgentRegistry()
    reg.start("sub_ok", title="Explore", description="scan", background=True)
    reg.start("sub_fail", title="Worker", description="build", background=True)
    reg.finish("sub_ok", DONE)
    reg.finish("sub_fail", FAILED)

    t0 = reg._entries["sub_fail"].finished
    assert t0 is not None
    # Still visible during 10s grace window
    visible_names = {r.name for r in reg.snapshot(t0 + 5.0)}
    assert {"sub_ok", "sub_fail"}.issubset(visible_names)

    # Both DONE and FAILED fade cleanly past 10s
    faded_names = {r.name for r in reg.snapshot(t0 + DONE_VISIBLE_S + 0.5)}
    assert "sub_ok" not in faded_names
    assert "sub_fail" not in faded_names
    # Transcript history remains retrievable
    assert isinstance(reg.transcript("sub_fail"), list)


def test_failed_background_shell_fades_after_10s():
    job = SimpleNamespace(
        id="bg_1",
        command="pytest -q",
        done=True,
        started=100.0,
        finished=101.0,
        monitor=None,
        proc=SimpleNamespace(returncode=1),
        agent="lead",
    )
    mono: dict[str, tuple[float, float | None]] = {"bg_1": (10.0, 11.0)}
    # Visible at 11.0 + 5.0
    rows_soon = project_shell_rows({"bg_1": job}, now=16.0, mono_times=mono, wall_now=106.0)
    assert len(rows_soon) == 1 and rows_soon[0].status == FAILED
    # Faded past 11.0 + 10.0
    rows_later = project_shell_rows({"bg_1": job}, now=11.0 + DONE_VISIBLE_S + 0.5, mono_times=mono, wall_now=112.0)
    assert rows_later == []


def test_task_list_checks_off_and_auto_collapses_when_all_completed():
    assert TASK_DONE_GRACE_S == 5.0
    active = [_TaskStub("1", "Edit code", "completed"), _TaskStub("2", "Run tests", "in_progress")]
    assert not all_tasks_completed(active)
    assert len(task_list_lines(active, 80, hide_completed=True)) == 2

    done = [_TaskStub("1", "Edit code", "completed"), _TaskStub("2", "Run tests", "completed"), _TaskStub("3", "Old", "cancelled")]
    assert all_tasks_completed(done)
    # Visible with checkmarks before grace expires
    shown = task_list_lines(done, 80, hide_completed=False)
    assert len(shown) == 2 and all("☒" in line.plain for line in shown)
    # Auto-collapsed once grace expires or next user turn arrives
    assert task_list_lines(done, 80, hide_completed=True) == []
