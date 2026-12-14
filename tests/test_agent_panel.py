"""agent 面板的列與狀態列片段：列數上限、+N、閒置收合、窄螢幕丟欄位、數字格式。"""
from __future__ import annotations

import time

import pytest
from rich.console import Console

from penna.cli.agent_panel import agent_panel_lines, fmt_clock, fmt_tokens
from penna.cli.render import status_line
from penna.runtime.agent_registry import AgentRow

WALL = time.mktime((2026, 12, 10, 14, 2, 0, 0, 0, -1))


def row(name="a", *, status="running", activity="執行 Read", desc="survey auth", elapsed=63.0, up=12000, down=1100,
        wall=WALL, model="", kind="agent") -> AgentRow:
    return AgentRow(id=name, name=name, title=name, description=desc, model=model, background=True, status=status, activity=activity,
                    since_wall=wall, elapsed_s=elapsed, prompt_tokens=up, completion_tokens=down, stoppable=True, kind=kind)


def main_row() -> AgentRow:
    return row("main", activity="", desc="", elapsed=121.0, up=40000, down=3000, kind="main")


def plain(rows, width=100, **kw) -> list[str]:
    return [t.plain for t in agent_panel_lines(rows, width, **kw)]


@pytest.mark.parametrize("n,text", [(0, "0"), (999, "999"), (1000, "1.0k"), (1234, "1.2k"), (49000, "49.0k"),
                                    (1_500_000, "1.5M")])
def test_token_format_like_claude_code(n, text):
    assert fmt_tokens(n) == text


@pytest.mark.parametrize("s,text", [(0, "0s"), (2.9, "2s"), (12, "12s"), (63, "1m 3s"), (3720, "1h 2m")])
def test_clock_format(s, text):
    assert fmt_clock(s) == text


def test_only_main_hides_the_panel():
    assert agent_panel_lines([main_row()], 100) == []
    assert agent_panel_lines([], 100) == []


def test_rows_show_name_activity_description_since_elapsed_and_arrows():
    lines = plain([main_row(), row("a"), row("b", activity="執行 Grep", desc="scan tests", elapsed=12, up=3000, down=400)])
    assert lines[0].startswith("  ● main") and lines[0].endswith("2m 1s · ↑40.0k ↓3.0k")
    assert "◯ agent:a" in lines[1] and "執行 Read · survey auth · 自 14:02" in lines[1]
    assert lines[1].endswith("1m 3s · ↑12.0k ↓1.1k")
    assert "◯ agent:b" in lines[2] and "執行 Grep · scan tests" in lines[2] and lines[2].endswith("12s · ↑3.0k ↓400")
    cells = {t.cell_len for t in agent_panel_lines([main_row(), row("a")], 100)}
    assert cells == {100}                              # 右邊那塊都貼齊右緣


def test_done_is_green_check_and_failed_red_cross():
    texts = agent_panel_lines([main_row(), row("ok", status="done", activity=""), row("bad", status="failed", activity="")], 100)
    assert "✓ agent:ok" in texts[1].plain and "完成" in texts[1].plain
    assert "✗ agent:bad" in texts[2].plain and "失敗" in texts[2].plain
    assert any(s.style and "green" in str(s.style) for s in texts[1].spans)
    assert any(s.style and "red" in str(s.style) for s in texts[2].spans)


def test_more_than_five_rows_become_plus_n():
    rows = [main_row()] + [row(f"w{i}") for i in range(8)]
    lines = plain(rows)
    assert len(lines) == 6                      # main + 4 agents + 「+4」
    assert lines[-1].strip() == "+4"
    assert "w3" in lines[4] and "w4" not in "".join(lines)


def test_exactly_five_rows_have_no_plus_line():
    assert len(plain([main_row()] + [row(f"w{i}") for i in range(4)])) == 5


def test_more_than_three_idle_agents_collapse_into_one_row():
    idle = [row(f"i{i}", activity="") for i in range(4)]
    lines = plain([main_row(), row("busy"), *idle])
    assert len(lines) == 3
    assert "4 個閒置 agent" in lines[2]
    assert all("i0" not in l for l in lines)


def test_three_idle_agents_stay_separate():
    idle = [row(f"i{i}", activity="") for i in range(3)]
    assert len(plain([main_row(), *idle])) == 4


def test_waiting_on_background_shells_replaces_empty_activity():
    lines = plain([main_row(), row("a", activity="")], shells={"a": 2})
    assert "等待 2 個 shell" in lines[1]
    assert "等待" not in plain([main_row(), row("a", activity="執行 Read")], shells={"a": 2})[1]


def test_a_waiting_agent_is_not_idle():
    idle = [row(f"i{i}", activity="") for i in range(4)]
    lines = plain([main_row(), *idle], shells={"i0": 1})
    assert len(lines) == 5 and not any("閒置" in l for l in lines)     # 剩 3 個閒置，不收合


@pytest.mark.parametrize("width,gone,kept", [
    (100, [], ["自 14:02", "survey auth", "↑12.0k", "↓1.1k"]),
    (62, ["自 14:02"], ["survey auth", "↑12.0k"]),
    (48, ["自 14:02", "survey auth"], ["↑12.0k", "執行 Read"]),
    (40, ["自 14:02", "survey auth", "↑12.0k"], ["↓1.1k", "執行 Read", "1m 3s"]),
])
def test_narrow_widths_drop_since_then_description_then_up(width, gone, kept):
    text = "\n".join(plain([main_row(), row("a")], width))
    for g in gone:
        assert g not in text, (width, g)
    for k in kept:
        assert k in text, (width, k)


def test_no_line_is_wider_than_the_terminal():
    for width in (20, 30, 40, 60, 80, 120):
        for t in agent_panel_lines([main_row(), row("a"), row("兩個字", desc="中文描述很長很長很長")], width):
            assert t.cell_len <= width, (width, t.plain)


def seg(agents, shells, width, **kw) -> str:
    console = Console(width=width, force_terminal=False, legacy_windows=False)
    return status_line(console, task_bits=None, usage={"prompt_tokens": 5000, "completion_tokens": 900, "turns": 2},
                       ctx_tokens=9000, window=100000, agents=agents, shells=shells, **kw).plain


def test_status_row_shows_agents_and_background_tasks():
    text = seg(3, 5, 160)
    assert "← 3 agents · 5 個背景 shell · ↓ 管理" in text
    no_shells = seg(3, 0, 160)
    assert "← 3 agents · ↓ 管理" in no_shells
    assert "0 個背景任務" not in no_shells


def test_status_row_shows_shells_when_agents_zero_and_hides_when_empty():
    only_shells = seg(0, 4, 160)
    assert "agents" not in only_shells
    assert "← 4 個背景 shell · ↓ 管理" in only_shells
    empty = seg(0, 0, 160)
    assert "↓ 管理" not in empty
    assert "agents" not in empty
    assert "背景" not in empty


def test_agent_segment_is_dropped_first_on_a_narrow_terminal():
    """四級 80 欄裁切優先序：Tier 4（tokens）先於 Tier 3（agents）退讓；更窄時才丟 agents 並保留 Tier 2（ctx XX%）。"""
    from rich.cells import cell_len

    full = seg(3, 5, 160)
    narrow = seg(3, 5, cell_len(full) - 1)
    assert "↑5.0k" not in narrow
    assert "agents" in narrow and "ctx" in narrow

    tight = seg(3, 5, 36)
    assert "↑5.0k" not in tight and "agents" not in tight
    assert "ctx 9%" in tight
    assert "9.0k/100.0k" not in tight


def test_the_panel_prints_the_agent_type_not_the_internal_id():
    from dataclasses import replace
    rows = [replace(row("sub1"), title="General")]
    text = "\n".join(ln.plain for ln in agent_panel_lines(rows, 100))
    assert "General" in text and "sub1" not in text
