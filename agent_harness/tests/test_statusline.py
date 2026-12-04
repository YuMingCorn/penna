"""即時單行狀態列（Track C）的單元與整合測試。"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.console import Console

from agent_harness.runtime import events as ev
from agent_harness.cli import render as render_mod
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.project import ProjectContext
from agent_harness.runtime.loop import AgentContext
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer, status_line, task_status_bits
from agent_harness.context.session import Session
from agent_harness.task.store import Task, TaskStore
from agent_harness.runtime.usage import UsageLedger

from .fake import FakeModel


def make_console(encoding: str | None = None, *, width: int = 100, force_terminal: bool = False) -> Console:
    buf = io.StringIO() if encoding is None else type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    return Console(file=buf, width=width, force_terminal=force_terminal)


def out(console: Console) -> str:
    return console.file.getvalue()


@pytest.fixture(autouse=True)
def _clean_glyph_cache(monkeypatch):
    monkeypatch.setattr(render_mod, "_CAN_PRINT", {})
    yield


# ---- A. UsageLedger.snapshot() ------------------------------------------

def test_snapshot_aggregates_across_agents_and_copies_last_turn():
    ledger = UsageLedger()
    ledger.call("lead", 10_000, 1_500)
    ledger.tools("lead", 2)
    ledger.turn("lead", {"prompt_tokens": 10_000, "completion_tokens": 1_500},
                turns=1, tool_calls=2, duration_s=1.2, stop_reason="tool_use")
    ledger.request("lead", {"prompt_tokens": 10_000, "completion_tokens": 1_500, "last_prompt_tokens": 10_000},
                   turns=2, stop_reason="end_turn", duration_s=2.5)

    ledger.call("sub1", 2_300, 3_000)
    ledger.tools("sub1", 1)
    ledger.request("sub1", {"prompt_tokens": 2_300, "completion_tokens": 3_000}, turns=1, stop_reason="end_turn")

    snap = ledger.snapshot()
    assert snap["prompt_tokens"] == 12_300
    assert snap["completion_tokens"] == 4_500
    assert snap["total_tokens"] == 16_800
    assert snap["calls"] == 2
    assert snap["turns"] == 3
    assert snap["tool_calls"] == 3
    assert snap["requests"] == 2
    assert snap["last_prompt_tokens"] == 2_300
    assert snap["last_turn"]["agent"] == "lead"

    # last_turn 必須是複本，改快照不影響帳本內部狀態
    snap["last_turn"]["agent"] = "mutated"
    assert ledger.last_turn["agent"] == "lead"


def test_snapshot_resets_to_zero():
    ledger = UsageLedger()
    ledger.call("lead", 5_000, 800)
    ledger.turn("lead", {"prompt_tokens": 5_000, "completion_tokens": 800},
                turns=1, tool_calls=1, duration_s=0.5, stop_reason="end_turn")
    ledger.request("lead", {"prompt_tokens": 5_000, "completion_tokens": 800}, turns=1, stop_reason="end_turn")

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
    assert "12.3k in / 4.5k out" in plain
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
    assert line.plain.startswith("⏺ 2.0k in / 500 out")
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
    assert "12.3k in / 4.5k out" in written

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
    assert "█" not in line_ascii.plain and "·" not in line_ascii.plain


# ---- C. Renderer 事件流（TTY vs 非 TTY）---------------------------------

def test_renderer_tty_emits_inline_updates_including_teammate_usage():
    c = make_console(width=100, force_terminal=True)
    calls: list[int] = []

    def make_status():
        calls.append(1)
        return status_line(c, task_bits=None, usage={"prompt_tokens": len(calls) * 1000, "completion_tokens": 100},
                           ctx_tokens=10_000, window=100_000)

    r = Renderer(c, status_fn=make_status)
    # 團隊成員的 Usage 事件也必須更新狀態列（不能被非 lead 過濾掉）
    r.handle(ev.Usage(agent="teammate-1", prompt_tokens=1000, completion_tokens=100, total_tokens=1100))
    r.handle(ev.ToolCall(id="tc1", name="Read", args={"path": "a.py"}))
    r.handle(ev.TaskChanged(task_id="1", subject="修 bug", status="in_progress", owner="lead"))
    r.handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=1000, completion_tokens=100, tool_calls=1))
    r.handle(ev.Done(final_text="ok", stop_reason="end_turn", turns=1,
                     usage={"prompt_tokens": 1000, "completion_tokens": 100}))

    assert len(calls) == 5
    raw = out(c)
    assert "\x1b[2K\r" in raw
    assert "5.0k in / 100 out" in raw


def test_renderer_non_tty_only_emits_on_done_without_ansi_clear():
    c = make_console(width=100, force_terminal=False)
    calls: list[int] = []

    def make_status():
        calls.append(1)
        return status_line(c, task_bits=None, usage={"prompt_tokens": 3_000, "completion_tokens": 400, "turns": 1},
                           ctx_tokens=10_000, window=100_000)

    r = Renderer(c, status_fn=make_status)
    r.handle(ev.Usage(agent="teammate-1", prompt_tokens=1000, completion_tokens=100, total_tokens=1100))
    r.handle(ev.ToolCall(id="tc1", name="Read", args={"path": "a.py"}))
    r.handle(ev.TaskChanged(task_id="1", subject="修 bug", status="in_progress", owner="lead"))
    r.handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=1000, completion_tokens=100, tool_calls=1))
    assert len(calls) == 0

    r.handle(ev.Done(final_text="ok", stop_reason="end_turn", turns=1,
                     usage={"prompt_tokens": 3000, "completion_tokens": 400}))
    assert len(calls) == 1
    raw = out(c)
    assert "\x1b[2K" not in raw
    assert "3.0k in / 400 out" in raw


# ---- D. /new 與 /clear 重置快照 -----------------------------------------

class _Cfg:
    context_tokens = 100_000
    base_url = "http://x/v1"


def _make_app(tmp_path: Path) -> App:
    perms = PermissionEngine.from_strings(tmp_path, "default")
    ctx = AgentContext(workdir=tmp_path, model=FakeModel(), permissions=perms)
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = Session.create(tmp_path, persist=False)
    console = make_console(width=100)
    return App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=_Cfg(), team=None)


@pytest.mark.asyncio
async def test_new_and_clear_reset_usage_snapshot(tmp_path: Path):
    app = _make_app(tmp_path)
    app.ctx.usage.call("lead", 8_000, 1_200)
    app.ctx.usage.request("lead", {"prompt_tokens": 8_000, "completion_tokens": 1_200}, turns=2, stop_reason="end_turn")
    assert app.ctx.usage.snapshot()["total_tokens"] == 9_200

    await dispatch("/new", app)
    snap_after_new = app.ctx.usage.snapshot()
    assert snap_after_new["total_tokens"] == 0
    assert snap_after_new["turns"] == 0
    assert snap_after_new["last_prompt_tokens"] == 0

    app.ctx.usage.call("lead", 4_000, 500)
    app.ctx.usage.request("lead", {"prompt_tokens": 4_000, "completion_tokens": 500}, turns=1, stop_reason="end_turn")
    assert app.ctx.usage.snapshot()["total_tokens"] == 4_500

    await dispatch("/clear", app)
    snap_after_clear = app.ctx.usage.snapshot()
    assert snap_after_clear["total_tokens"] == 0
    assert snap_after_clear["turns"] == 0
    assert snap_after_clear["last_prompt_tokens"] == 0
