"""Settings 頁（/settings、/config、/status、/usage、/stats）與 /context 格子圖的行為測試。"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.cli.input_layer import InputRouter
from penna.cli.keymap import ESC_TIMEOUT_S
from penna.cli.panel import TABS, ConfigRow, SettingsPanel
from penna.cli.render import Renderer
from penna.cli.views import collect_stats, stats_view
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.context.settings import settings_path_for_scope
from penna.context.session import sessions_dir
from penna.task.store import TaskStore

from .fake import FakeModel
from .agent_factory import make_agent, scoped_engine


def make_app(tmp_path: Path, input_layer=None) -> App:
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, FakeModel(), mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    console = Console(force_terminal=False, width=160, file=io.StringIO())
    cfg = Config(base_url="http://127.0.0.1:8080/v1", api_key="local", model="", temperature=0.0, mode="default",
                 workdir=tmp_path, context_tokens=100_000, max_turns=20, max_concurrent_model_calls=2)
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg, input_layer=input_layer)


def text(frags) -> str:
    return "".join(t for _, t in frags)


KEYS = {"up", "down", "left", "right", "tab", "s-tab", "pageup", "pagedown", "home", "end", "enter", "escape",
        "backspace", "c-c", "c-d", "c-u"}


def press(panel: SettingsPanel, *items: str) -> None:
    """按鍵名稱走 handle()，其他字串當成打字或貼上走 insert()（和真的按鍵綁定一樣）。
    編輯中的刪字（backspace、c-u）在真的介面是欄位 Buffer 的內建綁定；這裡沒有 Application，直接呼叫同樣的 Buffer 方法。"""
    for item in items:
        if panel.editing and item in ("backspace", "c-u"):
            field = panel.field
            field.delete_before_cursor(1 if item == "backspace" else len(field.document.current_line_before_cursor))
        elif item in KEYS:
            panel.handle(item)
        else:
            panel.insert(item)


class PanelLayer:
    """假的互動輸入層：開啟 Settings 頁後依序按下 keys，記下每一步的畫面。"""
    is_interactive_tty = True

    def __init__(self, keys: list[str]) -> None:
        self.keys = keys
        self.opened: list[str] = []
        self.screens: list[str] = []
        self.panel: SettingsPanel | None = None

    async def open_panel(self, panel: SettingsPanel) -> bool:
        self.panel = panel
        self.opened.append(panel.tab)
        self.screens.append(text(panel.render(100, 30)))
        for k in self.keys:
            press(panel, k)
            self.screens.append(text(panel.render(100, 30)))
        return True


def row(key: str, kind: str, current, choices=()) -> ConfigRow:
    return ConfigRow(key=key, shown=str(current), raw=str(current), kind=kind, choices=choices, current=current)


def make_panel(tab="Config", rows=None):
    calls = []
    rows = rows or [row("repetition_guard", "bool", True), row("profile", "choice", "coding", ("coding", "office")),
                    row("model", "text", "a")]

    def on_set(key, value):
        calls.append((key, value))
        return True, f"{key} 已更新"

    views = {t: (lambda width, t=t: [[("", f"{t} 內容")]]) for t in TABS}
    return SettingsPanel(tab=tab, views=views, rows=lambda: rows, on_set=on_set), calls


# ---- 面板本身 ----

def test_tab_bar_lists_all_five_tabs_and_arrows_wrap_around():
    panel, _ = make_panel(tab="Status")
    screen = text(panel.render(100, 20))
    assert all(t in screen for t in ("Settings", "Status", "Config", "Usage", "Stats", "Constants", "常數"))
    assert "Status 內容" in screen
    panel.handle("left")
    assert panel.tab == "Constants"
    panel.handle("right")
    panel.handle("tab")
    assert panel.tab == "Config"


def test_enter_toggles_bool_picks_choice_and_edits_text():
    panel, calls = make_panel()
    press(panel, "enter")                       # repetition_guard：True → False
    press(panel, "down", " ", "right", "enter")  # profile：開選擇器 → office → 確定
    press(panel, "down", "enter")               # model：進入編輯，預填目前值
    assert panel.editing and panel.field.text == "a"
    press(panel, "backspace", "qwen", "-", "3", "right", "q")   # 編輯中 q 是字元不是關閉（游標已在最後，→ 不動）
    assert "qwen-3q" in text(panel.render(100, 20)) and not panel.closed
    press(panel, "enter")
    assert calls == [("repetition_guard", False), ("profile", "office"), ("model", "qwen-3q")]
    assert "model 已更新" in text(panel.render(100, 20))


def test_choice_picker_writes_nothing_until_enter():
    modes = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
    panel, calls = make_panel(rows=[row("permission_mode", "choice", "plan", modes)])
    press(panel, "enter", "right", "right", "right")      # 經過 bypassPermissions、dontAsk 到 auto
    assert calls == [] and "auto" in text(panel.render(120, 20))
    press(panel, "escape")
    assert calls == [] and panel.picking is None and not panel.closed
    press(panel, "enter", "left", "left", "enter")        # plan → acceptEdits → default
    assert calls == [("permission_mode", "default")]


def test_pasted_text_that_looks_like_a_key_name_is_just_text():
    panel, calls = make_panel()
    press(panel, "down", "down", "enter", "c-u")
    for pasted in ("end", "home", "q", "enter", "escape"):
        panel.insert(pasted)
    assert panel.field.text == "endhomeqenterescape" and calls == [] and not panel.closed
    panel.insert("ab\ncd", pasted=True)                               # 貼上的換行變空白，不會送出
    assert panel.field.text.endswith("ab cd") and calls == []


def test_empty_secret_submit_keeps_the_old_key():
    secret = ConfigRow(key="api_key", shown="sk-...1234", raw="", kind="text", current="sk-abc1234", secret=True)
    panel, calls = make_panel(rows=[secret])
    press(panel, "enter", "enter")
    assert calls == [] and "沒有修改" in text(panel.render(100, 20))


def test_ctrl_d_closes_the_page_instead_of_ending_the_session():
    panel, _ = make_panel()
    press(panel, "c-d")
    assert panel.closed


def test_escape_cancels_edit_first_then_closes():
    panel, calls = make_panel()
    press(panel, "down", "down", "enter", "x", "escape")
    assert not panel.editing and not panel.closed and calls == []
    press(panel, "escape")
    assert panel.closed


def test_escape_restores_the_original_value_and_editing_starts_again_from_it():
    panel, calls = make_panel()
    press(panel, "down", "down", "enter", "c-u", "xyz")
    assert panel.field.text == "xyz"
    press(panel, "escape")
    assert not panel.editing and panel.field.text == "a" and calls == []       # 欄位回到原值，設定沒有動過
    assert "model" in text(panel.render(100, 20)) and "xyz" not in text(panel.render(100, 20))
    press(panel, "enter")
    assert panel.editing and panel.field.text == "a" and panel.field.cursor_position == 1   # 再進入：預填原值，游標在最後
    press(panel, "enter")
    assert calls == [("model", "a")]


def test_the_cursor_is_drawn_where_the_buffer_cursor_is():
    panel, _ = make_panel()
    press(panel, "down", "down", "enter", "bcd")
    panel.field.cursor_position = 2                                            # a b|c d
    frags = [(style, t) for style, t in panel.render(100, 20) if style in ("underline", "reverse") and t.strip()]
    assert frags == [("underline", "ab"), ("reverse", "c"), ("underline", "d")]


@pytest.mark.parametrize("content,cursor,width,expected", [
    ("abc", 3, 10, ("abc", " ", "")),                       # 游標在最後：一個空白當游標
    ("abc", 1, 10, ("a", "b", "c")),
    ("中文abc", 2, 10, ("中文", "a", "bc")),
    ("abcdefghij", 10, 5, ("ghij", " ", "")),               # 太長：游標一定看得到
    ("abcdefghij", 0, 5, ("", "a", "bcde")),                # 左邊到開頭，空間還給右邊
    ("abcdefghij", 5, 6, ("cde", "f", "gh")),
    ("中文中文中文", 6, 7, ("文中文", " ", "")),            # 全形字算兩格
], ids=["end", "middle", "cjk", "long-end", "long-start", "long-middle", "cjk-long"])
def test_cursor_view_keeps_the_cursor_inside_the_width(content, cursor, width, expected):
    from penna.cli.panel import cursor_view

    before, at, after = cursor_view(content, cursor, width)
    assert (before, at, after) == expected
    from prompt_toolkit.utils import get_cwidth
    assert get_cwidth(before) + get_cwidth(at) + get_cwidth(after) <= width


def test_cursor_scrolls_long_config_list_and_shows_description():
    rows = [row(f"k{i}", "text", i) for i in range(40)]
    panel, _ = make_panel(rows=rows)
    for _ in range(30):
        panel.handle("down")
    screen = text(panel.render(100, 20))
    assert "❯ k30" in screen and "k0 " not in screen


# ---- 指令：五個指令開同一頁的不同分頁 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("line,tab", [("/settings", "Config"), ("/config", "Config"), ("/status", "Status"),
                                      ("/usage", "Usage"), ("/tokens", "Usage"), ("/stats", "Stats")])
async def test_commands_open_the_matching_tab(tmp_path, line, tab):
    layer = PanelLayer(["escape"])
    app = make_app(tmp_path, input_layer=layer)
    await dispatch(line, app)
    assert layer.opened == [tab]
    assert app.console.file.getvalue() == ""      # 有設定頁時不再把表格印進對話紀錄


@pytest.mark.asyncio
async def test_config_tab_change_applies_live_and_writes_user_settings(tmp_path):
    app = make_app(tmp_path)
    from penna.context.config import CONFIG_SPECS

    rows = list(CONFIG_SPECS)
    layer = PanelLayer(["home"] + ["down"] * rows.index("repetition_guard") + ["enter", "home"]
                       + ["down"] * rows.index("temperature") + ["enter", "backspace", "backspace", "backspace",
                                                                  "0.7", "enter", "escape"])
    app.input_layer = layer
    await dispatch("/config", app)
    assert app.cfg.repetition_guard is False
    assert app.cfg.temperature == 0.7
    saved = json.loads(settings_path_for_scope("user", tmp_path).read_text(encoding="utf-8"))
    assert saved["config"]["repetition_guard"] is False and saved["config"]["temperature"] == 0.7
    assert not settings_path_for_scope("local", tmp_path).exists()               # Q2: the panel writes User, not the project file
    assert "已修改設定（user）" in app.console.file.getvalue()
    assert any("repetition_guard" in s and "false" in s for s in layer.screens)


@pytest.mark.asyncio
async def test_invalid_value_shows_error_and_changes_nothing(tmp_path):
    from penna.context.config import CONFIG_SPECS

    keys = ["down"] * list(CONFIG_SPECS).index("max_turns") + ["enter", "c-u", "0", "enter", "escape"]
    layer = PanelLayer(keys)
    app = make_app(tmp_path, input_layer=layer)
    before = app.agent.config.max_turns
    await dispatch("/config", app)
    assert app.agent.config.max_turns == before
    assert any("不可小於" in s for s in layer.screens)
    assert not settings_path_for_scope("local", tmp_path).exists()


@pytest.mark.asyncio
async def test_subcommands_still_work_without_the_page(tmp_path):
    layer = PanelLayer(["escape"])
    app = make_app(tmp_path, input_layer=layer)
    await dispatch("/config set temperature 0.3", app)
    assert layer.opened == [] and app.cfg.temperature == 0.3


@pytest.mark.asyncio
async def test_status_tab_renders_the_same_content_as_the_command(tmp_path):
    layer = PanelLayer(["escape"])
    await dispatch("/status", make_app(tmp_path, input_layer=layer))
    assert "權限模式" in layer.screens[0] and "AGENT_CONTEXT_TOKENS" in layer.screens[0]


# ---- Stats ----

def _done(agent="lead", p=100, c=10, turns=1):
    return {"kind": "event", "event": {"type": "done", "agent": agent, "final_text": "", "stop_reason": "end_turn",
                                       "turns": turns, "usage": {"prompt_tokens": p, "completion_tokens": c},
                                       "duration_s": 2.0}}


def _call(name):
    return {"kind": "message", "message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": "x", "type": "function", "function": {"name": name, "arguments": "{}"}}]}}


def test_collect_stats_counts_lead_requests_and_all_tokens(tmp_path):
    d = sessions_dir(tmp_path)
    d.mkdir(parents=True)
    main = [_call("Bash"), _done(), _call("Read"), _call("Read"), _done("worker", 50, 5), _done(turns=3)]
    (d / "20261201-100000-aaaaaa.jsonl").write_text("\n".join(json.dumps(x) for x in main) + "\n{broken",
                                                     encoding="utf-8")
    (d / "20261201-100000-aaaaaa.worker.jsonl").write_text(json.dumps(_done(p=999)), encoding="utf-8")
    st = collect_stats(tmp_path)
    assert st.sessions == 1 and st.requests == 2 and st.turns == 4
    assert st.prompt_tokens == 250 and st.completion_tokens == 25
    assert st.tools == {"Read": 2, "Bash": 1} and st.days == {"2026-12-01": 2}


def test_collect_stats_counts_a_request_whose_text_holds_a_unicode_line_separator(tmp_path):
    d = sessions_dir(tmp_path)
    d.mkdir(parents=True)
    finished = _done()
    finished["event"]["final_text"] = "before after"
    (d / "20261201-100000-aaaaaa.jsonl").write_text(json.dumps(finished, ensure_ascii=False) + "\n", encoding="utf-8")
    assert collect_stats(tmp_path).requests == 1


def test_stats_view_shows_overview_and_streak(tmp_path):
    d = sessions_dir(tmp_path)
    d.mkdir(parents=True)
    for day in ("20261202", "20261203"):
        (d / f"{day}-090000-abcdef.jsonl").write_text(json.dumps(_done()), encoding="utf-8")
    app = make_app(tmp_path)
    for r in stats_view(app, app.console, today=dt.date(2026, 12, 3)):
        app.console.print(r)
    o = app.console.file.getvalue()
    assert "2 個 · 2 天有活動 · 連續 2 天" in o and "每日請求" in o and "Bash" not in o


# ---- /context 格子圖 ----

@pytest.mark.asyncio
async def test_context_grid_has_100_cells_and_a_legend(tmp_path):
    from penna.cli.views import fmt_share, fmt_tokens
    from penna.context.compact import compute_compaction_thresholds
    from penna.context.config import compaction_for

    window = 200_000
    _, summarize_at = compute_compaction_thresholds(window)   # 摘要門檻低於視窗，才有自動摘要保留區
    reserve = window - summarize_at
    reserve_cells = round(reserve * 100 / window)
    app = make_app(tmp_path)
    app.cfg.context_tokens = window
    app.agent.reconfigure(compaction=compaction_for(app.cfg))
    app.agent.scope.session.append({"role": "user", "content": "你好" * 500})
    await dispatch("/context", app)
    o = app.console.file.getvalue()
    lines = o.splitlines()
    assert lines[0] == "依類別估計的 token 用量"             # 和 Claude Code 一樣，標題下面直接是格子
    grid = [ln[:20] for ln in lines[1:11]]                  # 10 列，每列 10 格（符號加空白）
    cells = "".join(g.replace(" ", "") for g in grid)
    assert len(cells) == 100 and set(cells) <= set("⛁⛶⛝")
    assert 0 < reserve_cells < 100
    assert cells.startswith("⛁") and cells.endswith("⛝" * reserve_cells)   # 用掉的在前，保留區在最後
    assert not cells.endswith("⛝" * (reserve_cells + 1))
    legend = [ln[21:] for ln in lines[1:11]]
    assert legend[0].startswith("⛁ 系統提示: ") and legend[0].endswith("%)")
    assert any(x.startswith("⛶ 剩餘空間: ") for x in legend)
    assert any(x == f"⛝ 自動摘要保留區: {fmt_tokens(reserve)} ({fmt_share(reserve, window)})" for x in legend)


def test_token_and_share_format_match_claude_code():
    from penna.cli.views import fmt_share, fmt_tokens

    assert [fmt_tokens(n) for n in (505, 2900, 20000, 316_600)] == ["505", "2.9k", "20k", "316.6k"]
    assert [fmt_share(n, 400_000) for n in (2900, 1800, 3900, 20000, 316_600)] == ["0.7%", "0.5%", "1%", "5%", "79%"]


@pytest.mark.asyncio
async def test_context_does_not_count_deferred_tools_that_are_not_sent(tmp_path):
    from penna.cli.views import context_parts
    from penna.tools.base import Tool

    app = make_app(tmp_path)
    before = {p.label: p.tokens for p in context_parts(app.agent)}
    app.agent.scope.tools.add(Tool(name="BigDeferred", description="x", parameters={
        "type": "object", "properties": {"a": {"type": "string", "description": "很長的說明 " * 2000}}},
        run=lambda args, ctx: "", defer=True))
    after = {p.label: p.tokens for p in context_parts(app.agent)}
    assert after["系統工具"] - before["系統工具"] < 50     # 只多了目錄裡的一個名字，schema 本身沒送


# ---- 全螢幕模式 ----

@pytest.mark.asyncio
async def test_fullscreen_page_takes_arrow_keys_and_closes_on_escape(tmp_path):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.screen import FullScreen

    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0)
        router = InputRouter(None, workdir=tmp_path)
        router.attach_screen(screen)
        router.start()
        task = asyncio.create_task(screen.run())
        try:
            while not screen.app.is_running:
                await asyncio.sleep(0.01)
            panel, _ = make_panel(tab="Status")
            opened = asyncio.create_task(router.open_panel(panel))
            while screen.panel is None:
                await asyncio.sleep(0.01)
            inp.send_text("\x1b[C")                     # →
            for _ in range(200):
                if panel.tab == "Config":
                    break
                await asyncio.sleep(0.01)
            assert panel.tab == "Config" and screen.input_area.text == ""
            inp.send_text("\x1b")
            assert await asyncio.wait_for(opened, 5) is True
            assert screen.panel is None
        finally:
            screen.close()
            await task


@pytest.mark.asyncio
async def test_fullscreen_page_edits_a_text_field_with_cursor_keys_and_never_touches_the_draft(tmp_path):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.screen import FullScreen

    async def until(predicate, what):
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"逾時：{what}")

    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0)
        router = InputRouter(None, workdir=tmp_path)
        router.attach_screen(screen)
        router.start()
        task = asyncio.create_task(screen.run())
        try:
            await until(lambda: screen.app.is_running, "全螢幕啟動")
            screen.input_area.buffer.insert_text("草稿")
            panel, calls = make_panel(tab="Config")
            opened = asyncio.create_task(router.open_panel(panel))
            await until(lambda: screen.panel is not None, "Settings 頁打開")
            inp.send_text("xyz" + "\x1b[B\x1b[B" + "\r")       # 不在編輯時打字：不會落進草稿；↓↓ Enter：編輯 model（預填 a）
            await until(lambda: panel.editing, "進入編輯")
            inp.send_text("b" + "\x1b[1;5D" + "c" + "\x1b[99;5~")   # b、Ctrl+←、c，再來一個未知序列
            await until(lambda: panel.field.text == "cab", f"欄位是 cab：{panel.field.text!r}")
            assert panel.editing and screen.input_area.text == "草稿"
            inp.send_text("\x1a")                               # Ctrl+Z：復原最後打的 c
            await until(lambda: panel.field.text == "ab", "Ctrl+Z 復原")
            inp.send_text("\x1b[H" + "\x1b[3~" + "\r")          # Home、Delete（刪掉 a）、Enter 確定
            await until(lambda: calls, "確定後寫入設定")
            assert calls == [("model", "b")] and not panel.editing
            inp.send_text("\x1b")                               # 不在編輯時的 Esc 關閉頁面
            assert await asyncio.wait_for(opened, 5) is True
            assert screen.panel is None and screen.input_area.text == "草稿"
            assert screen.app.layout.current_window is screen.input_area.window     # 焦點還給輸入框
            assert screen.app.timeoutlen == ESC_TIMEOUT_S                            # 主畫面本來就是短的等待時間
        finally:
            screen.close()
            await task


# ---- 一般 TTY 模式：面板跑在提示的 worker 執行緒，設定變更回到事件迴圈執行緒 ----

@pytest.mark.asyncio
async def test_inline_tty_page_runs_and_applies_changes_on_the_loop_thread(tmp_path):
    import threading

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as inp:
        class Router(InputRouter):
            is_interactive_tty = True

            def _tty_panel_sync(self, panel):
                with create_app_session(input=inp, output=DummyOutput()):
                    return super()._tty_panel_sync(panel)

        router = Router(None, workdir=tmp_path)
        router._loop, router._started = asyncio.get_running_loop(), True
        router._tty_session = object()                    # 不建真的 PromptSession（它要真的主控台）
        panel, calls = make_panel(tab="Status")
        threads = []
        inner = panel.on_set
        panel.on_set = lambda k, v: (threads.append(threading.get_ident()), inner(k, v))[1]
        opened = asyncio.create_task(router.open_panel(panel))
        await asyncio.sleep(0.2)
        inp.send_text("\x1b[C")                            # →
        for _ in range(300):
            if panel.tab == "Config":
                break
            await asyncio.sleep(0.01)
        inp.send_text("\r")                                # repetition_guard 切換
        for _ in range(300):
            if calls:
                break
            await asyncio.sleep(0.01)
        inp.send_text("\x1b")
        assert await asyncio.wait_for(opened, 5) is True
    assert panel.tab == "Config" and calls == [("repetition_guard", False)]
    assert threads == [threading.get_ident()]


def test_paste_outside_editing_is_ignored_but_typed_q_closes():
    panel, calls = make_panel()
    panel.insert("q", pasted=True)
    panel.insert(" ", pasted=True)
    assert not panel.closed and calls == []
    panel.insert("q")
    assert panel.closed
