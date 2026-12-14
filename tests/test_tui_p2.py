"""Behavioral tests for TUI Interaction Spec P2 (ADR 0010):
1. Default folding limits (RESULT_PREVIEW_LINES=3, DIFF_PREVIEW_LINES=12) and oversized output (>CARD_EXPANDED_LINES)
   spillover to private temp file + /pager viewer.
2. Strict 4-tier 80-column status bar drop priority with CJK width accounting and reserved prefix badge cells.
3. Live background work exit guard on 2nd Ctrl+C, 2nd Ctrl+D, and /exit.
4. Live network retry countdown in activity bar and partial-output retention + retry hint on error exhaustion.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.utils import get_cwidth
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from penna.cli.commands import dispatch
from penna.cli.pager import PagerPanel
from penna.cli.render import Renderer, card_text, status_line, task_status_bits
from penna.cli.tui_state import ToolCard, set_pending_approvals
from penna.config.defaults import DEFAULTS_REGISTRY, int_constant
from penna.runtime import events as ev

from .helpers.input_layer import FakeInputLayer, make_app
from .helpers.screen import Harness, until


def _plain(frags) -> str:
    return "".join(t for _, t in frags)


# ---- 1. Default folding limits & oversized output spillover + /pager -------


def test_default_preview_line_constants_and_folding():
    assert DEFAULTS_REGISTRY["RESULT_PREVIEW_LINES"] == 3
    assert DEFAULTS_REGISTRY["DIFF_PREVIEW_LINES"] == 12
    assert int_constant("RESULT_PREVIEW_LINES") == 3
    assert int_constant("DIFF_PREVIEW_LINES") == 12

    console = Console(file=io.StringIO(), width=120, force_terminal=False)
    plain_card = ToolCard(
        id="t1",
        name="Bash",
        agent="lead",
        args_summary="ls",
        state="success",
        content="\n".join(f"row {i}" for i in range(1, 11)),
        is_diff=False,
    )
    collapsed = card_text(console, plain_card, expanded=False).plain
    assert "row 3" in collapsed
    assert "row 4" not in collapsed
    assert "另 7 行" in collapsed
    assert "Ctrl+O 展開" in collapsed

    diff_body = "\n".join(f"+added_{i}" for i in range(1, 21))
    diff_card = ToolCard(
        id="t2",
        name="Edit",
        agent="lead",
        args_summary="a.py",
        state="success",
        content=f"Edited a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,20 @@\n{diff_body}",
        is_diff=True,
    )
    diff_collapsed = card_text(console, diff_card, expanded=False).plain
    # Visible lines after header stripping: "Edited a.py", "@@ ...", "+added_1" .. "+added_10" (12 lines total)
    assert "+added_10" in diff_collapsed
    assert "+added_11" not in diff_collapsed
    assert "另 10 行" in diff_collapsed


@pytest.mark.asyncio
async def test_oversized_tool_output_spills_to_temp_file_and_opens_with_pager(tmp_path: Path):
    console = Console(file=io.StringIO(), width=120, force_terminal=False)
    cards_seen: dict[str, Text] = {}
    renderer = Renderer(console)
    renderer.card_sink = lambda cid, txt: cards_seen.__setitem__(cid, txt)

    total_lines = int_constant("CARD_EXPANDED_LINES") + 50
    big_content = "\n".join(f"log line {i}" for i in range(1, total_lines + 1))

    renderer.handle(ev.ToolCall(id="call1", name="Bash", args={"command": "cat big.log"}))
    renderer.handle(ev.ToolResult(tool_call_id="call1", name="Bash", content=big_content))

    assert renderer.last_spill is not None
    spill_title, spill_path = renderer.last_spill
    p = Path(spill_path)
    try:
        assert "Bash" in spill_title
        assert p.is_file()
        assert p.read_text(encoding="utf-8") == big_content

        stored = next(c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard))
        assert stored.spill_path == spill_path

        # Expanded card shows spill path + /pager hint alongside Ctrl+O 收合
        renderer.toggle_all_cards()
        expanded_plain = cards_seen[stored.id].plain
        assert "Ctrl+O 收合" in expanded_plain
        assert f"完整輸出已存至 {spill_path}（/pager 檢視）" in expanded_plain

        # /pager without args opens PagerPanel on renderer.last_spill
        opened_panels: list[PagerPanel] = []

        async def fake_open_panel(panel: PagerPanel) -> bool:
            opened_panels.append(panel)
            return True

        input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=fake_open_panel)
        app, buf = make_app(tmp_path, input_layer=input_layer)
        app.renderer = renderer

        res = await dispatch("/pager", app)
        assert not res.error
        assert len(opened_panels) == 1
        panel = opened_panels[0]
        assert isinstance(panel, PagerPanel)
        rendered = _plain(panel.render(80, 20))
        assert "log line 1" in rendered
        assert spill_path in rendered

        # /pager with explicit path also opens PagerPanel
        explicit = tmp_path / "notes.txt"
        explicit.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        res2 = await dispatch(f"/pager {explicit}", app)
        assert not res2.error
        assert len(opened_panels) == 2
        assert "alpha" in _plain(opened_panels[1].render(80, 20))

        # /pager when no spill exists prints a helpful message
        app.renderer.last_spill = None
        res3 = await dispatch("/pager", app)
        assert not res3.error
        assert "/pager" in buf.getvalue()
    finally:
        p.unlink(missing_ok=True)


# ---- 2. Strict 4-tier 80-column status bar drop priority -------------------


def test_status_line_4_tier_80_col_drop_priority_with_cjk_and_reserved_badges():
    console = Console(file=io.StringIO(), width=80, force_terminal=False, legacy_windows=False)
    task = SimpleNamespace(id="7", status="in_progress", subject="整理中文狀態列與權限確認互動介面", owner="lead")
    bits = task_status_bits(console, [task])
    usage = {"prompt_tokens": 24_500, "completion_tokens": 3_200, "turns": 6, "last_request_s": 4.2}

    # 80 cols with pending approval badge (reserved_cells=21) + non-default mode + agents + task + tokens + last + bg
    reserved = 21
    line = status_line(
        console,
        task_bits=bits,
        usage=usage,
        ctx_tokens=45_000,
        window=100_000,
        mode="acceptEdits",
        background="摘要中",
        agents=2,
        shells=3,
        reserved_cells=reserved,
    )
    plain = line.plain
    assert line.cell_len <= 80 - reserved
    # Tier 1 & Tier 2 ALWAYS survive
    assert "acceptEdits" in plain
    assert "ctx 45%" in plain
    # At avail <= 80, progress bar & used/window are hidden
    assert "45.0k/100.0k" not in plain
    assert "█" not in plain and "ctx 45% #" not in plain and "ctx 45% ·" in plain
    # Tier 4 dropped first
    assert "↑24.5k" not in plain
    assert "上次" not in plain
    assert "摘要中" not in plain

    # Even with BOTH select-mode badge + pending approval badge (reserved_cells=37), Tier 1 & Tier 2 survive at 80 cols
    both_reserved = 37
    tight_line = status_line(
        console,
        task_bits=bits,
        usage=usage,
        ctx_tokens=45_000,
        window=100_000,
        mode="plan",
        background="摘要中",
        agents=2,
        shells=3,
        reserved_cells=both_reserved,
    )
    assert tight_line.cell_len <= 80 - both_reserved
    assert "plan" in tight_line.plain
    assert "ctx 45%" in tight_line.plain

    # Verify task shortens down to >= MIN_TASK_CELLS before being dropped (when Tier 4 is already gone)
    short_task_line = status_line(
        console,
        task_bits=bits,
        usage=usage,
        ctx_tokens=45_000,
        window=100_000,
        mode="plan",
        agents=0,
        shells=0,
        reserved_cells=40,
    )
    assert short_task_line.cell_len <= 40
    assert "plan" in short_task_line.plain
    assert "ctx 45%" in short_task_line.plain
    assert "#7" in short_task_line.plain  # shortened task survives instead of being dropped


@pytest.mark.asyncio
async def test_fullscreen_status_fragments_respect_reserved_cells_at_80_cols(tmp_path: Path):
    async with Harness(tmp_path) as h:
        h.screen.resize(80, 24)
        h.screen.ui.store.update(set_pending_approvals(2))
        h.screen.toggle_select_mode()
        h.screen.status_fn = lambda: status_line(
            h.screen.console,
            task_bits=task_status_bits(h.screen.console, [SimpleNamespace(id="1", status="in_progress", subject="中文任務名稱", owner="")]),
            usage={"prompt_tokens": 12_000, "completion_tokens": 1_500, "turns": 3, "last_request_s": 2.0},
            ctx_tokens=60_000,
            window=100_000,
            mode="acceptEdits",
            agents=2,
            shells=1,
            reserved_cells=h.screen.status_reserved_cells,
        )
        frags = h.screen._status_fragments()
        rendered = _plain(frags)
        total_cells = sum(get_cwidth(t) for _, t in frags)
        assert total_cells <= 80
        assert "[選取模式 F2]" in rendered
        assert "⚠ 待核准 2" in rendered
        assert "acceptEdits" in rendered
        assert "ctx 60%" in rendered
        assert "60.0k/100.0k" not in rendered
        assert "↑12.0k" not in rendered


# ---- 3. Live background work exit guard (Ctrl+C, Ctrl+D, /exit) ------------


@pytest.mark.asyncio
async def test_exit_guard_ctrl_c_and_ctrl_d_with_live_background_work(tmp_path: Path):
    delivered: list[str | None] = []
    live = 2
    now = 100.0

    async with Harness(tmp_path, clock=lambda: now) as h:
        h.screen.on_submit = delivered.append
        h.screen.live_background_count = lambda: live

        # 1st Ctrl+C -> arms exit, does not prompt confirmation yet
        h.keys("\x03")
        await until(lambda: "再按一次 Ctrl-C 離開" in h.screen.notice)
        assert delivered == []
        assert h.screen._confirm_exit_count is None

        # 2nd Ctrl+C with live > 0 -> inline y confirmation, does NOT exit
        now += 0.2
        h.keys("\x03")
        await until(lambda: h.screen._confirm_exit_count == 2)
        assert "尚有 2 個背景工作執行中，按 y 或 Ctrl+C 強制中止並離開，其他鍵返回" in h.screen.notice
        assert delivered == []

        # Pressing Enter cancels exit and stays alive
        h.keys("\r")
        await until(lambda: h.screen._confirm_exit_count is None)
        assert h.screen.notice == "已取消離開"
        assert delivered == []
        assert h.screen.input_area.text == ""

        # Trigger again via 2nd Ctrl+C, cancel with Esc
        now += 0.2
        h.keys("\x03")
        await until(lambda: "再按一次 Ctrl-C 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x03")
        await until(lambda: h.screen._confirm_exit_count == 2)
        h.keys("\x1b")
        await until(lambda: h.screen._confirm_exit_count is None)
        assert h.screen.notice == "已取消離開"
        assert delivered == []

        # Trigger via 2nd Ctrl+D, cancel with 'n' (does not type 'n' into composer)
        now += 0.2
        h.keys("\x04")
        await until(lambda: "再按一次 Ctrl-D 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x04")
        await until(lambda: h.screen._confirm_exit_count == 2)
        h.keys("n")
        await until(lambda: h.screen._confirm_exit_count is None)
        assert h.screen.notice == "已取消離開"
        assert h.screen.input_area.text == ""
        assert delivered == []

        # Trigger via 2nd Ctrl+D, confirm with 'y' -> exits (delivers None)
        now += 0.2
        h.keys("\x04")
        await until(lambda: "再按一次 Ctrl-D 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x04")
        await until(lambda: h.screen._confirm_exit_count == 2)
        h.keys("y")
        await until(lambda: delivered == [None])
        assert h.screen._confirm_exit_count is None


@pytest.mark.asyncio
async def test_exit_guard_exits_immediately_when_no_live_background_work(tmp_path: Path):
    delivered: list[str | None] = []
    now = 50.0

    async with Harness(tmp_path, clock=lambda: now) as h:
        h.screen.on_submit = delivered.append
        h.screen.live_background_count = lambda: 0

        # 2nd Ctrl+C exits immediately
        h.keys("\x03")
        await until(lambda: "再按一次 Ctrl-C 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x03")
        await until(lambda: delivered == [None])
        assert h.screen._confirm_exit_count is None

        # 2nd Ctrl+D exits immediately
        delivered.clear()
        now += 1.0
        h.keys("\x04")
        await until(lambda: "再按一次 Ctrl-D 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x04")
        await until(lambda: delivered == [None])
        assert h.screen._confirm_exit_count is None


@pytest.mark.asyncio
async def test_slash_exit_confirms_when_background_work_alive_and_exits_when_zero(tmp_path: Path):
    fake_input = FakeInputLayer(choices=["n", "y"])
    app, buf = make_app(tmp_path, input_layer=fake_input)

    # With 0 live background work -> exits immediately without prompting
    res_zero = await dispatch("/exit", app)
    assert res_zero.exit is True
    assert fake_input.choice_calls == []

    # Start a live background task
    async def sleeper() -> None:
        await asyncio.sleep(60)

    rec = await app.agent.services.background_tasks.submit("worker", sleeper)
    try:
        assert app.agent.services.background_tasks.live_count() == 1

        # User picks 'n' -> stays alive and prints 已取消離開
        res_cancel = await dispatch("/exit", app)
        assert res_cancel.exit is False
        assert "已取消離開" in buf.getvalue()
        assert len(fake_input.choice_calls) == 1
        prompt, choices, default, _ = fake_input.choice_calls[0]
        assert "尚有 1 個背景工作執行中" in prompt
        assert [c.key for c in choices] == ["n", "y"]
        assert default == "n"

        # User picks 'y' -> exits
        res_confirm = await dispatch("/exit", app)
        assert res_confirm.exit is True
    finally:
        app.agent.services.background_tasks.kill(rec.id)
        await app.agent.services.background_tasks.shutdown()


# ---- 4. Network retry live countdown & error partial-output retention ------


@pytest.mark.asyncio
async def test_model_retry_live_countdown_ticks_down_and_error_preserves_partial_text(tmp_path: Path):
    now = 1000.0
    async with Harness(tmp_path, clock=lambda: now) as h:
        renderer = Renderer(h.screen.console, ui_store=h.screen.ui.store, clock=lambda: now)
        renderer.card_sink = h.screen.put_card

        renderer.begin_request()
        renderer.handle(ev.ModelRetry(attempt=1, max_attempts=3, delay_s=5.0, reason="timeout", node="primary"))
        act = h.screen.ui.store.get().activity
        assert act is not None and act.retry_until == pytest.approx(1005.0)

        line_t0 = _plain(h.screen._activity_fragments())
        assert "倒數 5s" in line_t0
        assert "Esc 中斷" in line_t0

        # Advance clock by 2.4s -> ceil(2.6) == 3s
        now += 2.4
        line_t1 = _plain(h.screen._activity_fragments())
        assert "倒數 3s" in line_t1
        assert "Esc 中斷" in line_t1

        # Advance past retry_until -> clamps at 0s
        now += 4.0
        line_t2 = _plain(h.screen._activity_fragments())
        assert "倒數 0s" in line_t2

    # Partial output retention + retry hint on ev.Error
    buf = io.StringIO()
    con = Console(file=buf, width=120, force_terminal=False)
    r = Renderer(con)
    r.begin_request()
    r.handle(ev.TextDelta(text="這是已經收到的半截回覆"))
    r.handle(ev.Error(message="連線逾時（已達重試上限）"))

    rendered = buf.getvalue()
    assert "這是已經收到的半截回覆" in rendered
    assert "✗ 連線逾時（已達重試上限）" in rendered
    assert "· 已保留已收到的內容與輸入草稿，可直接重送或輸入新指示" in rendered
    # Partial text appears before the error and hint (never overwritten/erased)
    assert rendered.index("這是已經收到的半截回覆") < rendered.index("✗ 連線逾時")
    assert rendered.index("✗ 連線逾時") < rendered.index("已保留已收到的內容與輸入草稿")
