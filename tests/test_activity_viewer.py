"""Comprehensive tests for ADR 0018 & TUI polish (Items #2, #3, #6, #7, #8, #9)."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli.banner import welcome
from penna.cli.commands import COMMANDS, HANDLERS, App, all_slash_commands, cmd_clear
from penna.cli.idle_wake import IdleWake
from penna.cli.input_layer import Choice, InputRouter, format_choice_prefix
from penna.cli.keymap import (
    SCREEN_ACTION_SHORTCUTS,
)
from penna.cli.panels import agent as agent_panel_mod
from penna.cli.panels.activity import (
    STATUS_FILTER_LABELS,
    STATUS_FILTER_ORDER,
    ActivityItem,
    ActivityPanel,
)
from penna.cli.panels.agent import DONE_FADE_S, HEIGHT_HOLD_S, FooterHysteresis
from penna.cli.render import (
    STOP_LABELS,
    JsonOutput,
    Renderer,
    agent_status_text,
    agent_text,
    status_line,
)
from penna.cli.screen import HINTS, MAX_LINES, FullScreen, _Question
from penna.cli.theme import current_theme
from penna.cli.tui_state import AgentCard, Focus, ToolCard, cancel_running
from penna.runtime.subagent.registry import (
    DONE,
    DONE_VISIBLE_S,
    FAILED,
    MAIN,
    QUEUED,
    RUNNING,
    STOPPED,
    AgentRegistry,
    AgentRow,
)
from penna.runtime.usage import UsageTracker
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, bash_tools
from penna.utils import events as ev


def _flat_text(frags: list[tuple[str, str]]) -> str:
    return "".join(t for _, t in frags)


def _dummy_screen(*, cols: int = 80, rows: int = 24) -> FullScreen:
    out = DummyOutput()
    out.get_size = lambda: SimpleNamespace(columns=cols, rows=rows)  # type: ignore[method-assign]
    return FullScreen(output=out, mouse=False)


# ===========================================================================
# Item #2: Permission prompt single input (no duplicate inline mirror row)
# ===========================================================================

def test_item2_choice_fragments_has_no_duplicate_free_text_mirror_row():
    screen = _dummy_screen()
    choices = [
        Choice("y", "允許"),
        Choice("n", "拒絕並輸入替代指示", "直接打字附上理由"),
    ]
    q = _Question(prompt="  允許？", choices=choices, index=0, allow_free_text=True, free_mode=True)
    screen.question = q
    screen.input_area.text = "請改用安全做法"

    rendered = _flat_text(screen._choice_fragments())
    assert "請改用安全做法" not in rendered
    assert "(type something)" not in rendered
    assert "↑↓ 選擇或直接輸入 · Enter 確認 · Esc 取消" in rendered
    assert screen.input_area.text == "請改用安全做法"
    assert _flat_text(screen._prompt_fragments()) == "輸入："


# ===========================================================================
# Item #3: Remove /menu + clean choice numbering + >9 hotkey guard + windowing
# ===========================================================================

def test_item3_format_choice_prefix_avoids_numeric_duplication():
    assert format_choice_prefix(1, "1") == "1."
    assert format_choice_prefix(10, "10") == "10."
    assert format_choice_prefix(1, "y") == "1. [y]"
    assert format_choice_prefix(2, "n") == "2. [n]"


def test_item3_screen_and_console_choice_numbering_and_windowing():
    screen = _dummy_screen(cols=80, rows=14)
    # 14 rows -> max_visible = max(3, 14 - 9) = 5
    numeric_choices = [Choice(str(i), f"Option {i}") for i in range(1, 13)]
    screen.question = _Question(prompt="選擇項目：", choices=numeric_choices, index=0)

    rendered = _flat_text(screen._choice_fragments())
    assert "1. Option 1" in rendered
    assert "1. [1]" not in rendered
    assert "↓ 還有" in rendered
    assert "Option 12" not in rendered

    # Scroll near bottom: top indicator appears and item 12 becomes visible.
    screen.question.index = 11
    rendered_bottom = _flat_text(screen._choice_fragments())
    assert "↑ 還有" in rendered_bottom
    assert "12. Option 12" in rendered_bottom
    assert "12. [12]" not in rendered_bottom

    # Mnemonic keys still show [y]/[n].
    mnemonic = [Choice("y", "允許"), Choice("n", "拒絕")]
    screen.question = _Question(prompt="允許？", choices=mnemonic, index=0)
    rendered_m = _flat_text(screen._choice_fragments())
    assert "1. [y] 允許" in rendered_m
    assert "2. [n] 拒絕" in rendered_m


@pytest.mark.asyncio
async def test_item3_plain_console_choice_numbering():
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=80)
    router = InputRouter(con, force_fallback=True)
    choices = [Choice("1", "Alpha"), Choice("2", "Beta"), Choice("y", "Yes")]

    async def _feed() -> None:
        await asyncio.sleep(0.01)
        router._deliver("2")

    feeder = asyncio.create_task(_feed())
    ans = await router.ask_choice("選一個：", choices)
    await feeder
    assert ans == "2"
    out = buf.getvalue()
    assert "1. Alpha" in out
    assert "1. [1]" not in out
    assert "2. Beta" in out
    assert "3. [y] Yes" in out


def test_item3_hotkey_guard_for_more_than_9_choices():
    now = [10.0]
    out = DummyOutput()
    out.get_size = lambda: SimpleNamespace(columns=80, rows=24)  # type: ignore[method-assign]
    screen = FullScreen(output=out, mouse=False, guard_s=0.0, clock=lambda: now[0])
    picked: list[str] = []

    def _capture_pick(idx: int) -> None:
        picked.append(screen.question.choices[idx].resolved_value())  # type: ignore[union-attr]

    screen._pick = _capture_pick  # type: ignore[method-assign]
    hotkey_binding = next(
        b for b in screen._kb.bindings
        if b.handler.__name__ == "_hotkey"
    )

    # >9 choices: pressing '1' must NOT immediately pick item 1.
    screen.question = _Question(
        prompt="Pick:",
        choices=[Choice(str(i), f"Item {i}") for i in range(1, 13)],
        index=0,
        quiet_since=0.0,
    )
    hotkey_binding.handler(SimpleNamespace(data="1"))
    assert picked == []

    # <=9 choices: pressing '2' picks item 2 immediately.
    screen.question = _Question(
        prompt="Pick:",
        choices=[Choice(str(i), f"Item {i}") for i in range(1, 6)],
        index=0,
        quiet_since=0.0,
    )
    hotkey_binding.handler(SimpleNamespace(data="2"))
    assert picked == ["2"]


# ===========================================================================
# Item #6: Merged Agent(action="spawn") card + background + promote + compaction
# ===========================================================================

def test_item6_merged_spawn_card_and_non_spawn_stays_toolcard(tmp_path: Path):
    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    blocks: dict[str, Text] = {}
    renderer = Renderer(con, spills_dir=tmp_path / "spills")
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)

    # 1. Foreground spawn upgrades ToolCard("Agent") in-place into one AgentCard.
    renderer.handle(ev.ToolCall(id="call_spawn_1", name="Agent", args={"description": "audit repo", "prompt": "check"}))
    assert len(blocks) == 1
    first_key = next(iter(blocks))
    renderer.handle(ev.SubagentSpawned(
        name="sub1", title="Explore", description="audit repo", model="fast-1",
        background=False, label="audit repo", tool_call_id="call_spawn_1",
    ))
    assert list(blocks.keys()) == [first_key], "Must upgrade in-place with same block key (no duplicate card)"
    cards = renderer.ui_store.get().cards
    assert len(cards) == 1 and isinstance(cards[0], AgentCard)
    assert cards[0].id == first_key
    assert cards[0].activity == "思考中"

    # Fold subagent compaction into AgentCard.compaction_note without printing to main transcript.
    transcript_before = con.file.getvalue()
    renderer.handle(ev.CompactionStarted(agent="sub1", kind="summary", reason="threshold", tokens_before=89300))
    assert con.file.getvalue() == transcript_before
    c = renderer.ui_store.get().cards[0]
    assert isinstance(c, AgentCard) and c.compaction_note == "壓縮中..."

    renderer.handle(ev.CompactionDone(agent="sub1", kind="summary", tokens_before=89300, tokens_after=26300))
    assert con.file.getvalue() == transcript_before
    c = renderer.ui_store.get().cards[0]
    assert isinstance(c, AgentCard) and c.compaction_note == "壓縮 89.3k → 26.3k"
    assert "壓縮 89.3k → 26.3k" in agent_status_text(c)

    # Lead compaction still prints to main transcript.
    renderer.handle(ev.CompactionDone(agent="lead", kind="summary", tokens_before=50000, tokens_after=12000))
    assert "上下文已壓縮：50.0k → 12.0k tokens" in con.file.getvalue()

    # Subagent finishes with a very long report -> full text + spill_path preserved on merged AgentCard.
    long_report = "\n".join(f"finding line {i:04d}" for i in range(450))
    renderer.handle(ev.SubagentFinished(
        name="sub1", title="Explore", stop_reason="end_turn", turns=3,
        result_preview=long_report[:200], tool_calls=2, duration_s=4.2,
        prompt_tokens=1200, completion_tokens=300,
    ))
    renderer.handle(ev.ToolResult(
        tool_call_id="call_spawn_1",
        name="Agent",
        content=f"[subagent sub1 finished: end_turn, 3 turns]\n[note: worktree kept]\n{long_report}\n[subagent sub1 finished: end_turn, 3 turns, 2 tools]",
    ))
    assert len(renderer.ui_store.get().cards) == 1
    finished_card = renderer.ui_store.get().cards[0]
    assert isinstance(finished_card, AgentCard)
    assert finished_card.status == "done"
    assert "finding line 0449" in finished_card.result
    assert finished_card.spill_path != "" and Path(finished_card.spill_path).is_file()
    assert "worktree kept" in finished_card.meta_note
    Path(finished_card.spill_path).unlink(missing_ok=True)

    # 2. Agent(action="status") remains a normal ToolCard.
    renderer.handle(ev.ToolCall(id="call_status", name="Agent", args={"action": "status"}))
    renderer.handle(ev.ToolResult(tool_call_id="call_status", name="Agent", content="No subagents"))
    assert len(renderer.ui_store.get().cards) == 2
    assert isinstance(renderer.ui_store.get().cards[1], ToolCard)


def test_item6_background_spawn_and_promote_to_bg_stay_running_past_turn_end():
    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    blocks: dict[str, Text] = {}
    renderer = Renderer(con)
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)

    # Background spawn: immediate ToolResult must NOT flip card to done.
    renderer.handle(ev.ToolCall(id="call_bg", name="Agent", args={"description": "bg scan", "prompt": "go", "background": True}))
    renderer.handle(ev.SubagentSpawned(
        name="sub_bg", title="General", description="bg scan (background task_1)",
        model="m1", background=True, label="bg scan", tool_call_id="call_bg",
    ))
    renderer.handle(ev.ToolResult(
        tool_call_id="call_bg",
        name="Agent",
        content="[subagent sub_bg started in background: task_id=task_1, state=running, worktree=/tmp/wt, branch=penna/sub_bg]\n[note: auto note]\nIts final report will be delivered...",
    ))
    bg_card = renderer.ui_store.get().cards[0]
    assert isinstance(bg_card, AgentCard)
    assert bg_card.status == "running"
    assert bg_card.background is True
    assert "worktree=/tmp/wt" in bg_card.meta_note
    assert "auto note" in bg_card.meta_note

    # Foreground spawn promoted via SubagentBackgrounded: turn end must NOT mark it 已中斷!
    renderer.handle(ev.ToolCall(id="call_fg", name="Agent", args={"description": "fg promoted", "prompt": "go", "background": False}))
    renderer.handle(ev.SubagentSpawned(
        name="sub_fg", title="General", description="fg promoted",
        model="m1", background=False, label="fg promoted", tool_call_id="call_fg",
    ))
    renderer.handle(ev.SubagentBackgrounded(name="sub_fg", tool_call_id="call_fg"))
    renderer.handle(ev.ToolResult(
        tool_call_id="call_fg",
        name="Agent",
        content="Subagent moved to background as task task_2 (worktree=/tmp/wt2, branch=b2).",
    ))
    # Simulate turn end (cancel_running): promoted background card stays running!
    renderer.end_request()
    cards = {c.name: c for c in renderer.ui_store.get().cards if isinstance(c, AgentCard)}
    assert cards["sub_fg"].background is True
    assert cards["sub_fg"].status == "running"
    assert cards["sub_fg"].label != "已中斷"

    # Background spawn with immediate error ToolResult DOES mark failed.
    renderer.handle(ev.ToolCall(id="call_bg_err", name="Agent", args={"description": "bg fail", "prompt": "go", "background": True}))
    renderer.handle(ev.SubagentSpawned(
        name="sub_err", title="General", description="bg fail",
        model="m1", background=True, label="bg fail", tool_call_id="call_bg_err",
    ))
    renderer.handle(ev.ToolResult(
        tool_call_id="call_bg_err", name="Agent", content="killed immediately", is_error=True,
    ))
    err_card = next(c for c in renderer.ui_store.get().cards if isinstance(c, AgentCard) and c.name == "sub_err")
    assert err_card.status == "failed"


def test_item6_expanded_agent_card_caps_lines_well_below_max_lines():
    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    many_children = tuple(
        ToolCard(
            id=f"child{i}",
            name="Bash",
            agent="lead",
            args_summary=f"cmd {i}",
            state="success",
            content="\n".join(f"line {j}" for j in range(120)),
        )
        for i in range(80)
    )
    card = AgentCard(
        id="agent1",
        name="sub1",
        title="General",
        description="huge run",
        status="done",
        summary="80 次工具",
        result="\n".join(f"report {i}" for i in range(500)),
        children=many_children,
        spill_path="/tmp/fake-spill.txt",
    )
    rendered = agent_text(con, card, expanded=True)
    line_count = len(rendered.plain.splitlines())
    assert line_count < MAX_LINES
    assert line_count <= 430
    assert "子工具輸出未顯示" in rendered.plain
    assert "/pager 檢視" in rendered.plain


def test_item6_agent_registry_initial_thinking_compaction_permission_and_pause_eviction():
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", description="scan", model="m1", background=True, usage=UsageTracker())
    snap = reg.snapshot()
    assert snap[0].activity == "思考中"

    reg.observe("sub1", ev.ToolCall(id="t1", name="Read", args={"file_path": "a.py"}))
    assert reg.snapshot()[0].activity == "執行 Read"

    reg.observe("sub1", ev.TurnStart(turn=2))
    assert reg.snapshot()[0].activity == "思考中"

    reg.observe("sub1", ev.CompactionStarted(kind="summary", reason="threshold", tokens_before=89300))
    assert reg.snapshot()[0].activity == "壓縮中..."

    reg.observe("sub1", ev.CompactionDone(kind="summary", tokens_before=89300, tokens_after=26300))
    assert reg.snapshot()[0].activity == "壓縮 89.3k → 26.3k"

    reg.observe("sub1", ev.PermissionRequest(tool_call_id="t2", tool="Bash", args={"command": "rm"}, reason="check"))
    assert "等待核准" in reg.snapshot()[0].activity

    log = reg.transcript("sub1")
    assert any("壓縮 89.3k → 26.3k" in ln for ln in log)
    assert any("等待核准 Bash" in ln for ln in log)

    # Finished agent evicts after DONE_VISIBLE_S normally, but stays when pause_eviction=True.
    reg.finish("sub1", DONE)
    future = time.monotonic() + DONE_VISIBLE_S + 5.0
    assert reg.snapshot(future) == []
    paused = reg.snapshot(future, pause_eviction=True)
    assert len(paused) == 1 and paused[0].name == "sub1"


def test_item6_clear_transcript_resets_renderer_maps():
    screen = _dummy_screen()
    renderer = Renderer(screen.console, ui_store=screen.ui.store)
    renderer.card_sink = screen.put_card
    screen.on_clear_transcript = renderer.reset_cards

    renderer.handle(ev.ToolCall(id="c1", name="Agent", args={"description": "x", "prompt": "y"}))
    renderer.handle(ev.SubagentSpawned(name="sub1", title="General", description="x", tool_call_id="c1"))
    assert renderer._agent_cards and renderer._card_id_by_call_id and renderer._agent_name_by_call_id

    screen.clear_transcript()
    assert renderer._agent_cards == {}
    assert renderer._card_id_by_call_id == {}
    assert renderer._agent_name_by_call_id == {}
    assert renderer._child_calls == {}
    assert screen.ui.store.get().cards == ()


# ===========================================================================
# Items #7 & #8: Zero-Jitter Status Bar + Alt+J ActivityPanel + Retire Commands + Monitor
# ===========================================================================

def _enter_toolbar(panel: ActivityPanel) -> None:
    if panel.zone == "tabs":
        panel.handle("down")
    elif panel.zone == "body":
        for _ in range(200):
            if panel.zone == "toolbar":
                break
            panel.handle("up")
    assert panel.zone == "toolbar"


def _trigger_toolbar_action(panel: ActivityPanel, action_id: str) -> None:
    _enter_toolbar(panel)
    assert panel.toolbar_focus is not None
    seen: set[str] = set()
    while panel.toolbar_focus != action_id:
        assert panel.toolbar_focus not in seen, f"toolbar action {action_id!r} not in {seen}"
        seen.add(panel.toolbar_focus)
        panel.handle("right")
    panel.handle("enter")


def _trigger_strip_action(panel: ActivityPanel, action_id: str) -> None:
    assert panel.zone == "body"
    item = panel.selected_item()
    assert item is not None
    buttons = panel._row_buttons(item)
    seen: set[str] = set()
    while panel.strip.resolve(buttons) != action_id:
        cur = panel.strip.resolve(buttons)
        assert cur is not None and cur not in seen, f"strip action {action_id!r} not in {seen}"
        seen.add(cur)
        panel.handle("right")
    panel.handle("enter")


def test_item7_retired_commands_and_jobs_restored():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("penna.cli.jobs_panel")

    cmd_names = {c.name for c in COMMANDS}
    slash_names = {name for name, _ in all_slash_commands(None)}
    assert "/jobs" in cmd_names
    assert "/jobs" in HANDLERS
    assert "/jobs" in slash_names
    for retired in ("/bg", "/menu"):
        assert retired not in cmd_names
        assert retired not in HANDLERS
        assert retired not in slash_names


@pytest.mark.asyncio
async def test_item8_monitor_tool_scoped_strictly_to_background_shell_jobs():
    tools = {t.name: t for t in bash_tools()}
    mon = tools["Monitor"]
    assert "Background Shell Job" in mon.description
    assert "Subagent" in mon.description or "subagent" in mon.description

    ctx = ToolContext(workdir=Path.cwd(), agent_name="lead", jobs=JobManager())
    res = await mon.run({"job_id": "task_1", "description": "bad attach"}, ctx)
    assert res.is_error is True
    assert "Background Subagent" in res.content
    assert 'Agent(action="status"' in res.content


def test_item7_fixed_single_line_status_bar_80_col_badges_and_no_footer_panel():
    screen = _dummy_screen(cols=80, rows=24)
    assert not hasattr(screen, "_panel_fragments")
    assert not hasattr(screen, "panel_fn")

    con80 = Console(file=io.StringIO(), force_terminal=False, width=80)
    line = status_line(
        con80,
        task_bits=[Text("背景執行中", style="cyan")],
        usage={"prompt_tokens": 12000, "completion_tokens": 3400, "turns": 4},
        ctx_tokens=42000,
        window=100000,
        mode="acceptEdits",
        agents=1,
        shells=1,
        activity_tags=["memory"],
    )
    assert line.cell_len <= 80
    assert "\n" not in line.plain
    assert line.plain.startswith("⏺ ")
    assert line.spans[0].style == current_theme().highlight_fg
    assert "←" not in line.plain
    assert "↓ 管理" not in line.plain
    assert "Alt+J" not in line.plain
    assert "Ctrl+G" not in line.plain
    assert "1a 1s" in line.plain or ("1 agent" in line.plain and "1 shell" in line.plain)

    # Wide terminal shows full badge + transient tag inline.
    con140 = Console(file=io.StringIO(), force_terminal=False, width=140)
    wide = status_line(
        con140,
        task_bits=[Text("背景執行中", style="cyan")],
        usage={"prompt_tokens": 12000, "completion_tokens": 3400, "turns": 4},
        ctx_tokens=42000,
        window=100000,
        mode="default",
        agents=1,
        shells=0,
        activity_tags=["memory"],
    )
    assert wide.cell_len <= 140
    assert "1 agent" in wide.plain
    assert "memory" in wide.plain
    assert "Alt+J" not in wide.plain
    assert "Ctrl+G" not in wide.plain
    assert "←" not in wide.plain
    assert "↓ 管理" not in wide.plain


def test_item7_bare_down_arrow_never_opens_modal():
    screen = _dummy_screen()
    opened = [False]
    screen.on_open_activity_viewer = lambda *_a, **_kw: (opened.__setitem__(0, True), None)[1]
    down_handlers = [
        b for b in screen._kb.bindings
        if len(b.keys) == 1 and str(b.keys[0]).lower().endswith("down")
    ]
    # None of the composer bindings should be the old _enter_panel handler.
    assert not any(b.handler.__name__ == "_enter_panel" for b in down_handlers)
    assert opened[0] is False
    assert screen.panel is None


def test_item8_activity_panel_list_detail_cycling_detach_stop_and_single_level_esc():
    stopped: list[str] = []
    detached: list[str] = []
    items = [
        ActivityItem(
            id="sub1", kind="agent", title="Explore", description="scan code",
            model="fast-1", status=RUNNING, activity="", elapsed_s=12.0,
            prompt_tokens=1500, completion_tokens=400, stoppable=True,
        ),
        ActivityItem(
            id="bg_1", kind="monitor", title="bg_1", description="tail app.log",
            status=RUNNING, activity="監控中", elapsed_s=25.0,
            stoppable=True, attached_monitor=True, is_monitor=True, monitor_events=3,
        ),
        ActivityItem(
            id="sub2", kind="agent", title="General", description="write tests",
            model="pro-1", status=RUNNING, activity="等待核准 Bash", elapsed_s=8.0,
            stoppable=True,
        ),
    ]
    logs = {
        "sub1": ["● Read(a.py)", "  ⎿ ok"],
        "bg_1": ["line 1", "ERROR boom"],
        "sub2": ["? 等待核准 Bash：rm -rf"],
    }

    def _stop(item_id: str) -> tuple[bool, str]:
        stopped.append(item_id)
        for i, it in enumerate(items):
            if it.id == item_id:
                items[i] = ActivityItem(**{**it.__dict__, "status": STOPPED, "stoppable": False})
        return True, f"已停止 {item_id}"

    def _detach(job_id: str) -> tuple[bool, str]:
        detached.append(job_id)
        for i, it in enumerate(items):
            if it.id == job_id:
                items[i] = ActivityItem(**{**it.__dict__, "kind": "shell", "attached_monitor": False, "is_monitor": False, "activity": "tail app.log"})
        return True, f"已解除掛載監看 {job_id}"

    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        fetch_log=lambda item_id: logs.get(item_id, []),
        stop_item=_stop,
        detach_monitor=_detach,
    )

    # Render list at 80 cols: accurate statuses, NO false "閒置".
    list_text = _flat_text(panel.render(80, 20))
    assert "背景活動檢視" in list_text
    assert "思考中" in list_text
    assert "監控中" in list_text
    assert "等待核准" in list_text
    assert "閒置" not in list_text

    # Arrow navigation (no memorized j/k/g/G/Home/End/Tab shortcuts).
    panel.handle("down")
    assert panel.selected_item().id == "bg_1"  # type: ignore[union-attr]
    panel.handle("end")
    assert panel.selected_item().id == "bg_1"  # type: ignore[union-attr]
    panel.handle("home")
    assert panel.selected_item().id == "bg_1"  # type: ignore[union-attr]
    panel.handle("up")
    assert panel.selected_item().id == "sub1"  # type: ignore[union-attr]

    # Enter executes default safe inline strip action [檢視] -> opens detail subview!
    panel.handle("enter")
    assert panel.subview == "detail"
    detail_1 = _flat_text(panel.render(80, 20))
    assert "● Read(a.py)" in detail_1
    assert "1/3" in detail_1

    # Bare Left/Right in detail body are no-ops (no hidden item-cycling shortcuts).
    panel.handle("right")
    assert panel.selected_item().id == "sub1"  # type: ignore[union-attr]

    # Toolbar [下一筆] cycles to bg_1.
    _trigger_toolbar_action(panel, "next")
    assert panel.selected_item().id == "bg_1"  # type: ignore[union-attr]
    detail_2 = _flat_text(panel.render(80, 20))
    assert "ERROR boom" in detail_2

    # Toolbar [解除監控] detaches attached Monitor Stream on bg_1.
    _trigger_toolbar_action(panel, "detach")
    assert detached == ["bg_1"]
    assert panel.selected_item().attached_monitor is False  # type: ignore[union-attr]

    # Toolbar [停止] enters in-place confirmation defaulting to [取消]; Enter cancels without stopping!
    _trigger_toolbar_action(panel, "stop")
    assert panel.toolbar_confirm is not None
    assert panel.toolbar_confirm.action_id == "stop"
    assert panel.toolbar_confirm_focus == "cancel"
    panel.handle("enter")
    assert panel.toolbar_confirm is None
    assert stopped == []

    # Neither y nor n acts during confirmation (strict 6-key D-pad); Esc unwinds confirm only.
    _trigger_toolbar_action(panel, "stop")
    assert panel.toolbar_confirm is not None
    panel.insert("y")
    panel.insert("n")
    assert panel.toolbar_confirm is not None
    assert stopped == []
    panel.handle("escape")
    assert panel.toolbar_confirm is None
    assert panel.subview == "detail"
    assert stopped == []

    # Selecting [確認停止] + Enter stops bg_1.
    _trigger_toolbar_action(panel, "stop")
    panel.handle("left")
    assert panel.toolbar_confirm_focus == "confirm"
    panel.handle("enter")
    assert stopped == ["bg_1"]
    assert panel.selected_item().status == STOPPED  # type: ignore[union-attr]

    # Esc steps back ONE level in /jobs: detail -> list -> close.
    panel.handle("escape")
    assert panel.subview == "list"
    assert panel.closed is False
    panel.handle("escape")
    assert panel.closed is True


def test_p1_single_item_subagent_view_hides_jobs_chrome_and_esc_closes_directly():
    items = [
        ActivityItem(id="sub1", kind="agent", title="Explore", status=RUNNING, activity="執行 Read"),
        ActivityItem(id="sub2", kind="agent", title="General", status=RUNNING, activity="思考中"),
    ]
    logs = {"sub1": ["● Read(src/app.py)"], "sub2": ["● Grep(foo)"]}
    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        fetch_log=lambda item_id: logs.get(item_id, []),
        initial_id="sub1",
        initial_subview="detail",
        single_item=True,
    )
    rendered = _flat_text(panel.render(90, 20))
    assert "背景活動檢視" not in rendered
    assert "● Read(src/app.py)" in rendered
    assert "[返回主對話]" not in rendered

    # Left/Right do NOT cycle to other background activities in single-item mode
    panel.handle("right")
    assert panel.selected_item().id == "sub1"  # type: ignore[union-attr]

    # Esc returns directly to main conversation (closes immediately, never drops to list view)
    panel.handle("escape")
    assert panel.closed is True
    assert panel.subview == "detail"


@pytest.mark.asyncio
async def test_item8_wait_for_approval_slot_defers_while_modal_open_no_deadlock():
    screen = _dummy_screen()
    panel = ActivityPanel(fetch_items=lambda: [])
    modal_task = asyncio.create_task(screen.open_panel(panel))
    await asyncio.sleep(0.02)
    assert screen.panel is panel

    # While modal is open, approval must defer (even with empty composer and defer_when_drafting=False)
    # and increment pending_approvals so the top hairline rule shows ⚠ 待核准 (without duplicating in status bar)!
    slot_acquired = asyncio.Event()

    async def _approval_flow() -> None:
        await screen.wait_for_approval_slot(defer_when_drafting=False)
        slot_acquired.set()
        async with screen._ask_lock:
            pass

    approval_task = asyncio.create_task(_approval_flow())
    await asyncio.sleep(0.02)
    assert not slot_acquired.is_set()
    assert screen.ui.store.get().pending_approvals == 1
    assert "⚠ 待核准" in _flat_text(screen._rule_fragments())
    assert "⚠ 待核准" not in _flat_text(screen._status_prefix()[0])

    # Closing the modal wakes wait_for_approval_slot and releases _ask_lock with zero deadlock!
    screen._close_panel()
    await asyncio.wait_for(modal_task, timeout=2.0)
    await asyncio.wait_for(approval_task, timeout=2.0)
    assert slot_acquired.is_set()
    assert screen.ui.store.get().pending_approvals == 0


def test_item8_idle_wake_pauses_while_modal_open():
    modal_open = [True]
    wake = IdleWake(
        has_notices=lambda: True,
        has_draft=lambda: False,
        notify=lambda _msg: None,
        is_blocked=lambda: modal_open[0],
    )
    assert wake.ready() is False
    modal_open[0] = False
    assert wake.ready() is True


# ===========================================================================
# Item #9: /clear redraws welcome banner + restricted mode notice
# ===========================================================================

def test_item9_banner_restricted_notice():
    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    con.print(welcome(version="1.0.0", model="m1", workdir="/repo", mode="default", session_id="s1", restricted=False))
    assert "受限模式" not in con.file.getvalue()

    con2 = Console(file=io.StringIO(), force_terminal=False, width=100)
    con2.print(welcome(version="1.0.0", model="m1", workdir="/repo", mode="default", session_id="s1", restricted=True))
    out2 = con2.file.getvalue()
    assert "Welcome to penna" in out2
    assert "受限模式（專案設定/Skill/Agent 未載入，輸入 /trust 管理）" in out2


@pytest.mark.asyncio
async def test_item9_cmd_clear_redraws_welcome_banner_and_resets_cards():
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=100)
    cleared_transcript = [False]
    reset_cards_called = [False]

    class _FakeScreen:
        def clear_transcript(self) -> None:
            cleared_transcript[0] = True
            buf.seek(0)
            buf.truncate(0)

    class _FakeAgent:
        def __init__(self) -> None:
            self.lead_model = SimpleNamespace(name="test-model", base_url="http://localhost:8000", context_window=65536)
            self.scope = SimpleNamespace(
                workdir=Path("/tmp/work"),
                model=self.lead_model,
                session=SimpleNamespace(id="sess-clear-1", replace=lambda msgs: None),
                injected_memories=set(),
                usage=SimpleNamespace(reset=lambda: None),
            )
            self.config = SimpleNamespace(mode="plan")
            self.services = SimpleNamespace(
                memory_extractor=SimpleNamespace(reset=lambda n: None),
                model_pool=SimpleNamespace(is_configured=True),
            )

        async def end_session(self, _reason: str) -> list[Any]:
            return []

        async def begin_session(self, _reason: str) -> list[Any]:
            return []

        def discard_sidecar(self, _reason: str) -> None:
            pass

        def refresh_system_prompt(self) -> None:
            pass

    app = App(
        console=con,
        agent=_FakeAgent(),
        renderer=SimpleNamespace(handle=lambda e: None, reset_cards=lambda: reset_cards_called.__setitem__(0, True)),
        cfg=SimpleNamespace(model="test-model", base_url="http://localhost:8000", restrict_project=True),
        input_layer=SimpleNamespace(screen=_FakeScreen()),
    )

    con.print("OLD CONVERSATION TEXT")
    await cmd_clear(app, "")
    out = buf.getvalue()
    assert cleared_transcript[0] is True
    assert reset_cards_called[0] is True
    assert "OLD CONVERSATION TEXT" not in out
    assert "Welcome to penna" in out
    assert "test-model" in out
    assert "plan" in out
    assert "受限模式" in out
    assert "已清空畫面與對話上下文" not in out


# ===========================================================================
# Calm Live Subagent / Shell Footer: Two-Stage Anti-Jitter Hysteresis & Nav
# ===========================================================================

def _make_row(
    name: str,
    *,
    kind: str = "agent",
    status: str = RUNNING,
    activity: str = "思考中",
    title: str = "",
    model: str = "m1",
    long_lived: bool | None = None,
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
        elapsed_s=12.0,
        prompt_tokens=1000,
        completion_tokens=200,
        stoppable=(status == RUNNING and name != MAIN),
        kind=kind,
        long_lived=(kind not in ("memory", "classifier", "recall", "hook", "summary")) if long_lived is None else long_lived,
        finished_at=finished_at,
    )


def test_footer_hysteresis_two_stage_fade_and_height_hold_exact_timing():
    assert DONE_FADE_S == 5.0
    assert HEIGHT_HOLD_S == 0.0
    assert not hasattr(agent_panel_mod, "IDLE_COLLAPSE_OVER")

    main = _make_row(MAIN, kind=MAIN, activity="")
    sub_run = _make_row("sub1", kind="agent", status=RUNNING, activity="執行 Read", title="Explore")
    sub_done = _make_row("sub1", kind="agent", status=DONE, activity="", title="Explore", finished_at=0.0)

    # Default FooterHysteresis(): 5s TTL direct removal + immediate auto-collapse (no blank padding).
    default_hyst = FooterHysteresis()
    lines_run = default_hyst.render([main, sub_run], 100, now=0.0)
    assert len(lines_run) == 2
    assert default_hyst.held_rows == 2
    assert "main" in lines_run[0].plain
    assert "執行 Read" in lines_run[1].plain

    # Finishes at t=0.0 -> immediately removed from Live Deck and auto-collapsed to [].
    assert default_hyst.render([main, sub_done], 100, now=4.9) == []
    assert default_hyst.held_rows == 0
    assert default_hyst.selectable_rows([main, sub_done], 4.9) == []

    # Opt-in height_hold_s=10.0 still holds blank height until t=10.0s and shrinks after.
    hyst = FooterHysteresis(height_hold_s=10.0)
    assert len(hyst.render([main, sub_run], 100, now=0.0)) == 2
    lines_50 = hyst.render([main, sub_done], 100, now=5.0)
    assert len(lines_50) == 2
    assert [ln.plain for ln in lines_50] == ["", ""]
    assert hyst.held_rows == 2
    assert hyst.selectable_rows([main, sub_done], 5.0) == []

    lines_149 = hyst.render([main, sub_done], 100, now=14.9)
    assert len(lines_149) == 2
    assert [ln.plain for ln in lines_149] == ["", ""]
    assert hyst.held_rows == 2

    lines_150 = hyst.render([main, sub_done], 100, now=15.0)
    assert lines_150 == []
    assert hyst.held_rows == 0


def test_footer_hysteresis_new_subagent_during_hold_reuses_height_zero_shift():
    hyst = FooterHysteresis(height_hold_s=10.0)
    main = _make_row(MAIN, kind=MAIN, activity="")
    sub1_run = _make_row("sub1", kind="agent", status=RUNNING, activity="執行 Grep", title="Explore")
    sub1_done = _make_row("sub1", kind="agent", status=DONE, activity="", title="Explore", finished_at=0.0)
    sub2_run = _make_row("sub2", kind="agent", status=RUNNING, activity="思考中", title="General")

    assert len(hyst.render([main, sub1_run], 100, now=0.0)) == 2
    held = hyst.render([main, sub1_done], 100, now=5.0)
    assert len(held) == 2 and [ln.plain for ln in held] == ["", ""]

    # New subagent starts at t=8.0s during the 10s hold -> reuses held height with zero shift!
    reused = hyst.render([main, sub1_done, sub2_run], 100, now=8.0)
    assert len(reused) == 2
    assert "sub2" in reused[1].plain or "General" in reused[1].plain
    assert "思考中" in reused[1].plain
    assert hyst.held_rows == 2

    # Even past t=15.0s, sub2 stays visible at height 2 without spurious shrink.
    still = hyst.render([main, sub2_run], 100, now=20.0)
    assert len(still) == 2
    assert "思考中" in still[1].plain


def test_footer_hysteresis_excludes_transient_system_activities_and_never_collapses_idle():
    hyst = FooterHysteresis()
    main = _make_row(MAIN, kind=MAIN, activity="")
    transients = [
        _make_row("act_mem", kind="memory", status=RUNNING, activity="記憶更新"),
        _make_row("act_cls", kind="classifier", status=RUNNING, activity="權限分類"),
        _make_row("act_rec", kind="recall", status=RUNNING, activity="回憶檢索"),
        _make_row("act_hk", kind="hook", status=RUNNING, activity="執行 Hook"),
        _make_row("act_sum", kind="summary", status=RUNNING, activity="背景摘要"),
    ]
    # Only transient system rows -> footer stays completely empty (0 rows).
    assert hyst.render([main, *transients], 100, now=0.0) == []
    assert hyst.selectable_rows([main, *transients], 0.0) == []
    assert hyst.held_rows == 0

    # Long-lived shell + 5 running agents with empty activity -> zero transient rows, zero "閒置" collapse!
    agents = [_make_row(f"sub{i}", kind="agent", status=RUNNING, activity="", title=f"W{i}") for i in range(1, 6)]
    shell = _make_row("bg_1", kind="shell", status=RUNNING, activity="監控中", title="bg_1")
    lines = hyst.render([main, *transients, shell, *agents], 120, now=1.0)
    joined = "\n".join(ln.plain for ln in lines)
    for bad in ("memory", "classifier", "recall", "hook", "summary", "閒置"):
        assert bad not in joined
    assert "shell:bg_1" in joined
    assert "思考中" in joined
    assert "+2" in joined


def test_footer_hysteresis_pause_fade_and_reset_and_fallback_done_seen_at():
    main = _make_row(MAIN, kind=MAIN, activity="")
    sub_run = _make_row("sub1", kind="agent", status=RUNNING, activity="執行 Bash", title="Runner")
    # Missing finished_at exercises _done_seen_at fallback.
    sub_done_no_ts = _make_row("sub1", kind="agent", status=DONE, activity="", title="Runner", finished_at=None)

    # Default FooterHysteresis(): terminal rows are immediately excluded from Live Deck.
    default_hyst = FooterHysteresis()
    assert len(default_hyst.render([main, sub_run], 100, now=0.0)) == 2
    assert default_hyst.render([main, sub_done_no_ts], 100, now=10.0) == []
    assert default_hyst.held_rows == 0

    # Opt-in height_hold_s=10.0: pause_fade during Stage 2 prevents shrink, and reset() clears held height.
    hyst = FooterHysteresis(height_hold_s=10.0)
    assert len(hyst.render([main, sub_run], 100, now=0.0)) == 2
    faded = hyst.render([main, sub_done_no_ts], 100, now=20.0, pause_fade=False)
    assert len(faded) == 2 and [ln.plain for ln in faded] == ["", ""]

    still_held = hyst.render([main, sub_done_no_ts], 100, now=35.0, pause_fade=True)
    assert len(still_held) == 2 and [ln.plain for ln in still_held] == ["", ""]

    hyst.reset()
    assert hyst.held_rows == 0
    assert hyst.render([main], 100, now=35.0) == []


@pytest.mark.asyncio
async def test_footer_keyboard_navigation_detail_jump_safe_keys_and_approval_deferral():
    from prompt_toolkit.input import create_pipe_input

    main = _make_row(MAIN, kind=MAIN, activity="")
    sub1 = _make_row("sub1", kind="agent", status=RUNNING, activity="執行 Read", title="Explore")
    sub2 = _make_row("sub2", kind="agent", status=RUNNING, activity="思考中", title="General")
    rows = [main, sub1, sub2]
    hyst = FooterHysteresis()

    interrupted = [False]
    rewound = [False]
    reset_called = [False]
    opened_args: list[tuple[str | None, str, bool]] = []
    clock = [100.0]

    items = [
        ActivityItem(id="sub1", kind="agent", title="Explore", status=RUNNING, activity="執行 Read", elapsed_s=10.0),
        ActivityItem(id="sub2", kind="agent", title="General", status=RUNNING, activity="思考中", elapsed_s=5.0),
    ]
    logs = {"sub1": ["● Read(src/penna/cli/screen.py)"], "sub2": ["思考中…"]}

    def _open_viewer(
        initial_id: str | None = None,
        initial_subview: str = "list",
        *,
        single_item: bool = False,
    ) -> ActivityPanel:
        opened_args.append((initial_id, initial_subview, single_item))
        return ActivityPanel(
            fetch_items=lambda: list(items),
            fetch_log=lambda iid: logs.get(iid, []),
            refresh_interval_s=0.0,
            initial_id=initial_id,
            initial_subview="detail" if (single_item or initial_subview == "detail") else "list",
            single_item=single_item,
        )

    out = DummyOutput()
    out.get_size = lambda: SimpleNamespace(columns=100, rows=28)  # type: ignore[method-assign]
    with create_pipe_input() as pipe_in:
        screen = FullScreen(input=pipe_in, output=out, mouse=False, guard_s=0.0, clock=lambda: clock[0])
        screen._replayed = True
        screen.is_idle = lambda: False  # Simulate active turn to prove Esc in footer does NOT interrupt!
        screen.on_interrupt = lambda: (interrupted.__setitem__(0, True), True)[1]
        screen.on_rewind = lambda: rewound.__setitem__(0, True)
        screen.on_open_activity_viewer = _open_viewer
        screen.footer_fn = lambda w, sel, pause: hyst.render(rows, w, now=clock[0], selected=sel, pause_fade=pause)
        screen.footer_selectable_fn = lambda sel, pause: hyst.selectable_rows(rows, clock[0], selected=sel, pause_fade=pause)
        screen.on_reset_footer = lambda: (reset_called.__setitem__(0, True), hyst.reset())[1]

        run_task = asyncio.create_task(screen.run())
        try:
            async def _wait(cond, timeout: float = 2.0) -> None:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                while not cond():
                    if loop.time() > deadline:
                        raise AssertionError("Timed out waiting for condition")
                    await asyncio.sleep(0.01)

            await _wait(lambda: screen.app.is_running)

            # Down arrow on empty composer highlights row 0 (sub1) without opening modal!
            pipe_in.send_text("\x1b[B")
            await _wait(lambda: screen._footer_sel == "sub1")
            assert screen.panel is None
            assert screen.in_footer is True

            # IdleWake is blocked while footer is highlighted.
            wake = IdleWake(
                has_notices=lambda: True,
                has_draft=lambda: False,
                notify=lambda _msg: None,
                is_blocked=lambda: screen.panel is not None or screen.in_footer,
            )
            assert wake.ready() is False

            # Pending approval defers while footer is highlighted!
            slot_acquired = asyncio.Event()

            async def _approval() -> None:
                await screen.wait_for_approval_slot(defer_when_drafting=False)
                slot_acquired.set()

            approval_task = asyncio.create_task(_approval())
            await asyncio.sleep(0.03)
            assert not slot_acquired.is_set()

            # Non-dock keys (Left, Right, Tab, Shift+Tab, Space, Home, End, j, k, g, G, q, printable)
            # are strictly ignored in footer and never kick back to composer or open details!
            for seq in (
                "\x1b[D",
                "\x1b[C",
                "\t",
                "\x1b[Z",
                " ",
                "\x1b[H",
                "\x1b[F",
                "j",
                "k",
                "g",
                "G",
                "q",
                "z",
            ):
                pipe_in.send_text(seq)
                await asyncio.sleep(0.02)
            assert screen._footer_sel == "sub1"
            assert screen.panel is None
            assert screen.input_area.text == ""

            # Strict ↑/↓ row stepping.
            pipe_in.send_text("\x1b[B")
            await _wait(lambda: screen._footer_sel == "sub2")
            pipe_in.send_text("\x1b[A")
            await _wait(lambda: screen._footer_sel == "sub1")
            pipe_in.send_text("\x1b[A")
            await _wait(lambda: screen._footer_sel is None)
            await asyncio.wait_for(approval_task, timeout=2.0)
            assert slot_acquired.is_set()
            assert wake.ready() is True

            # Enter footer again -> Esc exits cleanly WITHOUT interrupting active turn or arming rewind!
            pipe_in.send_text("\x1b[B")
            await _wait(lambda: screen._footer_sel == "sub1")
            pipe_in.send_text("\x1b")
            await _wait(lambda: screen._footer_sel is None)
            assert interrupted[0] is False
            assert rewound[0] is False

            pipe_in.send_text("\x1b[B")
            await _wait(lambda: screen._footer_sel == "sub1")
            pipe_in.send_text("\x1b[B")
            await _wait(lambda: screen._footer_sel == "sub2")
            pipe_in.send_text("\r")
            await _wait(lambda: screen.panel is not None)
            assert opened_args[-1] == ("sub2", "detail", True)
            assert screen.panel.single_item is True
            assert screen.panel.subview == "detail"
            assert screen.panel.selected_item().id == "sub2"
            assert screen._footer_sel is None  # cleared so closing modal never traps user

            pipe_in.send_text("\x1b")
            await _wait(lambda: screen.panel is None)
            assert screen._footer_sel is None

            # Neither Ctrl+G nor Alt+J opens ActivityPanel (use /agents instead).
            before_count = len(opened_args)
            pipe_in.send_text("\x07")
            pipe_in.send_text("\x1bj")
            await asyncio.sleep(0.05)
            assert screen.panel is None
            assert len(opened_args) == before_count

            # clear_transcript() calls on_reset_footer and resets held height.
            screen.clear_transcript()
            assert reset_called[0] is True
            assert hyst.held_rows == 0
        finally:
            screen._close_panel()
            screen.close()
            await run_task


def test_activity_viewer_shortcuts_removed_while_search_keeps_ctrl_g():
    assert all(k not in ("Alt+J", "Ctrl+G") for k, _ in SCREEN_ACTION_SHORTCUTS)
    assert any("Ctrl+G" in k for k, _ in HINTS[Focus.SEARCH])

    bg_card = AgentCard("a1", "sub1", "explore", background=True, status="running", activity="思考中")
    status = agent_status_text(bg_card)
    assert "/jobs" in status
    assert "Alt+J" not in status
    assert "Ctrl+G" not in status


def test_json_output_includes_non_empty_error_on_failed_done():
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(False, "sess-1", write=lambda line: emitted.append(json.loads(line)))

    # 1. Error message captured from prior ev.Error when Done.terminal lacks message
    out.begin_request()
    out.handle(ev.Error(message="HTTP 502 Bad Gateway"))
    out.handle(ev.Done(final_text="", stop_reason="error", turns=0, terminal=ev.TerminalError(message="")))
    assert len(emitted) == 1
    assert emitted[-1]["type"] == "result"
    assert emitted[-1]["ok"] is False
    assert emitted[-1]["error"] == "HTTP 502 Bad Gateway"

    # 2. TerminalError.message takes precedence when present
    out.begin_request()
    out.handle(ev.Done(final_text="", stop_reason="error", turns=1, terminal=ev.TerminalError(message="connection refused")))
    assert emitted[-1]["ok"] is False
    assert emitted[-1]["error"] == "connection refused"

    # 3. Fallback to STOP_LABELS when neither terminal message nor ev.Error exists (and no stale error leaked)
    out.begin_request()
    out.handle(ev.Done(final_text="partial", stop_reason="max_turns", turns=3))
    assert emitted[-1]["ok"] is False
    assert emitted[-1]["error"] == STOP_LABELS["max_turns"]

    # 4. Success omits "error"
    out.begin_request()
    out.handle(ev.Done(final_text="all good", stop_reason="end_turn", turns=1))
    assert emitted[-1]["ok"] is True
    assert "error" not in emitted[-1]


def test_model_retry_omits_esc_hint_when_non_interactive():
    retry = ev.ModelRetry(attempt=1, max_attempts=3, delay_s=1.0, reason="HTTP 429", node="main")

    buf_non_tty = io.StringIO()
    r_non_tty = Renderer(Console(file=buf_non_tty, force_terminal=False))
    r_non_tty.handle(retry)
    assert "重試連線" in buf_non_tty.getvalue()
    assert "按 Esc 取消" not in buf_non_tty.getvalue()

    buf_stderr_print = io.StringIO()
    r_print = Renderer(Console(file=buf_stderr_print, force_terminal=True, stderr=True))
    r_print.answer_console = Console(file=io.StringIO(), force_terminal=False)
    r_print.handle(retry)
    assert "重試連線" in buf_stderr_print.getvalue()
    assert "按 Esc 取消" not in buf_stderr_print.getvalue()

    buf_tty = io.StringIO()
    r_tty = Renderer(Console(file=buf_tty, force_terminal=True, stderr=False))
    r_tty.handle(retry)
    assert "按 Esc 取消" in buf_tty.getvalue()


def test_activity_panel_named_agents_tab_switch_and_render():
    items = [ActivityItem(id="sub1", kind="agent", title="Explore", status=RUNNING)]
    defs = [
        SimpleNamespace(name="reviewer", source="project", model="qwen3", description="Reviews code diffs"),
        SimpleNamespace(name="planner", source="builtin", model="", description="Plans steps"),
    ]
    calls = {"agents": 0, "stopped": []}

    def _fetch_agents():
        calls["agents"] += 1
        return list(defs)

    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        fetch_named_agents=_fetch_agents,
        stop_item=lambda item_id: (calls["stopped"].append(item_id), True)[1],
    )
    assert panel.tab == "activity"
    initial_text = _flat_text(panel.render(100, 20))
    assert "[執行紀錄 1]" in initial_text
    assert "具名代理 2" in initial_text

    # Switch to Named Agents tab via top tab bar (body -> toolbar -> tabs -> right).
    _enter_toolbar(panel)
    panel.handle("up")
    assert panel.zone == "tabs"
    panel.handle("right")
    assert panel.tab == "agents"
    ag_text = _flat_text(panel.render(100, 20))
    assert "[具名代理 2]" in ag_text
    assert "reviewer" in ag_text
    assert "專案" in ag_text
    assert "qwen3" in ag_text
    assert "Reviews code diffs" in ag_text
    assert "planner" in ag_text
    assert "內建" in ag_text

    # Enter toolbar -> body, navigate via arrows, ensure x/y/u do not trigger stop/detach.
    panel.handle("down")
    assert panel.zone == "toolbar"
    panel.handle("down")
    assert panel.zone == "body"
    panel.handle("down")
    assert panel.agent_cursor == 1
    panel.insert("x")
    panel.insert("y")
    panel.insert("u")
    assert calls["stopped"] == []

    # Toolbar [重新整理] reloads named agents.
    before = calls["agents"]
    _trigger_toolbar_action(panel, "refresh")
    assert calls["agents"] == before + 1

    # Up to tabs, then Left/Right toggle tabs back and forth.
    panel.handle("up")
    assert panel.zone == "tabs"
    panel.handle("right")
    assert panel.tab == "activity"
    panel.handle("left")
    assert panel.tab == "agents"

    # Empty state works cleanly when no fetch_named_agents callback is provided.
    plain_panel = ActivityPanel(fetch_items=lambda: [])
    plain_panel.handle("up")
    plain_panel.handle("up")
    assert plain_panel.zone == "tabs"
    plain_panel.handle("right")
    assert plain_panel.tab == "agents"
    assert "沒有具名代理定義" in _flat_text(plain_panel.render(80, 16))
    plain_panel.handle("escape")
    assert plain_panel.closed is True


def test_activity_panel_status_filter_cycling_and_cursor_preservation():
    assert STATUS_FILTER_ORDER == ("all", "active", "done", "failed")

    items = [
        ActivityItem(id="run1", kind="agent", title="Runner", status=RUNNING, activity="思考中"),
        ActivityItem(id="q1", kind="agent", title="Queued", status=QUEUED, blocked_reason="waiting_slot"),
        ActivityItem(id="ok1", kind="shell", title="Build", status=DONE, exit_code=0),
        ActivityItem(id="err1", kind="shell", title="Test", status=FAILED, exit_code=1),
        ActivityItem(id="stop1", kind="agent", title="Stopped", status=STOPPED, stop_reason="cancelled"),
    ]
    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        clear_item=lambda _item_id: True,
        refresh_interval_s=0.0,
    )

    # Initial state: all items visible, header shows filter state and top toolbar has [狀態: 全部].
    assert panel.status_filter == "all"
    assert [it.id for it in panel.items] == ["run1", "q1", "ok1", "err1", "stop1"]
    all_text = _flat_text(panel.render(110, 20))
    assert "[執行紀錄 5]" in all_text
    assert "2 執行中" in all_text
    assert "篩選：全部" in all_text
    assert "[狀態: 全部]" in all_text

    # Starting on run1 (active, row 0); cycling all -> active via top toolbar keeps cursor on run1!
    assert panel.selected_item().id == "run1"  # type: ignore[union-attr]
    _trigger_toolbar_action(panel, "filter")
    assert panel.status_filter == "active"
    assert [it.id for it in panel.items] == ["run1", "q1"]
    assert panel.selected_item().id == "run1"  # type: ignore[union-attr]
    active_text = _flat_text(panel.render(110, 20))
    assert "[執行紀錄 5]" in active_text
    assert "2 執行中" in active_text
    assert "篩選：執行中 (2/5)" in active_text

    # active -> done: run1 not in done, cursor clamps cleanly to ok1.
    _trigger_toolbar_action(panel, "filter")
    assert panel.status_filter == "done"
    assert [it.id for it in panel.items] == ["ok1"]
    assert panel.cursor == 0
    assert panel.selected_item().id == "ok1"  # type: ignore[union-attr]
    assert "篩選：成功 (1/5)" in _flat_text(panel.render(110, 20))

    # done -> failed: includes both FAILED and STOPPED items.
    _trigger_toolbar_action(panel, "filter")
    assert panel.status_filter == "failed"
    assert [it.id for it in panel.items] == ["err1", "stop1"]
    assert panel.selected_item().id == "err1"  # type: ignore[union-attr]
    assert "篩選：失敗 (2/5)" in _flat_text(panel.render(110, 20))

    # Move to stop1 in list body; refresh with new item preserves filter & cursor on stop1.
    panel.handle("down")
    assert panel.zone == "body"
    panel.handle("down")
    assert panel.selected_item().id == "stop1"  # type: ignore[union-attr]
    items.append(ActivityItem(id="err2", kind="shell", title="Lint", status=FAILED, exit_code=2))
    panel.refresh()
    assert panel.status_filter == "failed"
    assert [it.id for it in panel.items] == ["err1", "stop1", "err2"]
    assert panel.selected_item().id == "stop1"  # type: ignore[union-attr]

    # Bare `f` is retired across list, detail, and agents tab.
    panel.insert("f")
    assert panel.status_filter == "failed"

    # failed -> all via top toolbar restores full list and keeps cursor on err1 (row 0 before stepping to toolbar).
    _trigger_toolbar_action(panel, "filter")
    assert panel.status_filter == "all"
    assert len(panel.items) == 6
    assert panel.selected_item().id == "err1"  # type: ignore[union-attr]


def test_activity_panel_empty_filter_message():
    items = [ActivityItem(id="run1", kind="agent", title="Runner", status=RUNNING)]
    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        clear_item=lambda _item_id: True,
        refresh_interval_s=0.0,
    )

    # all -> active (1 item) -> done (0 matching items, raw list non-empty)
    _trigger_toolbar_action(panel, "filter")
    _trigger_toolbar_action(panel, "filter")
    assert panel.status_filter == "done"
    assert panel.items == []
    assert panel.selected_item() is None

    rendered = _flat_text(panel.render(100, 16))
    expected_label = STATUS_FILTER_LABELS["done"]
    assert f"目前篩選「{expected_label}」沒有符合的項目，請使用上方 [狀態: {expected_label}] 切換" in rendered
    assert "目前沒有背景子代理、背景 Shell 或系統活動" not in rendered
    assert "[執行紀錄 1]" in rendered
    assert "1 執行中" in rendered


# ===========================================================================
# Live Task Dock active-only selection, non-pausing 5s fade, 5s status sync,
# and Alt+J failure reason visibility
# ===========================================================================


def test_dock_active_only_selection_hint_gating_and_focus_handoff():
    main = _make_row(MAIN, kind=MAIN, activity="")
    sub_run = _make_row("sub1", kind="agent", status=RUNNING, activity="思考中", title="Explore")
    sub_done = _make_row("sub2", kind="agent", status=DONE, activity="", title="DoneWorker", finished_at=10.0)
    sub_fail = _make_row("sub3", kind="agent", status=FAILED, activity="", title="FailWorker", finished_at=10.0)
    sub_stop = _make_row("sub4", kind="shell", status=STOPPED, activity="", title="StopShell", finished_at=10.0)

    hyst = FooterHysteresis()
    # Mixed active + terminal: only active row is selectable.
    assert [r.name for r in hyst.selectable_rows([main, sub_run, sub_done, sub_fail, sub_stop], now=11.0)] == ["sub1"]

    # Terminal-only rows are immediately excluded from Live Deck and hide `↓ 任務列`.
    terminal_only = [main, sub_done, sub_fail, sub_stop]
    assert hyst.render(terminal_only, 100, now=11.0) == []
    assert hyst.selectable_rows(terminal_only, now=11.0) == []

    screen = _dummy_screen(cols=100, rows=24)
    screen.footer_fn = lambda w, sel, pause: hyst.render(terminal_only, w, now=11.0, selected=sel, pause_fade=pause)
    screen.footer_selectable_fn = lambda sel, pause: hyst.selectable_rows(terminal_only, 11.0, selected=sel, pause_fade=pause)
    screen._footer_fragments()
    assert screen._footer_visible_rows == 0
    assert "↓ 任務列" not in _flat_text(screen._hint_fragments())

    # Active focus moves to next active row when focused row transitions to terminal, else exits to None.
    active_two = [
        main,
        _make_row("sub1", kind="agent", status=RUNNING, title="A"),
        _make_row("sub2", kind="agent", status=RUNNING, title="B"),
    ]
    rows_box = [active_two]
    screen.footer_selectable_fn = lambda sel, pause: hyst.selectable_rows(rows_box[0], 11.0, selected=sel, pause_fade=pause)
    screen.footer_fn = lambda w, sel, pause: hyst.render(rows_box[0], w, now=11.0, selected=sel, pause_fade=pause)
    screen._footer_order = ["sub1", "sub2"]
    screen._footer_sel = "sub1"

    rows_box[0] = [
        main,
        _make_row("sub1", kind="agent", status=FAILED, title="A", finished_at=11.0),
        _make_row("sub2", kind="agent", status=RUNNING, title="B"),
    ]
    assert screen._resolve_footer_sel() == "sub2"
    # Fading terminal sub1 must not get `❯ ` pointer or steal selection.
    rendered = "\n".join(ln.plain for ln in hyst.render(rows_box[0], 100, now=11.0, selected="sub1"))
    assert "❯ " not in rendered

    rows_box[0] = [
        main,
        _make_row("sub1", kind="agent", status=FAILED, title="A", finished_at=11.0),
        _make_row("sub2", kind="agent", status=DONE, title="B", finished_at=11.0),
    ]
    assert screen._resolve_footer_sel() is None
    assert screen._footer_sel is None


@pytest.mark.asyncio
async def test_dock_terminal_fade_does_not_pause_when_focused_on_another_active_row():
    now = [10.0]
    main = _make_row(MAIN, kind=MAIN, activity="")
    active = _make_row("sub_active", kind="agent", status=RUNNING, activity="思考中", title="Active")
    finished = _make_row("sub_done", kind="agent", status=DONE, activity="", title="DoneWorker", finished_at=10.0)
    rows = [main, active, finished]
    hyst = FooterHysteresis()

    screen = _dummy_screen(cols=100, rows=24)
    screen.clock = lambda: now[0]
    screen.footer_fn = lambda w, sel, pause: hyst.render(rows, w, now=now[0], selected=sel, pause_fade=pause)
    screen.footer_selectable_fn = lambda sel, pause: hyst.selectable_rows(rows, now[0], selected=sel, pause_fade=pause)
    screen.footer_next_expiry_fn = lambda: hyst.next_expiry(rows, now[0], pause_fade=screen._footer_pause_fade())
    screen._footer_sel = "sub_active"

    # Terminal rows are immediately excluded from Live Deck (only main + active shown; no fade expiry).
    assert screen._footer_pause_fade() is False
    assert hyst.next_expiry(rows, now[0], pause_fade=False) is None
    assert len(screen._footer_fragments()) > 0
    assert screen._footer_visible_rows == 2
    assert screen._footer_sel == "sub_active"


def test_status_bar_and_registry_ttl_synced_to_5s_while_alt_j_retains_history(tmp_path: Path):
    from penna.cli.interactive import build_status_line
    from penna.context.session import Session

    assert DONE_VISIBLE_S == DONE_FADE_S == 5.0
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", model="m1", background=True, usage=UsageTracker())
    reg.finish("sub1", FAILED, reason="HTTP 502 Bad Gateway")
    entry = reg._entries["sub1"]
    assert entry.finished is not None
    fin = entry.finished

    # At +4.9s: present in both snapshot and status bar.
    snap_49 = reg.snapshot(fin + 4.9)
    assert [r.name for r in snap_49] == ["sub1"]
    assert snap_49[0].error == "HTTP 502 Bad Gateway"

    # At +5.0s: evicted from live snapshot (no 5s-10s ghost count), retained with pause_eviction=True for Alt+J.
    assert reg.snapshot(fin + 5.0) == []
    paused = reg.snapshot(fin + 5.0, pause_eviction=True)
    assert [r.name for r in paused] == ["sub1"]

    # build_status_line drops ghost "{N} bg · Alt+J" at exact fin + 5.0s even if caller passed an un-evicted row.
    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    fake_agent = SimpleNamespace(
        effective_compaction=lambda: SimpleNamespace(clear_at=0, summarize_at=0),
        services=SimpleNamespace(jobs=SimpleNamespace(live_count=lambda: 0)),
        scope=SimpleNamespace(usage=UsageTracker(), session=Session(tmp_path / "sess.jsonl"), model=None),
        config=SimpleNamespace(mode="default"),
        sidecar=None,
        system_prompt=lambda: "",
        window_tokens=lambda: 100000,
    )
    line_before = build_status_line(con, SimpleNamespace(context_tokens=100000), fake_agent, SimpleNamespace(request=None), None, None, paused, now=fin + 4.9)
    line_after = build_status_line(con, SimpleNamespace(context_tokens=100000), fake_agent, SimpleNamespace(request=None), None, None, paused, now=fin + 5.0)
    assert line_before is not None and "1 Background" in line_before.plain
    assert line_after is not None and "1 Background" not in line_after.plain


def test_registry_and_status_bar_evict_at_exact_ttl_across_float_power_of_two_boundary(tmp_path: Path):
    from penna.cli.interactive import build_status_line
    from penna.context.session import Session

    # (127.930363705 + 5.0) - 127.930363705 == 4.999999999999986 < 5.0 in IEEE 754 float64.
    fin = 127.930363705
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", model="m1", background=True, usage=UsageTracker())
    reg.finish("sub1", FAILED, reason="HTTP 502 Bad Gateway")
    reg._entries["sub1"].finished = fin

    assert [r.name for r in reg.snapshot(fin + 4.9)] == ["sub1"]
    assert reg.snapshot(fin + 5.0) == []
    paused = reg.snapshot(fin + 5.0, pause_eviction=True)

    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    fake_agent = SimpleNamespace(
        effective_compaction=lambda: SimpleNamespace(clear_at=0, summarize_at=0),
        services=SimpleNamespace(jobs=SimpleNamespace(live_count=lambda: 0)),
        scope=SimpleNamespace(usage=UsageTracker(), session=Session(tmp_path / "sess.jsonl"), model=None),
        config=SimpleNamespace(mode="default"),
        sidecar=None,
        system_prompt=lambda: "",
        window_tokens=lambda: 100000,
    )
    line_before = build_status_line(con, SimpleNamespace(context_tokens=100000), fake_agent, SimpleNamespace(request=None), None, None, paused, now=fin + 4.9)
    line_after = build_status_line(con, SimpleNamespace(context_tokens=100000), fake_agent, SimpleNamespace(request=None), None, None, paused, now=fin + 5.0)
    assert line_before is not None and "1 Background" in line_before.plain
    assert line_after is not None and "1 Background" not in line_after.plain


def test_subagent_failure_reason_preserved_and_displayed_in_alt_j():
    from penna.runtime.subagent.policy import format_subagent_report
    from penna.runtime.subagent.transcript import SubagentTimeline

    # 1. format_subagent_report preserves TerminalError.message with and without child_session.
    done_err = ev.Done(final_text="", stop_reason="error", turns=1, terminal=ev.TerminalError(message="HTTP 503 Service Unavailable"))
    text_no_sess, stop, _turns, preview = format_subagent_report("sub1", done_err, "")
    assert stop == "error"
    assert "HTTP 503 Service Unavailable" in text_no_sess
    assert "HTTP 503 Service Unavailable" in preview

    fake_sess = SimpleNamespace(messages=[], path=Path("sub1.jsonl"))
    text_with_sess, _, _, preview_sess = format_subagent_report("sub1", done_err, "", child_session=fake_sess)
    assert "HTTP 503 Service Unavailable" in text_with_sess
    assert "HTTP 503 Service Unavailable" in preview_sess

    # 2. SubagentTimeline records ev.Error and ev.Notice, and clears error if recovered to done.
    tl = SubagentTimeline()
    tl.observe(ev.Notice(text="switching endpoint"))
    tl.observe(ev.Error(message="connection reset by peer"))
    snap_err = tl.snapshot()
    assert snap_err.error == "connection reset by peer"
    assert any(getattr(it, "text", "") == "switching endpoint" for it in snap_err.items)
    assert any(getattr(it, "is_error", False) and "connection reset by peer" in getattr(it, "text", "") for it in snap_err.items)

    tl.finish("done")
    assert tl.snapshot().error == ""

    # 3. Registry preserves error from ev.Error even when finish(FAILED) omits explicit reason.
    reg = AgentRegistry()
    reg.start("sub_e", title="Explore", model="m1", background=True, usage=UsageTracker())
    reg.observe("sub_e", ev.Error(message="boom timeout"))
    reg.finish("sub_e", FAILED)
    row_e = reg.snapshot(pause_eviction=True)[0]
    assert row_e.error == "boom timeout"

    # 4. Crashed subagent with empty timeline still renders clear red failure reason in Alt+J list and detail.
    reg.start("sub_c", title="General", model="m1", background=True, usage=UsageTracker())
    reg.record_result("sub_c", "error", "RuntimeError: disk full")
    reg.finish("sub_c", FAILED, reason="RuntimeError: disk full")

    crashed_items = [
        ActivityItem(id="sub_c", kind="agent", title="General", model="m1", status=FAILED, error="RuntimeError: disk full"),
        ActivityItem(id="sub_plain", kind="agent", title="Fallback", model="m1", status=FAILED, error="PermissionError: denied"),
    ]
    panel = ActivityPanel(
        fetch_items=lambda: crashed_items,
        fetch_timeline=lambda iid: reg.timeline_snapshot(iid) if iid == "sub_c" else None,
        fetch_log=lambda _iid: [],
        refresh_interval_s=0.0,
    )
    list_txt = _flat_text(panel.render(120, 16))
    assert "失敗（RuntimeError: disk full）" in list_txt
    assert "失敗（PermissionError: denied）" in list_txt

    panel.handle("enter")
    detail_frags = panel.render(120, 20)
    detail_txt = _flat_text(detail_frags)
    assert "RuntimeError: disk full" in detail_txt
    assert "尚無輸出或工具紀錄" not in detail_txt
    assert any("red" in style or "#ef4444" in style for style, txt in detail_frags if "RuntimeError: disk full" in txt or "失敗" in txt)

    # Plain-log fallback (no timeline) also renders red failure summary line.
    _trigger_toolbar_action(panel, "next")
    fallback_frags = panel.render(120, 20)
    fallback_txt = _flat_text(fallback_frags)
    assert "PermissionError: denied" in fallback_txt
    assert any("#ef4444" in style for style, txt in fallback_frags if "PermissionError: denied" in txt)


@pytest.mark.asyncio
async def test_execute_bg_job_uncaught_exception_records_error_in_registry(tmp_path: Path):
    from penna.model.endpoint import ResizableSemaphore
    from penna.runtime.subagent.runner import _execute_bg_job

    reg = AgentRegistry()
    reg.start("sub_crash", title="General", model="m1", background=True, usage=UsageTracker())

    class _BoomLock:
        def locked(self) -> bool:
            return False

        async def acquire(self) -> None:
            raise RuntimeError("boom in bg runner")

        def release(self) -> None:
            pass

    ctx = SimpleNamespace(
        name="sub_crash",
        registry=reg,
        handle=None,
        child=SimpleNamespace(scope=SimpleNamespace(model=SimpleNamespace(name="m1"), usage=UsageTracker(), task_owner="sub_crash", name="sub_crash", session=SimpleNamespace(messages=[], path=tmp_path / "s.jsonl", close=lambda: None)), config=None),
        child_model=SimpleNamespace(name="m1"),
        model_name="m1",
        started=time.perf_counter(),
        wal=SimpleNamespace(log=lambda *a, **k: None),
        runner=SimpleNamespace(reassign=lambda *a, **k: []),
        jobs=SimpleNamespace(kill_owned_by=lambda *a, **k: []),
        release_reservation=lambda: None,
        release_task_on_exit=lambda: None,
        wt_mgr=None,
        wt=None,
        wt_id="",
        bg_tctx=None,
        emit_finished=lambda *a, **k: None,
        turns_seen=0,
    )

    with pytest.raises(RuntimeError, match="boom in bg runner"):
        await _execute_bg_job(
            ctx,
            get_rec=lambda: SimpleNamespace(owner="lead"),
            write_lock=_BoomLock(),
            bg_slots=ResizableSemaphore(1),
        )

    row = reg.snapshot(pause_eviction=True)[0]
    assert row.status == FAILED
    assert "RuntimeError: boom in bg runner" in row.error
    snap = reg.timeline_snapshot("sub_crash")
    assert snap is not None
    assert "RuntimeError: boom in bg runner" in snap.error
    assert "RuntimeError: boom in bg runner" in snap.final_result
    assert any("boom in bg runner" in ln for ln in reg.transcript("sub_crash"))


def test_activity_panel_inline_strip_actions_narrow_fold_and_confirm():
    stopped: list[str] = []
    cleared: list[str] = []
    detached: list[str] = []
    items = [
        ActivityItem(
            id="mon_att", kind="monitor", title="mon_att", status=RUNNING,
            stoppable=True, attached_monitor=True, is_monitor=True,
        ),
        ActivityItem(
            id="mon_solo", kind="monitor", title="mon_solo", status=RUNNING,
            stoppable=True, attached_monitor=False, is_monitor=True,
        ),
        ActivityItem(
            id="fin1", kind="shell", title="fin1", status=DONE, exit_code=0,
        ),
    ]

    def _stop(item_id: str) -> bool:
        stopped.append(item_id)
        return True

    def _clear(item_id: str) -> bool:
        cleared.append(item_id)
        items[:] = [it for it in items if it.id != item_id]
        return True

    def _detach(item_id: str) -> bool:
        detached.append(item_id)
        return True

    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        stop_item=_stop,
        clear_item=_clear,
        detach_monitor=_detach,
        refresh_interval_s=0.0,
    )

    wide_txt = _flat_text(panel.render(100, 16))
    wide_lines = wide_txt.splitlines()
    assert any(line.startswith("❯ ") and "mon_att" in line and "[檢視]" not in line for line in wide_lines)
    assert any(line.startswith("  ↳ [檢視] [解除監控] [停止]") for line in wide_lines)
    assert any(line.startswith("  ") and "mon_solo" in line and "[檢視]" not in line for line in wide_lines)
    assert "[操作 ▾]" not in wide_txt

    # Non-D-pad keys are ignored.
    for key in ("tab", "s-tab", "pageup", "pagedown", "home", "end", "c-d", "c-o"):
        panel.handle(key)
    panel.insert(" ")
    panel.insert("x")
    assert panel.closed is False
    assert panel.zone == "body"
    assert panel.cursor == 0

    _trigger_strip_action(panel, "stop")
    confirm_txt = _flat_text(panel.render(100, 16))
    confirm_lines = confirm_txt.splitlines()
    assert any(line.startswith("❯ ") and "mon_att" in line for line in confirm_lines)
    assert any(line.startswith("  ↳ [確認停止] [取消]") for line in confirm_lines)
    assert panel.strip.confirm_focus == "cancel"
    panel.handle("enter")
    assert stopped == []

    # Narrow viewports keep the focused row aligned and stack sub-row actions cleanly.
    narrow_txt = _flat_text(panel.render(48, 16))
    assert any(line.startswith("❯ ") and "mon_att" in line for line in narrow_txt.splitlines())
    assert "↳ [檢視]" in narrow_txt
    assert "↳ [停止]" in narrow_txt or "[停止]" in narrow_txt
    assert "[操作 ▾]" not in narrow_txt

    # Move back to wide, verify standalone monitor detach message has no stale hotkey prose.
    panel.render(100, 16)
    panel.handle("down")
    panel.selected_item()
    panel._execute_detach()
    assert panel.message is not None
    assert "請按 x" not in panel.message[1]
    assert "[停止]" in panel.message[1]

    panel.handle("down")
    selected_fin = panel.selected_item()
    assert selected_fin is not None and selected_fin.id == "fin1"
    fin_lines = _flat_text(panel.render(100, 16)).splitlines()
    assert any(line.startswith("❯ ") and "fin1" in line and "[檢視]" not in line for line in fin_lines)
    assert any(line.startswith("  ↳ [檢視] [刪除]") for line in fin_lines)
    _trigger_strip_action(panel, "clear")
    fin_confirm_lines = _flat_text(panel.render(100, 16)).splitlines()
    assert any(line.startswith("❯ ") and "fin1" in line for line in fin_confirm_lines)
    assert any(line.startswith("  ↳ [確認刪除] [取消]") for line in fin_confirm_lines)
    panel.handle("left")
    panel.handle("enter")
    assert cleared == ["fin1"]
    assert all(it.id != "fin1" for it in panel.items)


def test_pager_panel_pure_dpad_no_action_bar():
    from penna.cli.pager import PagerPanel

    lines = [f"line-{i:02d}" for i in range(1, 21)]
    pager = PagerPanel("逐字稿檢視", lambda: lines, status_fn=lambda: "LIVE", live=False)

    # Height 8 -> title (1) + rule (1) + body (6); starts at live tail (lines 15..20).
    bottom_txt = _flat_text(pager.render(60, 8))
    assert "15-20 / 20" in bottom_txt
    assert "line-20" in bottom_txt
    assert "line-14" not in bottom_txt
    for retired in ("[上一頁]", "[下一頁]", "[頂端]", "[尾端]", "[返回]"):
        assert retired not in bottom_txt

    # Retired navigation keys and insert() are no-ops.
    for key in ("tab", "s-tab", "pageup", "pagedown", "home", "end", "c-d", "left", "right", "enter"):
        pager.handle(key)
    pager.insert(" ")
    pager.insert("j")
    assert pager.closed is False
    assert pager.top is None

    # Pure up/down scrolls line-by-line.
    pager.handle("up")
    up_txt = _flat_text(pager.render(60, 8))
    assert "14-19 / 20" in up_txt
    assert "line-14" in up_txt
    assert "line-20" not in up_txt

    pager.handle("down")
    down_txt = _flat_text(pager.render(60, 8))
    assert "15-20 / 20" in down_txt
    assert "line-20" in down_txt

    # Esc closes.
    pager.handle("escape")
    assert pager.closed is True

    # Ctrl+C closes.
    pager2 = PagerPanel("Test", lambda: lines, live=False)
    pager2.handle("c-c")
    assert pager2.closed is True


def test_status_line_no_ghost_background_when_done_and_surfaces_queued_subagents(tmp_path: Path):
    from penna.cli.interactive import build_status_line
    from penna.context.session import Session

    def _row(
        name: str,
        *,
        kind: str = "agent",
        status: str = DONE,
        long_lived: bool = True,
        finished_at: float | None = 100.0,
    ) -> AgentRow:
        return AgentRow(
            id=name,
            name=name,
            title=name,
            description="",
            model="m1",
            background=True,
            status=status,
            activity="",
            since_wall=0.0,
            elapsed_s=1.0,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=status in (RUNNING, QUEUED),
            kind=kind,
            long_lived=long_lived,
            finished_at=finished_at,
        )

    def _render(rows: list[AgentRow], *, now: float = 101.0, shells: int = 0, width: int = 120) -> Text:
        con = Console(file=io.StringIO(), force_terminal=False, width=width)
        fake_agent = SimpleNamespace(
            effective_compaction=lambda: SimpleNamespace(clear_at=0, summarize_at=0),
            services=SimpleNamespace(jobs=SimpleNamespace(live_count=lambda: shells)),
            scope=SimpleNamespace(usage=UsageTracker(), session=Session(tmp_path / "sess.jsonl"), model=None),
            config=SimpleNamespace(mode="default"),
            sidecar=None,
            system_prompt=lambda: "",
            window_tokens=lambda: 100000,
        )
        bar = build_status_line(
            con,
            SimpleNamespace(context_tokens=100000),
            fake_agent,
            SimpleNamespace(request=None),
            None,
            None,
            rows,
            now=now,
        )
        assert bar is not None
        return bar

    for row in (
        _row("mem1", kind="memory", status=DONE, long_lived=False, finished_at=100.0),
        _row("mem2", kind="memory", status=STOPPED, long_lived=False, finished_at=100.0),
        _row("sub_done", kind="agent", status=DONE, long_lived=True, finished_at=100.0),
        _row("sub_stop", kind="agent", status=STOPPED, long_lived=True, finished_at=100.0),
        _row("mem_fail_old", kind="memory", status=FAILED, long_lived=False, finished_at=100.0),
        _row("mem_fail_nofin", kind="memory", status=FAILED, long_lived=False, finished_at=None),
    ):
        ts = 105.0 if row.name == "mem_fail_old" else 101.0
        bar = _render([row], now=ts)
        assert "Background" not in bar.plain, (row.name, bar.plain)
        assert "閒置" in bar.plain

    queued_bar = _render([_row("q1", kind="agent", status=QUEUED, long_lived=True, finished_at=None)])
    assert "1 queued" in queued_bar.plain
    assert "Background" not in queued_bar.plain
    assert "背景執行中" in queued_bar.plain
    queued_span = next(sp for sp in queued_bar.spans if "1 queued" in queued_bar.plain[sp.start:sp.end])
    assert queued_span.style == current_theme().status_warn

    mixed = [
        _row("r1", kind="agent", status=RUNNING, long_lived=True, finished_at=None),
        _row("q1", kind="agent", status=QUEUED, long_lived=True, finished_at=None),
        _row("sum1", kind="summary", status=QUEUED, long_lived=False, finished_at=None),
    ]
    mixed_wide = _render(mixed, shells=1, width=140)
    assert "1 agent" in mixed_wide.plain
    assert "1 queued" in mixed_wide.plain
    assert "1 shell" in mixed_wide.plain
    assert "summary" in mixed_wide.plain
    assert "Background" not in mixed_wide.plain

    narrow_q = _render(
        [_row("r1", kind="agent", status=RUNNING, long_lived=True, finished_at=None),
         _row("q1", kind="agent", status=QUEUED, long_lived=True, finished_at=None)],
        width=68,
    )
    assert "1a 1q" in narrow_q.plain or ("1 agent" in narrow_q.plain and "1 queued" in narrow_q.plain)


def test_activity_panel_focused_row_column_alignment_and_subagent_description() -> None:
    from prompt_toolkit.utils import get_cwidth

    items = [
        ActivityItem(
            id="sub_fast",
            kind="agent",
            title="fast_inspector",
            description="Fast inspector",
            model="qwen-fast-local",
            status=DONE,
            elapsed_s=2.0,
            prompt_tokens=1200,
            completion_tokens=300,
            background=True,
        ),
        ActivityItem(
            id="sub_slow",
            kind="agent",
            title="slow_analyzer",
            description="Slow analyzer",
            model="qwen-fast-local",
            status=RUNNING,
            activity="分析中",
            elapsed_s=5.0,
            prompt_tokens=400,
            completion_tokens=100,
            background=True,
            stoppable=True,
        ),
        ActivityItem(
            id="sub_nodesc",
            kind="agent",
            title="no_desc_agent",
            description="",
            model="qwen-fallback-model",
            status=DONE,
            elapsed_s=1.0,
            background=True,
        ),
    ]
    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        clear_item=lambda _item_id: True,
        refresh_interval_s=0.0,
    )
    lines = _flat_text(panel.render(120, 16)).splitlines()

    header_line = next(ln for ln in lines if "類型" in ln and "項目" in ln and "說明" in ln)
    focused_line = next(ln for ln in lines if ln.startswith("❯ ") and "fast_inspector" in ln)
    unfocused_line = next(ln for ln in lines if ln.startswith("  ") and "slow_analyzer" in ln)
    nodesc_line = next(ln for ln in lines if "no_desc_agent" in ln)
    action_line = next(ln for ln in lines if ln.startswith("  ↳ "))

    def _col_offset(line: str, token: str) -> int:
        idx = line.index(token)
        return get_cwidth(line[:idx])

    # Header, focused row, and unfocused row all align on every table column.
    assert _col_offset(focused_line, "Agent") == _col_offset(header_line, "類型")
    assert _col_offset(unfocused_line, "Agent") == _col_offset(header_line, "類型")
    assert _col_offset(focused_line, "fast_inspector") == _col_offset(header_line, "項目")
    assert _col_offset(unfocused_line, "slow_analyzer") == _col_offset(header_line, "項目")
    assert _col_offset(focused_line, "Fast inspector") == _col_offset(header_line, "說明")
    assert _col_offset(unfocused_line, "Slow analyzer") == _col_offset(header_line, "說明")

    # Inline actions render on the sub-row rather than shifting row columns.
    assert "[檢視]" in action_line
    assert "[刪除]" in action_line
    assert "[檢視]" not in focused_line

    # Subagent rows prefer task description over model name; fall back to model only when empty.
    assert "Fast inspector" in focused_line
    assert "qwen-fast-local" not in focused_line
    assert "Slow analyzer" in unfocused_line
    assert "qwen-fast-local" not in unfocused_line
    assert "qwen-fallback-model" in nodesc_line


def test_renderer_compaction_done_warning_on_noop_or_failure() -> None:
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120, no_color=True, highlight=False)
    emitted: list[tuple[str, str]] = []
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, renderable: emitted.append((cid, renderable.plain))

    # Lead failure / no-op compaction must NOT claim "上下文已壓縮：8.5k → 8.5k tokens".
    renderer.handle(
        ev.CompactionDone(
            agent="lead",
            tokens_before=8500,
            tokens_after=8500,
            kind="summary",
            detail="摘要失敗：timeout",
        )
    )
    out_fail = buf.getvalue()
    assert "⚠ 脈絡壓縮未套用（8.5k tokens）：摘要失敗：timeout" in out_fail
    assert "上下文已壓縮" not in out_fail
    assert "→" not in out_fail

    # Lead successful compaction still shows before -> after reduction.
    buf.seek(0)
    buf.truncate(0)
    renderer.handle(
        ev.CompactionDone(
            agent="lead",
            tokens_before=8500,
            tokens_after=3200,
            kind="summary",
            detail="",
        )
    )
    out_ok = buf.getvalue()
    assert "上下文已壓縮：8.5k → 3.2k tokens" in out_ok

    # Subagent failed / no-op compaction records "壓縮未套用" on its AgentCard.
    renderer.handle(ev.SubagentSpawned(agent="lead", name="worker_c", description="Check"))
    renderer.handle(
        ev.CompactionDone(
            agent="worker_c",
            tokens_before=8500,
            tokens_after=8500,
            kind="summary",
            detail="摘要失敗：timeout",
        )
    )
    card = renderer._agent_card("worker_c")
    assert card is not None
    assert "壓縮未套用" in card.compaction_note
    assert "8.5k → 8.5k" not in card.compaction_note
    assert emitted


def test_renderer_agent_card_clears_stale_queued_warning_on_dequeue() -> None:
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120, no_color=True, highlight=False)
    emitted: list[tuple[str, str]] = []

    reg = AgentRegistry()
    renderer = Renderer(con)
    renderer.card_sink = lambda cid, renderable: emitted.append((cid, renderable.plain))
    renderer.agent_timeline_fn = reg.timeline_snapshot

    reg.start("worker_q", title="Queued worker", description="Slow analyzer", background=True)
    reg.set_status("worker_q", QUEUED, activity="排隊中", blocked_reason="slot limit")

    renderer.handle(
        ev.ToolCall(
            agent="lead",
            id="tc_agent_1",
            name="Agent",
            args={"name": "worker_q", "description": "Slow analyzer", "run_in_background": True},
        )
    )
    renderer.handle(
        ev.SubagentSpawned(
            agent="lead",
            name="worker_q",
            description="Slow analyzer",
            background=True,
            tool_call_id="tc_agent_1",
        )
    )
    renderer.handle(
        ev.ToolResult(
            agent="lead",
            tool_call_id="tc_agent_1",
            name="Agent",
            content=(
                "Background agent worker_q started (id=worker_q).\n"
                "[note: worktree=/tmp/wt]\n"
                "[note: queued (slot limit) — waiting for an active background slot (1 concurrent max)]"
            ),
            is_error=False,
        )
    )
    queued_card = renderer._agent_card("worker_q")
    assert queued_card is not None
    assert "queued (slot limit)" in queued_card.meta_note
    assert "worktree=/tmp/wt" in queued_card.meta_note
    assert queued_card.activity == "排隊中"

    # Dequeueing in AgentRegistry immediately clears the stale queued warning while keeping worktree note.
    reg.set_status("worker_q", RUNNING, activity="思考中", blocked_reason="")
    running_card = renderer._agent_card("worker_q")
    assert running_card is not None
    assert "queued (slot limit)" not in running_card.meta_note
    assert "worktree=/tmp/wt" in running_card.meta_note
    assert running_card.activity == "思考中"

    # Also verify non-lead TurnStart fallback clears any stale queued note even without a registry listener.
    renderer_no_reg = Renderer(con)
    renderer_no_reg.card_sink = lambda cid, renderable: emitted.append((cid, renderable.plain))
    renderer_no_reg.handle(
        ev.ToolCall(
            agent="lead",
            id="tc_agent_2",
            name="Agent",
            args={"name": "worker_q2", "description": "Fallback", "run_in_background": True},
        )
    )
    renderer_no_reg.handle(
        ev.SubagentSpawned(
            agent="lead",
            name="worker_q2",
            description="Fallback",
            background=True,
            tool_call_id="tc_agent_2",
        )
    )
    renderer_no_reg.handle(
        ev.ToolResult(
            agent="lead",
            tool_call_id="tc_agent_2",
            name="Agent",
            content="Started.\n[note: queued (slot limit) — waiting for an active background slot]",
            is_error=False,
        )
    )
    card2_before = renderer_no_reg._agent_card("worker_q2")
    assert card2_before is not None and "queued (slot limit)" in card2_before.meta_note
    renderer_no_reg.handle(ev.TurnStart(agent="worker_q2", turn=1))
    card2_after = renderer_no_reg._agent_card("worker_q2")
    assert card2_after is not None
    assert "queued (slot limit)" not in card2_after.meta_note
    assert card2_after.activity == "思考中"
