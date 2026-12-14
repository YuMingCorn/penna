"""Behavioral & property tests for Wave 5a: Unified Bottom Background Activity Panel (spec §7.2 & §7.3).

Covers:
1. agents == 0 visibility fix in both status_line and bottom panel (shells + transient system activities),
   and never printing "0 個背景任務".
2. <kind>:<model> row formatting & 80-col truncation preserving icon, <kind>:<model>, and elapsed time.
3. 3s auto-collapse for successful/stopped transient system activities; failure retention until next user turn or `x`;
   30s retention for long-lived subagents/shells.
4. `x` key split: direct cancel for running system activities (no y/n), y/n confirm for running long-lived
   subagent/shell (Enter/Esc/Ctrl+C/Ctrl+D cancel), Esc hint for foreground subagent, instant clear for finished/failed;
   Enter opens PagerPanel for background shell output.
5. Stable-ID focus across unrelated insertions / 3s collapses and deterministic fallback on focused collapse.
6. Live activity hook wiring for memory, summary (Sidecar), classifier, recall, and prompt hook without inflating
   live_background_count().
7. Hypothesis property test verifying strict 6-tier MAX_ROWS=5 overflow priority across arbitrary row mixes.
"""
from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st
from rich.console import Console

from penna.cli.agent_panel import (
    IDLE_COLLAPSE_OVER,
    MAX_ROWS,
    _overflow_priority,
    _plan,
    agent_panel_lines,
    resolve_focus,
    selectable_rows,
)
from penna.cli.app import live_background_count, project_shell_rows
from penna.cli.pager import PagerPanel
from penna.cli.render import status_line
from penna.context.memory import FileMemoryStore, MemoryHeader, select_relevant_memories
from penna.context.memory_extract import MemoryExtractor
from penna.context.precompute import Sidecar, SidecarState
from penna.model.classifier import PermissionClassifier
from penna.runtime import events as ev
from penna.runtime.agent import Agent
from penna.runtime.agent_registry import (
    DONE,
    DONE_VISIBLE_S,
    FAILED,
    LONG_LIVED_KINDS,
    MAIN,
    RUNNING,
    STOPPED,
    SYSTEM_ACTIVITY_KINDS,
    SYSTEM_DONE_VISIBLE_S,
    AgentRegistry,
    AgentRow,
)
from penna.runtime.hooks import HookDispatcher, HookOrigin
from penna.runtime.usage import UsageTracker
from penna.context.session import Session
from penna.tools.base import Tool

from .helpers.screen import Harness, until

WALL = time.mktime((2026, 12, 14, 14, 30, 0, 0, 0, -1))


def _make_row(
    name: str,
    *,
    kind: str = "agent",
    model: str = "",
    title: str = "",
    description: str = "",
    status: str = RUNNING,
    activity: str = "執行 Read",
    elapsed_s: float = 12.0,
    background: bool = True,
    stoppable: bool | None = None,
    long_lived: bool | None = None,
    finished_at: float | None = None,
    up: int = 0,
    down: int = 0,
) -> AgentRow:
    is_long = (kind not in SYSTEM_ACTIVITY_KINDS) if long_lived is None else long_lived
    is_stop = (status == RUNNING and background) if stoppable is None else stoppable
    return AgentRow(
        id=name,
        name=name,
        title=title or (kind if kind in SYSTEM_ACTIVITY_KINDS else name),
        description=description,
        model=model,
        background=background,
        status=status,
        activity=activity,
        since_wall=WALL,
        elapsed_s=elapsed_s,
        prompt_tokens=up,
        completion_tokens=down,
        stoppable=is_stop,
        kind=kind,
        long_lived=is_long,
        finished_at=finished_at,
    )


def _main_row() -> AgentRow:
    return _make_row(MAIN, kind=MAIN, title=MAIN, activity="", elapsed_s=120.0, up=20_000, down=2_000, stoppable=False)


# ---- 1. agents == 0 visibility bug in status bar & panel -------------------


def test_status_line_agents_zero_shows_shells_and_activities_and_never_zero_tasks():
    con = Console(file=io.StringIO(), width=160, force_terminal=False, legacy_windows=False)
    usage = {"prompt_tokens": 5000, "completion_tokens": 900, "turns": 2}

    # agents == 0, shells > 0 -> must show shells + ↓ 管理
    only_shells = status_line(
        con, task_bits=None, usage=usage, ctx_tokens=9000, window=100_000,
        agents=0, shells=2, activities=0, panel_rows=2,
    ).plain
    assert "2 個背景 shell" in only_shells
    assert "↓ 管理" in only_shells
    assert "agents" not in only_shells
    assert "0 個背景任務" not in only_shells

    # agents == 0, shells == 0, activities > 0 -> must show activities + ↓ 管理
    only_act = status_line(
        con, task_bits=None, usage=usage, ctx_tokens=9000, window=100_000,
        agents=0, shells=0, activities=2, panel_rows=2,
    ).plain
    assert "2 項背景活動" in only_act
    assert "↓ 管理" in only_act
    assert "0 個背景任務" not in only_act

    # agents > 0, shells == 0 -> must NOT print "0 個背景任務"
    only_agents = status_line(
        con, task_bits=None, usage=usage, ctx_tokens=9000, window=100_000,
        agents=3, shells=0, activities=0, panel_rows=3,
    ).plain
    assert "3 agents" in only_agents
    assert "↓ 管理" in only_agents
    assert "0 個背景任務" not in only_agents
    assert "shell" not in only_agents

    # Retained finished/failed row with 0 running -> still shows ↓ 管理
    retained_only = status_line(
        con, task_bits=None, usage=usage, ctx_tokens=9000, window=100_000,
        agents=0, shells=0, activities=0, panel_rows=1,
    ).plain
    assert "1 項背景活動" in retained_only
    assert "↓ 管理" in retained_only

    # Completely empty -> hidden
    empty = status_line(
        con, task_bits=None, usage=usage, ctx_tokens=9000, window=100_000,
        agents=0, shells=0, activities=0, panel_rows=0,
    ).plain
    assert "↓ 管理" not in empty
    assert "背景" not in empty


def test_panel_renders_with_zero_subagents_when_shell_or_system_activity_exists():
    shell_row = _make_row("bg_1", kind="shell", title="bg_1", activity="pytest -q")
    lines_shell = [t.plain for t in agent_panel_lines([_main_row(), shell_row], 100)]
    assert len(lines_shell) == 2
    assert "shell:bg_1" in lines_shell[1]
    assert "pytest -q" in lines_shell[1]

    sys_row = _make_row("summary-1", kind="summary", model="qwen-7b", activity="預先摘要 (24 則)")
    lines_sys = [t.plain for t in agent_panel_lines([_main_row(), sys_row], 100)]
    assert len(lines_sys) == 2
    assert "summary:qwen-7b" in lines_sys[1]
    assert "預先摘要 (24 則)" in lines_sys[1]

    # Only main or empty -> hidden
    assert agent_panel_lines([_main_row()], 100) == []
    assert agent_panel_lines([], 100) == []


def test_project_shell_rows_maps_running_done_failed_and_dismissed():
    t_wall = 1_700_000_000.0
    t_mono = 500.0
    running_job = SimpleNamespace(
        id="bg_1", command="npm run dev", agent="lead", done=False,
        proc=SimpleNamespace(returncode=None), monitor=None,
        started_at=t_wall - 10.0, finished_at=None, output="ready\n",
    )
    done_job = SimpleNamespace(
        id="bg_2", command="pytest -q", agent="lead", done=True,
        proc=SimpleNamespace(returncode=0), monitor=None,
        started_at=t_wall - 20.0, finished_at=t_wall - 5.0, output="ok\n",
    )
    failed_job = SimpleNamespace(
        id="bg_3", command="make build", agent="lead", done=True,
        proc=SimpleNamespace(returncode=2), monitor=None,
        started_at=t_wall - 50.0, finished_at=t_wall - 45.0, output="err\n",
    )
    jobs = {"bg_1": running_job, "bg_2": done_job, "bg_3": failed_job}
    cache: dict[str, tuple[float, float | None]] = {}

    rows = project_shell_rows(jobs, t_mono, mono_times=cache, wall_now=t_wall)
    by_id = {r.name: r for r in rows}
    assert set(by_id) == {"bg_1", "bg_2", "bg_3"}
    assert by_id["bg_1"].kind == "shell" and by_id["bg_1"].status == RUNNING and by_id["bg_1"].stoppable is True
    assert by_id["bg_2"].status == DONE and by_id["bg_2"].stoppable is False
    assert by_id["bg_3"].status == FAILED and "exit 2" in by_id["bg_3"].activity

    # After DONE_VISIBLE_S, done_job expires while failed_job persists
    later = project_shell_rows(jobs, t_mono + DONE_VISIBLE_S + 2.0, mono_times=cache, wall_now=t_wall + DONE_VISIBLE_S + 2.0)
    assert {r.name for r in later} == {"bg_1", "bg_3"}

    # Dismissing failed_job removes it
    after_dismiss = project_shell_rows(
        jobs, t_mono + DONE_VISIBLE_S + 2.0, dismissed={"bg_3"}, mono_times=cache, wall_now=t_wall + DONE_VISIBLE_S + 2.0,
    )
    assert {r.name for r in after_dismiss} == {"bg_1"}


# ---- 2. <kind>:<model> format & 80-col narrow truncation -------------------


def test_kind_model_display_and_80_col_truncation_preserves_icon_label_and_elapsed():
    rows = [
        _main_row(),
        _make_row("s1", kind="summary", model="qwen-7b", activity="正在整理非常長的一段中文背景摘要內容用於測試八十欄寬度裁切不會擠掉標籤與耗時", elapsed_s=14.0),
        _make_row("m1", kind="memory", model="qwen-7b", status=DONE, activity="已更新 2 則專案記憶", elapsed_s=3.0),
        _make_row("bg-1", kind="shell", title="bg-1", activity="pytest -q tests/test_very_long_module_name_with_extra_flags.py", elapsed_s=47.0),
        _make_row("sub1", kind="agent", title="Explore", model="llama-70b", activity="執行 Grep", description="掃描整個專案的權限引擎與設定檔", elapsed_s=65.0, up=18_400, down=2_100),
    ]
    rendered = agent_panel_lines(rows, 80)
    assert len(rendered) == 5
    for line in rendered:
        assert line.cell_len <= 80, (line.cell_len, line.plain)

    plains = [t.plain for t in rendered]
    assert "◯ summary:qwen-7b" in plains[1] and plains[1].rstrip().endswith("14s")
    assert "✓ memory:qwen-7b" in plains[2] and plains[2].rstrip().endswith("3s")
    assert "◯ shell:bg-1" in plains[3] and plains[3].rstrip().endswith("47s")
    assert "◯ agent:llama-70b" in plains[4] and "1m 5s" in plains[4]
    assert "sub1" not in plains[4]


# ---- 3. 3s auto-collapse on success & failure retention --------------------


def test_system_activity_3s_auto_collapse_and_failure_retention_until_next_turn_or_clear():
    reg = AgentRegistry()
    reg.attach_main(UsageTracker("lead"), model="primary")

    reg.register_activity("sum-1", kind="summary", model="qwen-7b", summary="預先摘要")
    reg.register_activity("mem-1", kind="memory", model="qwen-7b", summary="記憶萃取")
    reg.register_activity("clf-1", kind="classifier", model="qwen-7b", summary="審查 Bash")
    reg.start("sub1", title="General", model="qwen-7b", background=True)
    reg.start("sub2", title="General", model="qwen-7b", background=True)

    reg.finish_activity("sum-1", status=DONE, summary="摘要就緒")
    reg.finish_activity("mem-1", status=FAILED, summary="model_error")
    reg.finish_activity("clf-1", status=STOPPED, summary="已取消")
    reg.finish("sub1", DONE)
    reg.finish("sub2", FAILED)

    t0 = time.monotonic()

    # Before 3s: all finished/failed rows visible
    names_2s = {r.name for r in reg.snapshot(t0 + 2.5)}
    assert {"main", "sum-1", "mem-1", "clf-1", "sub1", "sub2"} == names_2s

    # At/after 3s: DONE and STOPPED system activities auto-collapse; FAILED system activity + long-lived subagents stay!
    names_3s = {r.name for r in reg.snapshot(t0 + SYSTEM_DONE_VISIBLE_S + 0.1)}
    assert names_3s == {"main", "mem-1", "sub1", "sub2"}

    # Even far in the future (100s): FAILED system activity and FAILED subagent stay, DONE subagent expired after 30s
    names_100s = {r.name for r in reg.snapshot(t0 + 100.0)}
    assert names_100s == {"main", "mem-1", "sub2"}

    # Next user turn clears FAILED system activities ONLY (long-lived FAILED subagent remains until manual clear)
    reg.clear_failed_system_activities()
    names_after_turn = {r.name for r in reg.snapshot(t0 + 100.0)}
    assert names_after_turn == {"main", "sub2"}

    # Manual clear removes FAILED subagent too
    reg.clear("sub2")
    assert {r.name for r in reg.snapshot(t0 + 100.0)} == {"main"}


def test_cancel_activity_invokes_cancel_fn_and_transitions_cleanly():
    reg = AgentRegistry()
    cancelled: list[str] = []
    reg.register_activity("sum-1", kind="summary", model="qwen-7b", summary="摘要中", cancel_fn=lambda: cancelled.append("sum-1"))

    assert reg.cancel_activity("sum-1") is True
    assert cancelled == ["sum-1"]
    row = next(r for r in reg.snapshot(time.monotonic()) if r.name == "sum-1")
    assert row.status == STOPPED
    assert row.stoppable is False
    # Calling cancel_activity again is idempotent (returns False, does not re-call cancel_fn)
    assert reg.cancel_activity("sum-1") is False
    assert cancelled == ["sum-1"]


# ---- 4. `x` key split & Enter PagerPanel for background shell --------------


@pytest.mark.asyncio
async def test_x_key_split_and_enter_pager_for_shells_and_activities(tmp_path: Path):
    reg = AgentRegistry()
    reg.attach_main(UsageTracker("lead"), model="primary")

    sys_cancelled: list[str] = []
    sub_stopped: list[str] = []
    shell_stopped: list[str] = []
    dismissed_shells: set[str] = set()

    reg.register_activity("mem-1", kind="memory", model="qwen-7b", summary="記憶萃取", cancel_fn=lambda: sys_cancelled.append("mem-1"))
    reg.register_activity("sum-fail", kind="summary", model="qwen-7b", summary="摘要")
    reg.finish_activity("sum-fail", status=FAILED, summary="timeout")
    reg.start("sub-bg", title="Explore", model="qwen-7b", background=True, stop=lambda: (sub_stopped.append("sub-bg") is None))
    reg.start("sub-fg", title="General", model="qwen-7b", background=False, stop=lambda: (sub_stopped.append("sub-fg") is None))

    shell_job = SimpleNamespace(
        id="bg_1", command="pytest -q", agent="lead", done=False,
        proc=SimpleNamespace(returncode=None), monitor=None,
        started_at=time.time() - 5.0, finished_at=None, output="line 1\nline 2\n",
    )
    jobs = {"bg_1": shell_job}
    mono_cache: dict[str, tuple[float, float | None]] = {}

    def _rows():
        now = time.monotonic()
        return [*reg.snapshot(now), *project_shell_rows(jobs, now, dismissed=dismissed_shells, mono_times=mono_cache)]

    def _stop(name: str) -> bool:
        if name == "bg_1":
            shell_stopped.append(name)
            shell_job.done = True
            shell_job.finished_at = time.time()
            return True
        return reg.stop(name)

    def _clear(name: str) -> None:
        if name == "bg_1":
            dismissed_shells.add(name)
            return
        reg.clear(name)

    def _log(name: str) -> list[str]:
        if name == "bg_1":
            return shell_job.output.splitlines()
        return reg.transcript(name)

    async with Harness(tmp_path) as h:
        h.screen.panel_snapshot_fn = lambda: (_rows(), {})
        h.screen.panel_fn = lambda w, sel: agent_panel_lines(_rows(), w, selected=sel)
        h.screen.activity_cancel = reg.cancel_activity
        h.screen.agent_stop = _stop
        h.screen.agent_clear = _clear
        h.screen.agent_log = _log

        # (a) Running system activity `mem-1`: `x` cancels IMMEDIATELY without y/n confirm
        h.screen._select("mem-1")
        h.keys("x")
        await until(lambda: sys_cancelled == ["mem-1"])
        assert h.screen._agent_confirm_stop is None
        assert "已取消" in h.screen.notice

        # (b) Failed system activity `sum-fail`: `x` clears immediately without confirm
        h.screen._select("sum-fail")
        h.keys("x")
        await until(lambda: "sum-fail" not in {r.name for r in _rows()})
        assert h.screen._agent_confirm_stop is None

        # (c) Running foreground subagent `sub-fg`: `x` refuses and shows Esc hint
        h.screen._select("sub-fg")
        h.keys("x")
        await until(lambda: "Esc" in h.screen.notice)
        assert h.screen._agent_confirm_stop is None
        assert sub_stopped == []

        # (d) Running background subagent `sub-bg`: `x` requires y/n confirm; Enter cancels, y stops
        h.screen._select("sub-bg")
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub-bg")
        assert sub_stopped == []
        h.keys("\r")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert sub_stopped == []

        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub-bg")
        h.keys("y")
        await until(lambda: sub_stopped == ["sub-bg"])
        assert h.screen._agent_confirm_stop is None

        # (e) Running background shell `bg_1`: Enter opens PagerPanel with shell output
        h.screen._select("bg_1")
        h.keys("\r")
        await until(lambda: isinstance(h.screen.panel, PagerPanel))
        pager_rendered = "".join(t for _, t in h.screen.panel.render(80, 16))
        assert "shell:bg_1" in pager_rendered
        assert "line 1" in pager_rendered and "line 2" in pager_rendered
        h.keys("q")
        await until(lambda: h.screen.panel is None)

        # (f) Running background shell `bg_1`: `x` requires y/n confirm; Ctrl+C cancels, y stops
        h.screen._select("bg_1")
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "bg_1")
        assert shell_stopped == []
        h.keys("\x03")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert shell_stopped == []

        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "bg_1")
        h.keys("y")
        await until(lambda: shell_stopped == ["bg_1"])
        assert h.screen._agent_confirm_stop is None


# ---- 5. Stable-ID focus stability (pure & live FullScreen) -----------------


def test_resolve_focus_zero_drift_and_deterministic_fallback():
    r_a = _make_row("a", kind="memory", model="qwen-7b", status=DONE, finished_at=10.0)
    r_b = _make_row("b", kind="shell", title="bg_1", status=RUNNING)
    r_c = _make_row("c", kind="summary", model="qwen-7b", status=RUNNING)
    r_new = _make_row("z", kind="classifier", model="qwen-7b", status=RUNNING)

    # Focused on "b": unrelated "a" disappears -> stays on "b"
    assert resolve_focus("b", [_main_row(), r_b, r_c], prev_order=["a", "b", "c"]) == "b"

    # Focused on "b": new row "z" inserts at top -> stays on "b"
    assert resolve_focus("b", [_main_row(), r_new, r_a, r_b, r_c], prev_order=["a", "b", "c"]) == "b"

    # Focused on "b" disappears -> moves deterministically to next ("c")
    assert resolve_focus("b", [_main_row(), r_a, r_c], prev_order=["a", "b", "c"]) == "c"

    # Focused on last ("c") disappears -> moves deterministically to previous ("b")
    assert resolve_focus("c", [_main_row(), r_a, r_b], prev_order=["a", "b", "c"]) == "b"

    # Last row disappears -> returns None (COMPOSER)
    assert resolve_focus("a", [_main_row()], prev_order=["a"]) is None

    # None stays None (never steals focus)
    assert resolve_focus(None, [_main_row(), r_a, r_b], prev_order=["a", "b"]) is None


@pytest.mark.asyncio
async def test_fullscreen_focus_survives_unrelated_3s_collapse_and_exits_when_empty(tmp_path: Path):
    now = [1000.0]

    def _rows_at() -> list[AgentRow]:
        out = [_main_row()]
        # mem-1 finishes at 1000.0 -> expires at 1003.0
        if now[0] - 1000.0 < SYSTEM_DONE_VISIBLE_S:
            out.append(_make_row("mem-1", kind="memory", model="qwen-7b", status=DONE, activity="完成", finished_at=1000.0))
        # sum-1 finishes at 1005.0 -> expires at 1008.0
        if now[0] - 1005.0 < SYSTEM_DONE_VISIBLE_S:
            out.append(_make_row("sum-1", kind="summary", model="qwen-7b", status=DONE, activity="完成", finished_at=1005.0))
        return out

    async with Harness(tmp_path, clock=lambda: now[0]) as h:
        h.screen.panel_snapshot_fn = lambda: (_rows_at(), {})
        h.screen.panel_fn = lambda w, sel: agent_panel_lines(_rows_at(), w, selected=sel)

        # Enter panel and move down to focus "sum-1"
        h.keys("\x1b[B")
        await until(lambda: h.screen._agent_sel == "mem-1")
        h.keys("\x1b[B")
        await until(lambda: h.screen._agent_sel == "sum-1")

        # Advance past mem-1's 3s TTL -> mem-1 auto-collapses, focus stays locked on "sum-1"
        now[0] = 1003.5
        h.screen._panel_fragments()
        assert h.screen._agent_sel == "sum-1"

        # Advance past sum-1's 3s TTL -> panel becomes empty, focus returns cleanly to COMPOSER (None)
        now[0] = 1008.5
        frags = h.screen._panel_fragments()
        assert frags == []
        assert h.screen._agent_sel is None


# ---- 6. Real activity hook wiring & live_background_count invariant --------


class _StubModel:
    def __init__(self, name: str, reply: str | Exception) -> None:
        self.name = name
        self._reply = reply

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        if isinstance(self._reply, Exception):
            raise self._reply
        yield ev.TextDelta(text=self._reply)


@pytest.mark.asyncio
async def test_activity_hooks_wire_all_five_system_kinds_without_inflating_live_background_count(tmp_path: Path):
    session = Session.create(tmp_path)
    agent = Agent.create(tmp_path, None, session)
    reg = agent.services.agent_registry

    # 1. summary (Sidecar)
    sc = Sidecar(snapshot=10, prefix_hash="p", system_hash="s", on_change=agent.sidecar_changed, model="qwen-sum")
    agent.sidecar = sc
    agent.sidecar_changed(sc)
    assert any(r.kind == "summary" and r.model == "qwen-sum" and r.status == RUNNING for r in reg.snapshot())
    assert live_background_count(agent) == 0
    # Canceling via cancel_activity discards the Sidecar cleanly!
    assert reg.cancel_activity(sc.activity_id) is True
    assert sc.state is SidecarState.DISCARDED
    assert any(r.name == sc.activity_id and r.status == STOPPED for r in reg.snapshot())

    # 2. memory (MemoryExtractor)
    store = FileMemoryStore(tmp_path / "mem", scope="project")
    extractor = MemoryExtractor(enabled=True, turn_batch_turns=1, activity_registry=reg)
    msgs = [
        {"role": "user", "content": "Please remember we always use uv run pytest."},
        {"role": "assistant", "content": "Noted."},
    ]
    res = await extractor.extract(
        messages=msgs, stores=[store], pool=None, boundary="turn_batch",
        model_override=_StubModel("qwen-mem", '{"memories": []}'),
    )
    assert res.skipped_reason == ""
    assert any(r.kind == "memory" and r.model == "qwen-mem" and r.status == DONE for r in reg.snapshot())

    # 3. classifier (PermissionClassifier)
    tool = Tool(name="Bash", description="run", parameters={}, run=lambda a, c: None, kind="bash")
    clf = PermissionClassifier(_StubModel("qwen-clf", "ALLOW safe command"), activity_registry=reg)
    verdict, reason = await clf.classify(tool, {"command": "ls"}, [])
    assert verdict == "allow" and reason == "safe command"
    assert any(r.kind == "classifier" and r.model == "qwen-clf" and r.status == DONE for r in reg.snapshot())

    # 4. recall (select_relevant_memories with LLM)
    headers = [MemoryHeader(scope="project", rel="arch.md", name="Arch", description="Architecture notes", type="project", mtime=0.0)]
    sel = await select_relevant_memories(
        headers, "tell me about arch", _StubModel("qwen-rec", '["arch.md"]'),
        activity_registry=reg,
    )
    assert sel.method == "model" and len(sel.headers) == 1
    assert any(r.kind == "recall" and r.model == "qwen-rec" and r.status == DONE for r in reg.snapshot())

    # recall failure retains FAILED row while still falling back to keyword selection
    sel_err = await select_relevant_memories(
        headers, "arch", _StubModel("qwen-rec-err", RuntimeError("boom")),
        activity_registry=reg,
    )
    assert sel_err.method == "keyword"
    assert any(r.kind == "recall" and r.model == "qwen-rec-err" and r.status == FAILED for r in reg.snapshot())

    # 5. hook (HookDispatcher prompt hook)
    hooks = HookDispatcher(tmp_path, activity_registry=reg, prompt_model_name=lambda: "qwen-hook")
    hooks.prompt_hooks_enabled = True

    async def _fake_prompt_runner(_prompt: str) -> str:
        return '{"ok": true}'

    hooks.prompt_runner = _fake_prompt_runner
    hooks.add_hook("on_stop", {"type": "prompt", "prompt": "check ok"}, source="test")
    verdict_stop, _ = await hooks.on_stop(HookOrigin(session, "lead"), stop_hook_active=False, final_text="done")
    assert verdict_stop.kind == "finish"
    assert any(r.kind == "hook" and r.model == "qwen-hook" and r.status == DONE for r in reg.snapshot())

    # None of these transient system activities ever inflate live_background_count()
    assert live_background_count(agent) == 0


# ---- 7. Hypothesis property test: strict 6-tier MAX_ROWS=5 priority --------


_ALL_KINDS = ("agent", "shell", "summary", "memory", "classifier", "recall", "hook")
_ALL_STATUSES = (RUNNING, DONE, FAILED, STOPPED)


@st.composite
def _row_mix(draw: st.DrawFn):
    has_main = draw(st.booleans())
    n = draw(st.integers(min_value=1, max_value=14))
    rows: list[AgentRow] = [_main_row()] if has_main else []
    for i in range(n):
        kind = draw(st.sampled_from(_ALL_KINDS))
        status = draw(st.sampled_from(_ALL_STATUSES))
        # Idle subagents have empty activity when running
        is_idle = (kind == "agent" and status == RUNNING and draw(st.booleans()))
        activity = "" if is_idle else ("working" if status == RUNNING else "result")
        finished_at = None if status == RUNNING else float(draw(st.integers(min_value=1, max_value=10_000)))
        rows.append(_make_row(
            f"r{i}",
            kind=kind,
            model="" if kind == "shell" else "qwen-7b",
            status=status,
            activity=activity,
            finished_at=finished_at,
        ))
    non_main_names = [r.name for r in rows if r.name != MAIN]
    selected = draw(st.one_of(st.none(), st.sampled_from(non_main_names)))
    return rows, selected


@settings(max_examples=120, deadline=None)
@given(data=_row_mix())
def test_property_strict_6_tier_max_rows_5_overflow_priority(data):
    rows, selected = data
    shown, idle, collapsed, hidden = _plan(rows, {}, selected=selected)

    has_main = any(r.name == MAIN for r in rows)
    non_main = [r for r in rows if r.name != MAIN]
    shown_non_main = [r for r in shown if r.name != MAIN]

    # 1. Total visible rows (shown + collapsed idle placeholder) <= MAX_ROWS (5)
    total_visible = len(shown) + (1 if collapsed else 0)
    assert total_visible <= MAX_ROWS

    # 2. Tier 1: main anchor is always first when present
    if has_main:
        assert shown and shown[0].name == MAIN

    # 3. Exact row conservation: shown non-main + collapsed idle + hidden == total non-main
    assert len(shown_non_main) + len(idle) + hidden == len(non_main)

    # 4. Tier 2: focused row is NEVER pushed out when present in non_main
    if selected is not None:
        assert any(r.name == selected for r in shown_non_main)

    # 5. Strict 6-tier priority monotonicity:
    #    Every kept candidate has priority <= every hidden candidate.
    shown_names = {r.name for r in shown_non_main}
    idle_names = {r.name for r in idle}
    all_candidates = [r for r in non_main if r.name not in idle_names]
    kept_priorities = [
        _overflow_priority(r, idx, selected=selected)
        for idx, r in enumerate(all_candidates)
        if r.name in shown_names
    ]
    if collapsed:
        kept_priorities.append((2, 1, 0.0, len(all_candidates)))
    hidden_priorities = [
        _overflow_priority(r, idx, selected=selected)
        for idx, r in enumerate(all_candidates)
        if r.name not in shown_names
    ]
    if kept_priorities and hidden_priorities:
        assert max(kept_priorities) <= min(hidden_priorities)

    # 6. Idle collapse only triggers when > IDLE_COLLAPSE_OVER idle agents exist
    if collapsed:
        assert len(idle) > IDLE_COLLAPSE_OVER
        assert all(r.kind == "agent" and r.status == RUNNING and r.name != selected for r in idle)

    # 7. Rendered panel lines at 80 cols never exceed 80 cells
    rendered = agent_panel_lines(rows, 80, selected=selected)
    assert all(line.cell_len <= 80 for line in rendered)
