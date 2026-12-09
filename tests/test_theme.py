"""配色主題：PENNA_THEME 決定啟動時的主題，/theme 在執行期間切換，畫面各處都讀目前的主題。

- 新的直譯器依 PENNA_THEME 選主題（大小寫、前後空白不計；不認得的名稱退回 nebula）；
- set_theme 換掉主題，不認得的名稱丟 KeyError 且不動目前的主題；
- /theme 列出主題並標出目前的，/theme <名稱> 切換，不認得的名稱印出可用主題並回報錯誤；
- 切換之後歡迎框的邊框、全螢幕的提示符號與提示列、工具卡片的標題都換成新主題的顏色；
- theme.py 只用標準函式庫：全螢幕的第一幀之前就要讀它（tests/test_screen_startup.py 檢查整條啟動路徑）。
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli import banner
from penna.cli.commands import dispatch
from penna.cli.render import card_text
from penna.cli.screen import FullScreen
from penna.cli.theme import current_theme, list_themes, set_theme
from penna.cli.tui_state import ToolCard

from .helpers.cov_cli_commands import make_app, out, reset_out

HEX = re.compile(r"^#[0-9a-f]{6}$")


def theme_of_a_new_process(env_value: str | None) -> str:
    env = {k: v for k, v in os.environ.items() if k != "PENNA_THEME"}
    if env_value is not None:
        env["PENNA_THEME"] = env_value
    code = "from penna.cli.theme import current_theme; print(current_theme().name)"
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.mark.parametrize("value, expected", [
    (None, "nebula"), ("", "nebula"), ("sakura", "sakura"), ("  Forest ", "forest"), ("no-such-theme", "nebula"),
])
def test_penna_theme_picks_the_theme_a_new_process_starts_with(value, expected):
    assert theme_of_a_new_process(value) == expected


def test_set_theme_switches_the_accent_and_ignores_case_and_spaces():
    before = current_theme().accent
    th = set_theme("  Sakura ")
    assert th is current_theme() and th.name == "sakura"
    assert th.accent == "#f472b6" != before


def test_an_unknown_theme_is_rejected_and_the_current_one_stays():
    set_theme("forest")
    with pytest.raises(KeyError):
        set_theme("no-such-theme")
    assert current_theme().name == "forest"


def test_every_theme_is_a_complete_palette():
    """Rich 與 prompt_toolkit 都吃 #rrggbb；漸層停靠點要從 0 排到 1，羽毛筆才取得到每個位置的顏色。"""
    names = [th.name for th in list_themes()]
    assert names[0] == "nebula" and len(set(names)) == len(names) >= 4
    for th in list_themes():
        colors = (th.accent, th.highlight_fg, th.highlight_bg, th.secondary, th.thinking_star, th.echo_bar,
                  *th.brand_colors)
        assert all(HEX.match(c) for c in colors), th.name
        assert len(th.brand_colors) >= 2, th.name
        for stops in (th.vane_stops, th.highlight_stops, th.shadow_stops, th.rachis_stops):
            positions = [p for p, _ in stops]
            assert positions[0] == 0.0 and positions[-1] == 1.0 and positions == sorted(positions), th.name
            assert all(len(rgb) == 3 and all(0 <= channel <= 255 for channel in rgb) for _, rgb in stops), th.name


@pytest.mark.asyncio
async def test_the_theme_command_lists_the_themes_and_marks_the_current_one(tmp_path):
    app = make_app(tmp_path)
    res = await dispatch("/theme", app)
    text = out(app)
    assert not res.error
    assert f"目前主題：{current_theme().name}" in text
    assert all(th.name in text for th in list_themes())
    reset_out(app)
    await dispatch("/help", app)
    assert "/theme" in out(app)


@pytest.mark.asyncio
async def test_the_theme_command_switches_and_later_screens_use_the_new_accent(tmp_path):
    app = make_app(tmp_path)
    res = await dispatch("/theme sunset", app)
    assert not res.error and current_theme().name == "sunset"
    assert "已切換 TUI 主題為 sunset" in out(app)
    panel = banner.welcome(encoding="utf-8", version="1", model="m", base_url="http://x",
                           context_tokens=1000, workdir="w", mode="default", session_id="s")
    assert panel.border_style == "#fb923c"


@pytest.mark.asyncio
async def test_the_theme_command_rejects_an_unknown_name_and_keeps_the_current_theme(tmp_path):
    app = make_app(tmp_path)
    before = current_theme().name
    res = await dispatch("/theme no-such-theme", app)
    text = out(app)
    assert res.error and current_theme().name == before
    assert "未知主題：no-such-theme" in text and all(th.name in text for th in list_themes())


def test_the_screen_prompt_and_hint_row_follow_the_theme():
    with create_pipe_input() as inp:
        screen = FullScreen(input=inp, output=DummyOutput(), mouse=False)
        set_theme("forest")
        assert screen._prompt_fragments() == [("bold fg:#34d399", "> ")]
        styles = {style for style, text in screen._hint_fragments() if text in ("Enter", "Ctrl-D")}
        assert styles == {"fg:#6ee7b7"}
        set_theme("sakura")
        assert screen._prompt_fragments() == [("bold fg:#f472b6", "> ")]


def test_a_permission_mode_keeps_the_prompt_clean_whatever_the_theme():
    with create_pipe_input() as inp:
        screen = FullScreen(input=inp, output=DummyOutput(), mouse=False)
        screen.mode_fn = lambda: "plan"
        set_theme("forest")
        # 模式只在底端狀態列顯示，輸入框旁不再畫出 [plan] 標籤
        assert screen._prompt_fragments() == [("bold fg:#34d399", "> ")]


def test_a_tool_card_header_is_colored_by_the_kind_of_tool_and_the_dot_by_its_state():
    console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", width=80)
    head = card_text(console, ToolCard("t1", "Edit", "lead", "a.py", state="success"), False)
    styles = [str(span.style) for span in head.spans[:2]]
    assert styles == ["green", "bold #d8b4fe"]                   # ⏺ 是狀態色（成功綠），名稱是寫入類工具的紫
    read = card_text(console, ToolCard("t2", "Read", "lead", "a.py", state="running"), False)
    assert [str(span.style) for span in read.spans[:2]] == ["yellow", "bold #7dd3fc"]


def test_the_theme_module_imports_nothing_heavy():
    code = ("import sys; import penna.cli.theme; "
            "print(sorted(n for n in ('rich', 'prompt_toolkit', 'httpx', 'penna.runtime', 'penna.cli.render') "
            "if n in sys.modules))")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]"


@pytest.mark.asyncio
async def test_the_theme_command_offers_a_keyboard_picker_and_escape_keeps_the_theme(tmp_path):
    from .helpers.input_layer import FakeInputLayer, make_app as make_tty_app

    fake = FakeInputLayer(choices=["forest", EOFError()])
    app, _buf = make_tty_app(tmp_path, input_layer=fake)
    start = current_theme().name
    res = await dispatch("/theme", app)
    prompt, choices, default, _free = fake.choice_calls[0]
    assert [c.key for c in choices] == [th.name for th in list_themes()] and default == start
    assert not res.error and current_theme().name == "forest"
    await dispatch("/theme", app)                                   # Esc：不換主題
    assert current_theme().name == "forest"
