"""U3：子 agent 在逐字稿裡收合成一個區塊（Ctrl+O 展開）、任務清單、面板的鍵盤操作。"""
from __future__ import annotations

import io
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli.agent_panel import agent_panel_lines, selectable_rows
from penna.cli.pager import PagerPanel
from penna.cli.render import Renderer
from penna.cli.task_list import task_list_lines
from penna.cli.tui_state import AgentCard, AppStateStore, ToolCard
from penna.runtime import events as ev
from penna.runtime.agent_registry import AgentRegistry

from .helpers.screen import Harness, until
from .terminal.keys import DOWN, ENTER, ESC, UP


# ---------- 逐字稿區塊 ----------

class Sink:
    def __init__(self) -> None:
        self.blocks: dict[str, str] = {}

    def __call__(self, key: str, text) -> None:
        self.blocks[key] = text.plain


def make_renderer() -> tuple[Renderer, Sink, io.StringIO]:
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=100, force_terminal=False), ui_store=AppStateStore())
    sink = Sink()
    renderer.card_sink = sink
    return renderer, sink, buf


def spawn(renderer: Renderer, *, background: bool = False, name: str = "a") -> None:
    renderer.handle(ev.SubagentSpawned(name=name, description="survey auth (x)" if background else "survey auth",
                                       model="qwen-35b", background=background, label="survey auth"))


def agent_block(sink: Sink) -> str:
    return next(t for k, t in sink.blocks.items() if k.startswith("agent"))


def test_running_subagent_is_one_two_line_block_and_child_tool_cards_stay_out_of_the_transcript():
    renderer, sink, _ = make_renderer()
    spawn(renderer)
    renderer.handle(ev.ToolCall(id="c1", name="Read", args={"file_path": "src/auth.py"}, agent="a"))
    assert agent_block(sink).split("\n") == ["● a(survey auth) qwen-35b", "  ⎿ 執行 Read"]
    renderer.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="line1\nline2", agent="a"))
    assert [k for k in sink.blocks if not k.startswith("agent")] == []      # 沒有另外的工具卡
    assert len(renderer.ui_store.get().cards) == 1


def test_background_subagent_shows_the_manage_hint():
    renderer, sink, _ = make_renderer()
    spawn(renderer, background=True)
    assert agent_block(sink) == "● a(survey auth) qwen-35b\n  ⎿ 背景 agent（↓ 管理 · Ctrl+O 展開）"


def test_finished_subagent_shows_tools_tokens_and_time():
    renderer, sink, _ = make_renderer()
    spawn(renderer)
    renderer.handle(ev.SubagentFinished(name="a", stop_reason="end_turn", turns=3, tool_calls=12, duration_s=63.2,
                                        prompt_tokens=30000, completion_tokens=4500, result_preview="found it"))
    assert agent_block(sink).split("\n")[1] == "  ⎿ 完成（12 次工具 · 34.5k tokens · 1m 3s）"


def test_interrupted_subagent_is_marked_stopped():
    renderer, sink, _ = make_renderer()
    spawn(renderer)
    renderer.handle(ev.SubagentFinished(name="a", stop_reason="interrupted", turns=1))
    assert agent_block(sink).split("\n")[1] == "  ⎿ 已中斷"
    assert renderer.ui_store.get().cards[0].status == "stopped"


def test_ctrl_o_expands_the_block_to_show_child_tool_cards_and_again_collapses_it():
    renderer, sink, _ = make_renderer()
    spawn(renderer)
    renderer.handle(ev.ToolCall(id="c1", name="Read", args={"file_path": "src/auth.py"}, agent="a"))
    renderer.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="line1\nline2", agent="a"))
    collapsed = agent_block(sink)
    assert "Read" not in collapsed.replace("執行 Read", "")
    assert renderer.toggle_all_cards() is True
    expanded = agent_block(sink)
    assert "    ⏺ Read(src/auth.py)" in expanded and "line1" in expanded and "Ctrl+O 收合" in expanded
    assert renderer.toggle_all_cards() is True
    assert agent_block(sink) == collapsed


def test_expanding_a_background_agent_uses_the_registry_log():
    renderer, sink, _ = make_renderer()
    reg = AgentRegistry()
    reg.start("a", description="survey auth", background=True)
    reg.observe("a", ev.ToolCall(id="1", name="Grep", args={"pattern": "login"}))
    renderer.agent_log_fn = reg.transcript
    spawn(renderer, background=True)
    renderer.toggle_all_cards()
    assert "● Grep(login)" in agent_block(sink)


def test_a_permission_prompt_from_a_child_is_still_printed_and_marks_the_block():
    renderer, sink, buf = make_renderer()
    spawn(renderer)
    renderer.handle(ev.PermissionRequest(tool_call_id="c1", tool="Bash", args={"command": "rm x"},
                                         reason="要確認", agent="a"))
    assert "[a] Bash 需要確認：要確認" in buf.getvalue()
    assert agent_block(sink).split("\n")[1] == "  ⎿ 等待確認 Bash"


def test_without_a_card_sink_children_still_print_as_before():
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=100, force_terminal=False), ui_store=AppStateStore())
    renderer.handle(ev.SubagentSpawned(name="a", description="survey", model="m"))
    renderer.handle(ev.ToolCall(id="c1", name="Read", args={"file_path": "x"}, agent="a"))
    out = buf.getvalue()
    assert "派出子 agent a：survey" in out and "[a] Read" in out


def test_interrupting_the_request_closes_an_unfinished_foreground_block():
    renderer, sink, _ = make_renderer()
    spawn(renderer)
    renderer.handle(ev.ToolCall(id="c1", name="Read", args={}, agent="a"))
    renderer.end_request()
    card = renderer.ui_store.get().cards[0]
    assert isinstance(card, AgentCard) and card.status == "stopped" and card.children[0].state == "canceled"
    assert agent_block(sink).split("\n")[1] == "  ⎿ 已中斷"


# ---------- 任務清單 ----------

def T(i, subject, status, active=""):
    return SimpleNamespace(id=str(i), subject=subject, status=status, activeForm=active, owner="")


def plain(lines):
    return [ln.plain for ln in lines]


def test_task_list_glyphs_by_status():
    lines = plain(task_list_lines([T(1, "寫測試", "completed"), T(2, "改程式", "in_progress", "改程式中"),
                                   T(3, "更新文件", "pending")], 80))
    assert lines == ["  ☒ 寫測試", "  ◼ 改程式中", "  ☐ 更新文件"]


def test_task_list_hidden_without_tasks_and_ignores_cancelled():
    assert task_list_lines([], 80) == [] and task_list_lines(None, 80) == []
    assert task_list_lines([T(1, "x", "cancelled")], 80) == []


def test_task_list_shows_five_and_counts_the_rest_preferring_open_work():
    tasks = [T(i, f"t{i}", "completed") for i in range(1, 5)] + [T(5, "a", "in_progress"), T(6, "b", "pending"),
                                                                  T(7, "c", "pending")]
    lines = plain(task_list_lines(tasks, 80))
    assert len(lines) == 6 and lines[-1] == "  … +2"
    assert "  ◼ a" in lines and "  ☐ b" in lines and "  ☐ c" in lines
    assert sum("☒" in ln for ln in lines) == 2


def test_task_list_lines_never_exceed_the_width():
    lines = task_list_lines([T(1, "很長很長的任務名稱" * 8, "pending")], 30)
    assert all(ln.cell_len <= 30 for ln in lines) and plain(lines)[0].endswith("…")


# ---------- 面板的鍵盤 ----------

def wire(h: Harness, reg: AgentRegistry, stopped: list[str]):
    s = h.screen
    s.panel_fn = lambda w, sel: agent_panel_lines(reg.snapshot(time.monotonic()), w, selected=sel)
    s.agents_fn = lambda: selectable_rows(reg.snapshot(time.monotonic()))
    s.agent_stop = lambda name: (stopped.append(name), True)[1]
    s.agent_clear = reg.clear
    s.agent_log = reg.transcript


def registry_with(*names: str) -> AgentRegistry:
    reg = AgentRegistry()
    for name in names:
        reg.start(name, description=f"d-{name}", stop=lambda: True)
    return reg


def panel_text(h: Harness) -> list[str]:
    return [ln for ln in "".join(t for _, t in h.screen._panel_fragments()).split("\n")]


@pytest.mark.asyncio
async def test_down_on_an_empty_box_selects_the_first_agent_and_up_down_move(tmp_path):
    reg = registry_with("a", "b")
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        assert any(ln.startswith("❯") and " a " in ln for ln in panel_text(h))
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "b")
        h.keys(DOWN)                                  # 到底不再動
        h.keys(UP)
        await until(lambda: h.screen._agent_sel == "a")
        assert not any(ln.startswith("❯") and " b " in ln for ln in panel_text(h))


@pytest.mark.asyncio
async def test_down_with_text_in_the_box_does_not_focus_the_panel(tmp_path):
    reg = registry_with("a")
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.keys("hi")
        await until(lambda: h.screen.input_area.text == "hi")
        h.keys(DOWN)
        h.keys("!")
        await until(lambda: h.screen.input_area.text == "hi!")
        assert h.screen._agent_sel is None


@pytest.mark.asyncio
async def test_without_agents_down_does_nothing(tmp_path):
    async with Harness(tmp_path) as h:
        wire(h, registry_with(), [])
        h.keys(DOWN)
        h.keys("z")
        await until(lambda: h.screen.input_area.text == "z")
        assert h.screen._agent_sel is None


@pytest.mark.asyncio
async def test_x_stops_a_running_agent_and_clears_a_finished_one(tmp_path):
    reg = registry_with("a", "b")
    reg.finish("b", "failed")
    stopped: list[str] = []
    async with Harness(tmp_path) as h:
        wire(h, reg, stopped)
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        h.keys("x")
        await until(lambda: stopped == ["a"])
        assert h.screen._agent_sel == "a" and h.screen.input_area.text == ""
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "b")
        h.keys("x")
        await until(lambda: "b" not in [r.name for r in reg.snapshot(time.monotonic())])
        await until(lambda: h.screen._agent_sel == "a")       # 清掉後選到剩下的那列


@pytest.mark.asyncio
async def test_esc_leaves_the_panel_without_interrupting(tmp_path):
    reg = registry_with("a")
    interrupted: list[int] = []
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.screen.on_interrupt = lambda: (interrupted.append(1), True)[1]
        h.screen.is_idle = lambda: False
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        h.keys(ESC)
        await until(lambda: h.screen._agent_sel is None)
        assert interrupted == []


@pytest.mark.asyncio
async def test_typing_while_the_panel_is_selected_returns_to_the_box_and_types(tmp_path):
    reg = registry_with("a")
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        h.keys("q")
        await until(lambda: h.screen.input_area.text == "q")
        assert h.screen._agent_sel is None


@pytest.mark.asyncio
async def test_enter_opens_the_agent_transcript_full_screen_and_esc_returns(tmp_path):
    reg = registry_with("a")
    reg.observe("a", ev.ToolCall(id="1", name="Read", args={"file_path": "x.py"}))
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        h.keys(ENTER)
        await until(lambda: isinstance(h.screen.panel, PagerPanel))
        shown = "".join(t for _, t in h.screen.panel.render(80, 12))
        assert "a（d-a）" in shown and "● Read(x.py)" in shown
        h.keys(ESC)
        await until(lambda: h.screen.panel is None)
        assert h.screen._agent_sel == "a"           # 回來後還選著同一列


@pytest.mark.asyncio
async def test_ctrl_t_toggles_the_task_list(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.task_fn = lambda w: task_list_lines([T(1, "x", "pending")], w)
        assert "☐ x" in "".join(t for _, t in h.screen._task_fragments())
        h.keys("\x14")
        await until(lambda: h.screen.show_tasks is False)
        assert h.screen._task_fragments() == []
        h.keys("\x14")
        await until(lambda: h.screen.show_tasks)


def test_pager_scrolls_and_follows_the_tail():
    lines = [f"row {i}" for i in range(50)]
    pager = PagerPanel("t", lambda: lines)
    text = "".join(t for _, t in pager.render(60, 10))
    assert "row 49" in text and "row 0\n" not in text and len(text.split("\n")) == 10
    pager.handle("home")
    assert "row 0" in "".join(t for _, t in pager.render(60, 10))
    pager.handle("end")
    assert "row 49" in "".join(t for _, t in pager.render(60, 10)) and pager.top is None
    pager.handle("escape")
    assert pager.closed


# ── checker 找到的三個問題 ────────────────────────────────────────────────

def test_finished_agents_beyond_the_keep_limit_are_dropped_from_the_registry():
    from penna.runtime.agent_registry import DONE, KEEP_FINISHED
    reg = AgentRegistry()
    for i in range(KEEP_FINISHED + 5):
        reg.start(f"a{i}")
        reg.note(f"a{i}", "line")
        reg.finish(f"a{i}", DONE)
    assert reg.transcript("a0") == [] and reg.transcript("a4") == []
    assert reg.transcript(f"a{KEEP_FINISHED + 4}") == ["line"]


def test_a_failed_agent_is_never_dropped_by_the_keep_limit():
    from penna.runtime.agent_registry import DONE, FAILED, KEEP_FINISHED
    reg = AgentRegistry()
    reg.start("bad")
    reg.finish("bad", FAILED)
    for i in range(KEEP_FINISHED + 3):
        reg.start(f"a{i}")
        reg.finish(f"a{i}", DONE)
    assert any(r.name == "bad" and r.status == FAILED for r in reg.snapshot(time.monotonic()))


def test_a_task_stopped_before_it_started_does_not_stay_running():
    from penna.runtime.agent_registry import STOPPED
    reg = AgentRegistry()
    entry = reg.start("early", background=True)
    state = {"done": None}
    entry.ended = lambda: state["done"]
    assert reg.snapshot(time.monotonic())[-1].status == "running"
    state["done"] = STOPPED                      # 背景任務在 job() 開始前就被停掉
    row = reg.snapshot(time.monotonic())[-1]
    assert row.status == STOPPED and not row.stoppable
    reg.clear("early")
    assert all(r.name != "early" for r in reg.snapshot(time.monotonic()))


@pytest.mark.asyncio
async def test_pasting_while_a_row_is_selected_lands_in_the_input_box(tmp_path):
    reg = registry_with("a")
    async with Harness(tmp_path) as h:
        wire(h, reg, [])
        h.keys(DOWN)
        await until(lambda: h.screen._agent_sel == "a")
        h.keys("\x1b[200~hello world\x1b[201~")
        await until(lambda: h.screen.input_area.text == "hello world")
