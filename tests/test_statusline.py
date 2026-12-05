"""即時單行狀態列（Track C）的單元與整合測試。"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from penna.runtime import events as ev
from penna.cli import render as render_mod
from penna.cli.commands import App, dispatch
from penna.context.project import ProjectContext
from penna.cli.render import Renderer, status_line, task_status_bits
from penna.context.session import Session
from penna.task.store import Task, TaskStore
from penna.runtime.usage import UsageTracker

from .fake import FakeModel
from .agent_factory import make_agent, scoped_engine


def make_console(encoding: str | None = None, *, width: int = 100, force_terminal: bool = False) -> Console:
    buf = io.StringIO() if encoding is None else type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    return Console(file=buf, width=width, force_terminal=force_terminal)


def out(console: Console) -> str:
    return console.file.getvalue()


@pytest.fixture(autouse=True)
def _clean_glyph_cache(monkeypatch):
    monkeypatch.setattr(render_mod, "_CAN_PRINT", {})
    yield


# ---- A. UsageTracker.snapshot() ------------------------------------------

def test_snapshot_aggregates_across_agents_and_copies_last_turn():
    ledger = UsageTracker()
    ledger.call(10_000, 1_500)
    ledger.tools(2)
    ledger.turn({"prompt_tokens": 10_000, "completion_tokens": 1_500},
                turns=1, tool_calls=2, duration_s=1.2, stop_reason="tool_use")
    ledger.request({"prompt_tokens": 10_000, "completion_tokens": 1_500, "last_prompt_tokens": 10_000},
                   turns=2, stop_reason="end_turn", duration_s=2.5)

    ledger.child("sub1").call(2_300, 3_000)
    ledger.child("sub1").tools(1)
    ledger.child("sub1").request({"prompt_tokens": 2_300, "completion_tokens": 3_000}, turns=1, stop_reason="end_turn")

    snap = ledger.snapshot()
    assert snap["prompt_tokens"] == 12_300
    assert snap["completion_tokens"] == 4_500
    assert snap["total_tokens"] == 16_800
    assert snap["calls"] == 2
    assert snap["turns"] == 3
    assert snap["tool_calls"] == 3
    assert snap["requests"] == 2
    assert snap["last_prompt_tokens"] == 10_000      # 每個 agent 自己上一次呼叫的 prompt，不被子 agent 的呼叫蓋掉
    assert snap["last_turn"]["agent"] == "lead"

    # last_turn 必須是複本，改快照不影響帳本內部狀態
    snap["last_turn"]["agent"] = "mutated"
    assert ledger.last_turn["agent"] == "lead"


def test_snapshot_resets_to_zero():
    ledger = UsageTracker()
    ledger.call(5_000, 800)
    ledger.turn({"prompt_tokens": 5_000, "completion_tokens": 800},
                turns=1, tool_calls=1, duration_s=0.5, stop_reason="end_turn")
    ledger.request({"prompt_tokens": 5_000, "completion_tokens": 800}, turns=1, stop_reason="end_turn")

    ledger.reset()
    snap = ledger.snapshot()
    assert snap == {
        "calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "requests": 0,
        "turns": 0,
        "tool_calls": 0,
        "last_turn": {},
        "last_prompt_tokens": 0,
        "last_request_s": 0.0,
    }


# ---- B. status_line() & task_status_bits() ------------------------------

def test_status_line_with_in_progress_task():
    c = make_console(width=120)
    tasks = [
        Task(id="2", subject="實作即時狀態列", status="in_progress", owner="lead"),
        Task(id="1", subject="已完成項目", status="completed"),
    ]
    bits = task_status_bits(c, tasks)
    line = status_line(
        c,
        task_bits=bits,
        usage={"prompt_tokens": 12_300, "completion_tokens": 4_500, "turns": 3},
        ctx_tokens=115_000,
        window=256_000,
        bar_width=8,
    )
    plain = line.plain
    assert line.no_wrap is True
    assert plain.startswith("⏺ ")
    assert "✱ #2 實作即時狀態列 (lead)" in plain
    assert "↑12.3k ↓4.5k" in plain
    assert "3 輪" in plain
    assert "ctx 44%" in plain
    assert "█" in plain and "115.0k/256.0k" in plain


def test_status_line_multiple_in_progress_sorted_numerically():
    c = make_console(width=120)
    tasks = [
        Task(id="10", subject="第十號任務", status="in_progress", owner="bob"),
        Task(id="2", subject="第二號任務", status="in_progress", owner="alice"),
        Task(id="5", subject="第五號任務", status="in_progress", owner="carol"),
    ]
    bits = task_status_bits(c, tasks)
    line = status_line(c, task_bits=bits, usage={}, ctx_tokens=0, window=100_000)
    assert "#2 第二號任務 (alice)" in line.plain
    assert "+2 進行中" in line.plain


def test_status_line_pending_and_idle_fallbacks():
    c = make_console(width=100)
    pending_bits = task_status_bits(c, [
        Task(id="1", subject="待辦一", status="pending"),
        Task(id="2", subject="待辦二", status="pending"),
    ])
    line_pending = status_line(c, task_bits=pending_bits, usage={}, ctx_tokens=0, window=100_000)
    assert "○ 2 待辦" in line_pending.plain

    idle_bits = task_status_bits(c, [Task(id="1", subject="做完了", status="completed")])
    line_idle = status_line(c, task_bits=idle_bits, usage={}, ctx_tokens=0, window=100_000)
    assert "idle" in line_idle.plain


def test_status_line_truncates_long_subject_and_console_width():
    c = make_console(width=55)
    long_subject = "這是一個非常非常非常非常非常非常非常非常非常非常非常長的任務標題"
    bits = task_status_bits(c, [Task(id="7", subject=long_subject, status="in_progress", owner="lead")])
    assert len(bits[0].plain) < len(long_subject) + 15
    assert "…" in bits[0].plain

    line = status_line(
        c,
        task_bits=bits,
        usage={"prompt_tokens": 99_000, "completion_tokens": 12_000, "turns": 8},
        ctx_tokens=80_000,
        window=128_000,
    )
    assert line.no_wrap is True
    assert cell_len(line.plain) <= 55


def test_status_line_without_tasks_disabled():
    c = make_console(width=100)
    line = status_line(
        c,
        task_bits=None,
        usage={"prompt_tokens": 2_000, "completion_tokens": 500, "turns": 1},
        ctx_tokens=20_000,
        window=100_000,
    )
    assert line.plain.startswith("⏺ ctx 20% ")        # 沒有任務片段：上下文水位排在最前面
    assert "↑2.0k ↓500" in line.plain
    assert "idle" not in line.plain


def test_status_line_cp950_and_ascii_fallback():
    # cp950 真實編碼串流不能拋出 UnicodeEncodeError，且 ⏺/✱ 降級為 *
    sink = io.TextIOWrapper(io.BytesIO(), encoding="cp950", newline="")
    c = Console(file=sink, width=100, force_terminal=False)
    bits = task_status_bits(c, [Task(id="1", subject="測試任務", status="in_progress", owner="lead")])
    line = status_line(
        c,
        task_bits=bits,
        usage={"prompt_tokens": 12_300, "completion_tokens": 4_500, "turns": 2},
        ctx_tokens=50_000,
        window=100_000,
        bar_width=8,
    )
    c.print(line)
    c.file.flush()
    written = sink.buffer.getvalue().decode("cp950")
    assert "⏺" not in written and "✱" not in written
    assert "* * #1 測試任務 (lead)" in written
    assert "↑12.3k ↓4.5k" in written

    # pure ASCII：方塊字元降級為 # 與 .
    c_ascii = make_console("ascii", width=100)
    bits_ascii = task_status_bits(c_ascii, [Task(id="1", subject="task", status="in_progress", owner="lead")])
    line_ascii = status_line(
        c_ascii,
        task_bits=bits_ascii,
        usage={"prompt_tokens": 1_000, "completion_tokens": 200, "turns": 1},
        ctx_tokens=50_000,
        window=100_000,
        bar_width=8,
    )
    assert "####...." in line_ascii.plain
    assert "^1.0k v200" in line_ascii.plain          # ↑ ↓ 在純 ASCII 終端機換成 ^ v
    assert "█" not in line_ascii.plain and "·" not in line_ascii.plain


# ---- C. Renderer 事件流（TTY vs 非 TTY）---------------------------------

def test_renderer_tty_emits_inline_updates_including_subagent_usage():
    c = make_console(width=100, force_terminal=True)
    calls: list[int] = []

    def make_status():
        calls.append(1)
        return status_line(c, task_bits=None, usage={"prompt_tokens": len(calls) * 1000, "completion_tokens": 100},
                           ctx_tokens=10_000, window=100_000)

    r = Renderer(c, status_fn=make_status)
    # 子代理的 Usage 事件也必須更新狀態列（不能被非 lead 過濾掉）
    r.handle(ev.Usage(agent="sub1", prompt_tokens=1000, completion_tokens=100, total_tokens=1100))
    r.handle(ev.ToolCall(id="tc1", name="Read", args={"path": "a.py"}))
    r.handle(ev.TaskChanged(task_id="1", subject="修 bug", status="in_progress", owner="lead"))
    r.handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=1000, completion_tokens=100, tool_calls=1))
    r.handle(ev.Done(final_text="ok", stop_reason="end_turn", turns=1,
                     usage={"prompt_tokens": 1000, "completion_tokens": 100}))

    assert len(calls) == 5
    raw = out(c)
    assert "\x1b[2K\r" in raw
    assert "↑5.0k ↓100" in re.sub(r"\x1b\[[0-9;]*m", "", raw)     # 兩個數字各有顏色，字本身是連在一起的


def test_renderer_non_tty_only_emits_on_done_without_ansi_clear():
    c = make_console(width=100, force_terminal=False)
    calls: list[int] = []

    def make_status():
        calls.append(1)
        return status_line(c, task_bits=None, usage={"prompt_tokens": 3_000, "completion_tokens": 400, "turns": 1},
                           ctx_tokens=10_000, window=100_000)

    r = Renderer(c, status_fn=make_status)
    r.handle(ev.Usage(agent="sub1", prompt_tokens=1000, completion_tokens=100, total_tokens=1100))
    r.handle(ev.ToolCall(id="tc1", name="Read", args={"path": "a.py"}))
    r.handle(ev.TaskChanged(task_id="1", subject="修 bug", status="in_progress", owner="lead"))
    r.handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=1000, completion_tokens=100, tool_calls=1))
    assert len(calls) == 0

    r.handle(ev.Done(final_text="ok", stop_reason="end_turn", turns=1,
                     usage={"prompt_tokens": 3000, "completion_tokens": 400}))
    assert len(calls) == 1
    raw = out(c)
    assert "\x1b[2K" not in raw
    assert "↑3.0k ↓400" in raw          # 狀態列的格式（結束摘要印的是「in / out」，不能拿來當證據）


# ---- D. /new 與 /clear 重置快照 -----------------------------------------

class _Cfg:
    context_tokens = 100_000
    base_url = "http://x/v1"


def _make_app(tmp_path: Path) -> App:
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, FakeModel(), mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    console = make_console(width=100)
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=_Cfg())


@pytest.mark.asyncio
async def test_new_and_clear_reset_usage_snapshot(tmp_path: Path):
    app = _make_app(tmp_path)
    app.agent.scope.usage.call(8_000, 1_200)
    app.agent.scope.usage.request({"prompt_tokens": 8_000, "completion_tokens": 1_200}, turns=2, stop_reason="end_turn")
    assert app.agent.scope.usage.snapshot()["total_tokens"] == 9_200

    await dispatch("/new", app)
    snap_after_new = app.agent.scope.usage.snapshot()
    assert snap_after_new["total_tokens"] == 0
    assert snap_after_new["turns"] == 0
    assert snap_after_new["last_prompt_tokens"] == 0

    app.agent.scope.usage.call(4_000, 500)
    app.agent.scope.usage.request({"prompt_tokens": 4_000, "completion_tokens": 500}, turns=1, stop_reason="end_turn")
    assert app.agent.scope.usage.snapshot()["total_tokens"] == 4_500

    await dispatch("/clear", app)
    snap_after_clear = app.agent.scope.usage.snapshot()
    assert snap_after_clear["total_tokens"] == 0
    assert snap_after_clear["turns"] == 0
    assert snap_after_clear["last_prompt_tokens"] == 0


@pytest.mark.parametrize("view", ["usage_view", "status_view"])
def test_usage_and_status_color_the_context_bar_with_the_same_water_levels_as_the_status_row(tmp_path: Path, monkeypatch, view):
    """256k 視窗、64k 清除、100k 摘要：70k 只有 27%，照佔比是綠，照水位已經是黃，和狀態列同一個顏色。"""
    from types import SimpleNamespace
    from penna.cli import views

    app = _make_app(tmp_path)
    monkeypatch.setattr(views, "context_estimate", lambda agent: tokens[0])
    monkeypatch.setattr(views, "effective_window", lambda agent, cfg=None: 256_000)
    monkeypatch.setattr(app.agent, "effective_compaction", lambda: SimpleNamespace(clear_at=64_000, summarize_at=100_000))
    colors = {"green": "\x1b[32m", "yellow": "\x1b[33m", "red": "\x1b[31m"}
    for tokens_now, level in ((50_000, "green"), (70_000, "yellow"), (120_000, "red")):
        tokens = [tokens_now]
        c = Console(file=io.StringIO(), width=100, force_terminal=True, color_system="standard")
        c.print(*getattr(views, view)(app, c))
        text = out(c)
        pct = render_mod.fmt_pct(tokens_now, 256_000)
        assert f"{colors[level]}  {pct}" in text, (view, tokens_now, level)
        assert f"{colors[level]}█" in text, (view, tokens_now, level)
        row = status_line(c, task_bits=None, usage={}, ctx_tokens=tokens_now, window=256_000, clear_at=64_000, summarize_at=100_000)
        assert {sp.style for sp in row.spans} & set(colors) == {level}      # 狀態列是同一個顏色


def test_the_request_summary_bar_has_the_same_color_as_the_status_row_at_every_water_level():
    """256k 視窗、64k 清除、100k 摘要：70k 只有 27%，照佔比是綠，照水位是黃；結束摘要的條要跟狀態列同一個顏色。"""
    colors = {"green": "\x1b[32m", "yellow": "\x1b[33m", "red": "\x1b[31m"}
    for tokens_now, level in ((50_000, "green"), (64_000, "yellow"), (70_000, "yellow"), (99_999, "yellow"),
                              (100_000, "red"), (120_000, "red")):
        c = Console(file=io.StringIO(), width=120, force_terminal=True, color_system="standard")
        Renderer(c, window=256_000, context_fn=lambda: tokens_now, thresholds_fn=lambda: (64_000, 100_000)).handle(
            ev.Done(final_text="", stop_reason="end_turn", turns=1))
        text = out(c)
        assert [code for code in colors.values() if f"{code}█" in text] == [colors[level]], (tokens_now, level)
        row = status_line(c, task_bits=None, usage={}, ctx_tokens=tokens_now, window=256_000, clear_at=64_000, summarize_at=100_000)
        assert {sp.style for sp in row.spans} & set(colors) == {level}      # 狀態列是同一個顏色


def test_the_request_summary_bar_falls_back_to_the_ratio_color_without_thresholds():
    """-p、JSON 輸出和單獨建的 Renderer 不知道壓縮門檻：照佔比上色（70k/256k = 27%，綠）。"""
    for kw in ({}, {"thresholds_fn": lambda: None}):
        c = Console(file=io.StringIO(), width=120, force_terminal=True, color_system="standard")
        Renderer(c, window=256_000, context_fn=lambda: 70_000, **kw).handle(
            ev.Done(final_text="", stop_reason="end_turn", turns=1))
        assert "\x1b[32m█" in out(c)


# ---- E. 狀態列永遠一列：窄了依序丟片段；水位顏色看真正的壓縮門檻 ----------------

def telemetry(width: int, *, mode: str | None = "default", last_s: float = 12.4, tasks: bool = True,
              subject: str = "實作即時狀態列", ctx: int = 115_000, window: int = 256_000, **kw):
    c = make_console(width=width)
    bits = task_status_bits(c, [Task(id="2", subject=subject, status="in_progress", owner="lead")]) if tasks else None
    usage = {"prompt_tokens": 12_300, "completion_tokens": 4_500, "turns": 3, "last_request_s": last_s}
    return status_line(c, task_bits=bits, usage=usage, ctx_tokens=ctx, window=window,
                       clear_at=64_000, summarize_at=100_000, mode=mode, **kw)


def segments(line) -> tuple[bool, bool, bool]:
    """(模式提示, token 與輪數, 上次耗時) 各自還在不在。"""
    return ("Shift+Tab 切換模式" in line.plain, "↑12.3k ↓4.5k · 3 輪" in line.plain, "上次 12s" in line.plain)


def test_status_row_drops_the_hint_then_the_token_details_then_the_duration():
    shown = {120: (True, True, True), 100: (False, True, True), 80: (False, False, True), 70: (False, False, False)}
    for width, expected in shown.items():
        line = telemetry(width)
        assert segments(line) == expected, (width, line.plain)
        assert line.no_wrap and "\n" not in line.plain and cell_len(line.plain) <= width
        assert "✱ #2 實作即時狀態列 (lead)" in line.plain      # 任務與上下文水位一路都在
        assert "ctx 44%" in line.plain and "115.0k/256.0k" in line.plain and "█" in line.plain


def test_status_row_keeps_the_context_level_at_every_narrow_width():
    long_subject = "這是一個非常非常非常非常非常非常長的任務標題"
    for width in (60, 50, 40, 30, 24):
        for subject in ("短", long_subject):
            line = telemetry(width, subject=subject)
            assert cell_len(line.plain) <= width and "\n" not in line.plain, (width, line.plain)
            assert "ctx 44% " in line.plain and "115.0k/256.0k" in line.plain, (width, line.plain)
            assert segments(line) == (False, False, False)
    assert "█" in telemetry(60).plain and "(lead)" in telemetry(60).plain       # 60：只縮進度條，任務原樣
    assert "…" in telemetry(40, subject=long_subject).plain                     # 40：進度條縮到底之後才縮短任務
    assert telemetry(24).plain == "⏺ ctx 44% 115.0k/256.0k"                    # 24：連任務都讓出來，水位還在


def test_a_clipped_cjk_task_ends_with_the_ellipsis_and_no_stray_space_before_it():
    """全形字被切在半個的位置時，不能補一個空白在 … 前面（寬度 40、42、44… 都會碰到）。"""
    subject = "這是一個非常非常非常非常非常非常長的任務標題"
    clipped = 0
    for width in range(30, 60):
        line = telemetry(width, subject=subject)
        assert cell_len(line.plain) <= width, (width, line.plain)
        assert " …" not in line.plain and "  " not in line.plain, (width, line.plain)
        clipped += "…" in line.plain
    assert clipped > 5
    assert "這是… · ctx" in telemetry(41, subject=subject).plain and "這是一… · ctx" in telemetry(43, subject=subject).plain


def test_a_clipped_cjk_line_on_an_ascii_console_has_no_stray_space_either():
    c = make_console("ascii", width=20)
    line = status_line(c, task_bits=[Text("這是一個非常非常非常非常長的任務標題")], usage={}, ctx_tokens=0, window=0)
    assert line.plain.endswith("...") and cell_len(line.plain) <= 20 and " ..." not in line.plain


def test_status_row_shows_the_mode_only_when_asked_and_names_a_non_default_mode():
    assert "Shift+Tab" not in telemetry(200, mode=None).plain                   # 呼叫端不提供模式就沒有提示
    assert telemetry(200).plain.endswith(" · Shift+Tab 切換模式")
    assert telemetry(200, mode="acceptEdits").plain.endswith(" · ⏵⏵ acceptEdits（Shift+Tab 切換）")
    assert "Shift+Tab 切換模式" not in telemetry(200, mode="plan").plain


def test_status_row_has_no_duration_before_the_first_request_ends():
    line = telemetry(200, last_s=0.0)
    assert "上次" not in line.plain and segments(line) == (True, True, False)


def test_status_row_without_a_known_window_has_no_context_segment_and_still_fits():
    for width in (120, 40, 12):
        line = telemetry(width, window=0, ctx=0)
        assert "ctx" not in line.plain and cell_len(line.plain) <= width and "\n" not in line.plain


@pytest.mark.parametrize("tokens, level", [
    (0, "green"), (50_000, "green"), (63_999, "green"),
    (64_000, "yellow"), (70_000, "yellow"), (99_999, "yellow"),
    (100_000, "red"), (200_000, "red"),
])
def test_context_level_follows_the_real_compaction_thresholds(tokens, level):
    """256k 視窗、64k 清除、100k 摘要：70k 只有 27%，照佔比還是綠，照水位已經是黃。"""
    line = telemetry(200, mode=None, ctx=tokens)
    levels = {sp.style for sp in line.spans} & {"green", "yellow", "red"}
    assert levels == {level}                                    # 百分比與進度條同一個顏色


def test_water_style_prefers_red_when_both_thresholds_are_equal():
    assert render_mod.water_style(500, 500, 500) == "red"
    assert render_mod.water_style(499, 500, 500) == "green"


def test_context_level_falls_back_to_the_ratio_without_thresholds():
    c = make_console(width=200)
    for tokens, level in ((70_000, "green"), (140_000, "yellow"), (210_000, "red")):    # 27%、55%、82%
        line = status_line(c, task_bits=None, usage={}, ctx_tokens=tokens, window=256_000)
        assert {sp.style for sp in line.spans} & {"green", "yellow", "red"} == {level}


def test_status_row_mode_hint_degrades_on_a_cp950_console():
    sink = io.TextIOWrapper(io.BytesIO(), encoding="cp950", newline="")
    c = Console(file=sink, width=120, force_terminal=False)
    line = status_line(c, task_bits=None, usage={"prompt_tokens": 1_000, "completion_tokens": 200}, ctx_tokens=1_000,
                       window=100_000, mode="plan")
    c.print(line)
    c.file.flush()
    written = sink.buffer.getvalue().decode("cp950")
    assert ">> plan（Shift+Tab 切換）" in written and "⏵" not in written
    assert "↑1.0k ↓200" in written


def test_snapshot_carries_the_last_request_duration_for_the_status_row():
    ledger = UsageTracker()
    assert ledger.snapshot()["last_request_s"] == 0.0
    ledger.request({"prompt_tokens": 100, "completion_tokens": 20}, turns=1, stop_reason="end_turn", duration_s=12.4)
    assert ledger.snapshot()["last_request_s"] == 12.4
    ledger.reset()
    assert ledger.snapshot()["last_request_s"] == 0.0
