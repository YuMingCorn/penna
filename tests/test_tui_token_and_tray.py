"""Behavioral tests for Unit 1 (SI token formatting) and Unit 3 (live activity tray)."""

from __future__ import annotations

import io

import pytest
from rich.console import Console
from rich.text import Text

from penna.cli.panels.agent import (
    DONE_FADE_S,
    HEIGHT_HOLD_S,
    FooterHysteresis,
    agent_panel_lines,
    fmt_tokens,
    selectable_rows,
)
from penna.cli.render import fmt_k, status_line
from penna.runtime.subagent.registry import (
    DONE,
    FAILED,
    LONG_LIVED_KINDS,
    MAIN,
    QUEUED,
    RUNNING,
    STOPPED,
    AgentRegistry,
    AgentRow,
)
from penna.utils import events as ev
from penna.utils.humanize import fmt_tokens_si


def _row(
    name: str,
    *,
    kind: str = "agent",
    status: str = RUNNING,
    activity: str = "",
    title: str = "",
    model: str = "",
    finished_at: float | None = None,
) -> AgentRow:
    return AgentRow(
        id=name,
        name=name,
        title=title or name,
        description="",
        model=model,
        background=(name != MAIN),
        status=status,
        activity=activity,
        since_wall=1765893600.0,
        elapsed_s=10.0,
        prompt_tokens=0,
        completion_tokens=0,
        stoppable=(status in (RUNNING, QUEUED) and name != MAIN),
        kind=kind,
        long_lived=(kind in LONG_LIVED_KINDS or kind == MAIN),
        finished_at=finished_at,
    )


# ===========================================================================
# Unit 1: Auto-scaling compact SI token formatting (k -> m)
# ===========================================================================

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "0"),
        (0, "0"),
        (999, "999"),
        (1_000, "1.0k"),
        (69_500, "69.5k"),
        (999_949, "999.9k"),
        (999_950, "1.0m"),
        (999_999, "1.0m"),
        (1_000_000, "1.0m"),
        (7_296_000, "7.3m"),
        (-500, "-500"),
        (-999_950, "-1.0m"),
        (-7_296_000, "-7.3m"),
    ],
)
def test_fmt_tokens_si_and_delegates_match_spec(raw: int | None, expected: str) -> None:
    assert fmt_tokens_si(raw) == expected
    assert fmt_k(raw) == expected  # type: ignore[arg-type]
    assert fmt_tokens(raw) == expected  # type: ignore[arg-type]


def test_status_line_uses_auto_scaling_lowercase_m_and_boundary_promotion() -> None:
    con = Console(file=io.StringIO(), force_terminal=False, width=160)

    line = status_line(
        con,
        task_bits=[Text("處理中")],
        usage={"prompt_tokens": 7_296_000, "completion_tokens": 75_300, "turns": 213, "last_request_s": 5.6},
        ctx_tokens=69_500,
        window=131_100,
        mode="auto",
    )
    assert "↑7.3m ↓75.3k" in line.plain
    assert "69.5k/131.1k" in line.plain
    assert "7296.0k" not in line.plain

    boundary = status_line(
        con,
        task_bits=[Text("處理中")],
        usage={"prompt_tokens": 999_950, "completion_tokens": 999_949, "turns": 1},
        ctx_tokens=999,
        window=1_000_000,
    )
    assert "↑1.0m ↓999.9k" in boundary.plain
    assert "999/1.0m" in boundary.plain
    assert "1000.0k" not in boundary.plain


def test_agent_registry_compaction_observes_si_m_scaling() -> None:
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", model="m1", background=True)
    reg.observe("sub1", ev.CompactionDone(kind="summary", tokens_before=1_250_000, tokens_after=999_950))
    assert reg.snapshot()[0].activity == "壓縮 1.3m → 1.0m"


# ===========================================================================
# Unit 3: Bottom live activity tray (pinning, FIFO eviction, 5s TTL, monitor)
# ===========================================================================

def test_monitor_kind_is_long_lived_with_label_and_default_activity() -> None:
    assert "monitor" in LONG_LIVED_KINDS

    main = _row(MAIN, kind=MAIN)
    mon_default = _row("mon1", kind="monitor", status=RUNNING, title="app.log", activity="")
    mon_prefixed = _row("mon2", kind="monitor", status=RUNNING, title="monitor:build", activity="等待錯誤")

    hyst = FooterHysteresis()
    lines = hyst.render([main, mon_default, mon_prefixed], 120, now=1.0)
    rendered = "\n".join(ln.plain for ln in lines)

    assert len(lines) == 3
    assert "monitor:app.log" in rendered
    assert "監控中" in rendered
    assert "monitor:build" in rendered
    assert "monitor:monitor:build" not in rendered
    assert "等待錯誤" in rendered
    assert [r.name for r in hyst.selectable_rows([main, mon_default, mon_prefixed], 1.0)] == ["mon1", "mon2"]


def test_running_pinned_priority_prevents_slot_starvation_under_terminal_flood() -> None:
    main = _row(MAIN, kind=MAIN)
    running_rows = [
        _row("run_agent", kind="agent", status=RUNNING, title="Explore", activity="執行 Grep"),
        _row("run_mon", kind="monitor", status=RUNNING, title="tail.log", activity="監控中"),
    ]
    terminal_rows = [
        _row(f"fail_{i}", kind="agent", status=FAILED, title=f"fail_{i}", finished_at=100.0 + i)
        for i in range(4)
    ] + [
        _row(f"stop_{i}", kind="shell", status=STOPPED, title=f"stop_{i}", finished_at=104.0 + i)
        for i in range(3)
    ] + [
        _row(f"done_{i}", kind="monitor", status=DONE, title=f"done_{i}", finished_at=107.0 + i)
        for i in range(3)
    ]
    # Place terminal rows BEFORE running rows to prove order does not starve active tasks.
    all_rows = [main, *terminal_rows, *running_rows]

    shown = selectable_rows(all_rows)
    shown_names = [r.name for r in shown]
    # Budget is 4 slots (MAX_ROWS=5 minus main): both running rows stay pinned,
    # and the remaining 2 slots go to the 2 most-recently finished terminal rows.
    assert "run_agent" in shown_names
    assert "run_mon" in shown_names
    assert set(shown_names) == {"run_agent", "run_mon", "done_1", "done_2"}

    lines = agent_panel_lines(all_rows, 120)
    joined = "\n".join(ln.plain for ln in lines)
    assert "+8" in joined

    # 4 active tasks (agent, shell, monitor, queued) + 10 FAILED tasks -> zero FAILED rows steal a slot.
    four_active = [
        _row("a1", kind="agent", status=RUNNING, title="a1"),
        _row("s1", kind="shell", status=RUNNING, title="s1"),
        _row("m1", kind="monitor", status=RUNNING, title="m1"),
        _row("q1", kind="agent", status=QUEUED, title="q1"),
    ]
    ten_failed = [
        _row(f"f{i}", kind="agent", status=FAILED, title=f"f{i}", finished_at=200.0 + i)
        for i in range(10)
    ]
    active_only = [r.name for r in selectable_rows([main, *ten_failed, *four_active])]
    assert set(active_only) == {"a1", "s1", "m1", "q1"}


def test_strict_fifo_eviction_by_finished_at_across_mixed_terminal_states() -> None:
    main = _row(MAIN, kind=MAIN)
    # 6 terminal rows across FAILED/STOPPED/DONE with interleaved finish times + 1 missing timestamp.
    rows = [
        main,
        _row("failed_oldest", kind="agent", status=FAILED, finished_at=10.0),
        _row("no_ts_failed", kind="agent", status=FAILED, finished_at=None),
        _row("done_old", kind="shell", status=DONE, finished_at=11.0),
        _row("stopped_mid", kind="monitor", status=STOPPED, finished_at=12.0),
        _row("failed_recent", kind="agent", status=FAILED, finished_at=13.0),
        _row("done_newest", kind="agent", status=DONE, finished_at=14.0),
        _row("stopped_newest", kind="shell", status=STOPPED, finished_at=15.0),
    ]

    kept = [r.name for r in selectable_rows(rows)]
    # 4 slots kept = the 4 newest finished_at timestamps regardless of status.
    # Earliest finished_at (failed_oldest, done_old) and missing timestamp (no_ts_failed) are evicted first.
    assert set(kept) == {"stopped_mid", "failed_recent", "done_newest", "stopped_newest"}


def test_tray_idle_collapsed_auto_expand_5s_ttl_and_immediate_collapse() -> None:
    assert DONE_FADE_S == 5.0
    assert HEIGHT_HOLD_S == 0.0

    hyst = FooterHysteresis()
    main = _row(MAIN, kind=MAIN)

    # 1. Idle (only main) -> collapsed [].
    assert hyst.render([main], 100, now=0.0) == []
    assert hyst.held_rows == 0

    # 2. Auto-expand on start for agent, shell, and monitor.
    a_run = _row("a1", kind="agent", status=RUNNING, title="Explore")
    s_run = _row("s1", kind="shell", status=RUNNING, title="pytest")
    m_run = _row("m1", kind="monitor", status=RUNNING, title="server.log")
    expanded = hyst.render([main, a_run, s_run, m_run], 120, now=1.0)
    assert len(expanded) == 4
    joined = "\n".join(ln.plain for ln in expanded)
    assert "shell:pytest" in joined
    assert "monitor:server.log" in joined

    # 3. Terminal states (FAILED, STOPPED, DONE) finish at staggered times and each unmounts directly at +5.0s.
    a_fail = _row("a1", kind="agent", status=FAILED, title="Explore", finished_at=10.0)
    s_stop = _row("s1", kind="shell", status=STOPPED, title="pytest", finished_at=11.0)
    m_done = _row("m1", kind="monitor", status=DONE, title="server.log", finished_at=12.0)

    # At t=14.9 -> all 3 still visible (main + 3 = 4 lines, no blank padding).
    at_149 = hyst.render([main, a_fail, s_stop, m_done], 120, now=14.9)
    assert len(at_149) == 4
    assert all(ln.plain != "" for ln in at_149)

    # At t=15.0 -> a_fail (finished_at=10.0) directly removed; 3 lines remain with zero blank padding.
    # Terminal rows are display-only and never returned by FooterHysteresis.selectable_rows().
    at_150 = hyst.render([main, a_fail, s_stop, m_done], 120, now=15.0)
    assert len(at_150) == 3
    assert all(ln.plain != "" for ln in at_150)
    assert hyst.selectable_rows([main, a_fail, s_stop, m_done], 15.0) == []

    # At t=16.0 -> s_stop (finished_at=11.0) directly removed; 2 lines remain with zero blank padding.
    at_160 = hyst.render([main, a_fail, s_stop, m_done], 120, now=16.0)
    assert len(at_160) == 2
    assert all(ln.plain != "" for ln in at_160)
    assert hyst.selectable_rows([main, a_fail, s_stop, m_done], 16.0) == []

    # At t=17.0 -> m_done (finished_at=12.0) directly removed -> immediate auto-collapse to [].
    at_170 = hyst.render([main, a_fail, s_stop, m_done], 120, now=17.0)
    assert at_170 == []
    assert hyst.held_rows == 0
    assert hyst.selectable_rows([main, a_fail, s_stop, m_done], 17.0) == []
