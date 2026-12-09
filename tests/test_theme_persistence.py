"""Phase 2 Task 5：/theme 存到使用者設定、啟動時讀回來、切換後全螢幕馬上換色。

- /theme <名稱>、/settings 的 theme 列、/config set theme 都寫到使用者層 ~/.penna/settings.json 的 config.theme；
- 啟動時 PENNA_THEME 優先，其次是存下來的主題，都不認得就是 nebula；
- 互動選單上下移動就即時預覽，Esc 換回原本的主題而且不寫檔；
- 狀態列、輸入框上方的分隔線、提問的提示文字都讀目前的主題；nebula 的顏色和以前寫死的一樣。
"""

from __future__ import annotations

import asyncio
import io
import json
import re

import pytest
from prompt_toolkit.output.color_depth import ColorDepth
from rich.console import Console

from penna.cli.commands import change_config, config_rows, dispatch
from penna.cli.launch import apply_startup_theme
from penna.cli.render import status_line, task_status_bits
from penna.cli.screen import _Question
from penna.cli.theme import THEMES, current_theme, list_themes, set_theme, startup_theme
from penna.context.config import CONFIG_SPECS, THEME_NAMES, penna_home
from penna.context.settings import load_settings

from .helpers.cov_cli_commands import make_app, out
from .helpers.screen import Harness, until
from .helpers.text_field_selection_and_ime import Term

HEX = re.compile(r"^#[0-9a-f]{6}$")


def user_settings() -> dict:
    path = penna_home() / "settings.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


# ---- 調色盤 ----

def test_the_config_choices_match_the_theme_table():
    assert THEME_NAMES == tuple(THEMES)
    assert CONFIG_SPECS["theme"].choices == THEME_NAMES


def test_nebula_keeps_the_colors_that_used_to_be_hard_coded():
    th = THEMES["nebula"]
    assert (th.rule, th.muted, th.info, th.info_alt, th.secondary, th.highlight_fg) == (
        "#334155", "#94a3b8", "#7dd3fc", "#c084fc", "#a5b4fc", "#67e8f9")


def test_every_theme_has_its_own_interface_colors():
    for th in list_themes():
        assert all(HEX.match(c) for c in (th.rule, th.muted, th.info, th.info_alt)), th.name
    assert len({th.rule for th in list_themes()}) == len(THEMES)


# ---- 啟動時的主題 ----

@pytest.mark.parametrize("env,saved,expected", [
    (None, "", "nebula"), (None, "sakura", "sakura"), ("forest", "sakura", "forest"), (" Sunset ", "", "sunset"),
    ("no-such", "sakura", "sakura"), ("no-such", "nope", "nebula"), (None, "nope", "nebula"),
])
def test_startup_prefers_penna_theme_then_the_saved_theme_then_nebula(monkeypatch, env, saved, expected):
    if env is not None:
        monkeypatch.setenv("PENNA_THEME", env)
    assert startup_theme(saved).name == expected == current_theme().name


@pytest.mark.parametrize("content,expected", [
    ('{"config": {"theme": "sakura"}}', "sakura"),
    ('{"config": {"theme": "SAKURA"}}', "sakura"),
    ('{"config": {"theme": 3}}', "nebula"),
    ('{"config": []}', "nebula"),
    ("{ not json", "nebula"),
    (None, "nebula"),
])
def test_launch_reads_the_saved_theme_from_the_user_settings_file(content, expected):
    if content is not None:
        penna_home().mkdir(parents=True, exist_ok=True)
        (penna_home() / "settings.json").write_text(content, encoding="utf-8")
    set_theme("forest")
    apply_startup_theme()
    assert current_theme().name == expected


def test_penna_theme_still_wins_over_the_saved_theme_at_launch(monkeypatch):
    penna_home().mkdir(parents=True, exist_ok=True)
    (penna_home() / "settings.json").write_text('{"config": {"theme": "sakura"}}', encoding="utf-8")
    monkeypatch.setenv("PENNA_THEME", "forest")
    apply_startup_theme()
    assert current_theme().name == "forest"


# ---- /theme 與 /settings 寫到使用者層 ----

class _ScreenSpy:
    def __init__(self) -> None:
        self.status = self.redraws = 0
        self.app = self

    def invalidate_status(self) -> None:
        self.status += 1

    def invalidate(self) -> None:
        self.redraws += 1


class _Layer:
    is_interactive_tty = False

    def __init__(self) -> None:
        self.screen = _ScreenSpy()


@pytest.mark.asyncio
async def test_the_theme_command_saves_to_the_user_settings_and_redraws(tmp_path):
    layer = _Layer()
    app = make_app(tmp_path, input_layer=layer)
    res = await dispatch("/theme sakura", app)
    assert not res.error and current_theme().name == "sakura"
    assert user_settings()["config"]["theme"] == "sakura"
    assert not (tmp_path / ".penna" / "settings.local.json").exists()           # 不寫到專案
    assert layer.screen.status >= 1 and layer.screen.redraws >= 1
    assert "已切換 TUI 主題為 sakura" in out(app) and "user" in out(app)
    assert load_settings(tmp_path).config_scopes["theme"] == "user"


@pytest.mark.asyncio
async def test_an_unknown_theme_writes_nothing(tmp_path):
    app = make_app(tmp_path)
    res = await dispatch("/theme no-such", app)
    assert res.error and current_theme().name == "nebula" and "theme" not in user_settings().get("config", {})


def test_the_settings_row_for_theme_is_a_choice_and_changing_it_applies_and_saves_to_user(tmp_path):
    layer = _Layer()
    app = make_app(tmp_path, input_layer=layer)
    row = next(r for r in config_rows(app) if r.key == "theme")
    assert row.kind == "choice" and row.choices == THEME_NAMES and row.current == "nebula"
    ch = change_config(app, "theme", "forest", "local", "settings_panel")        # 面板傳 local 也一樣寫到 user
    assert ch.changed and not ch.error and current_theme().name == "forest"
    assert user_settings()["config"]["theme"] == "forest"
    assert layer.screen.status >= 1
    assert next(r for r in config_rows(app) if r.key == "theme").current == "forest"


@pytest.mark.asyncio
async def test_config_set_and_reset_theme_use_the_user_layer(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/config set theme sunset", app)
    assert current_theme().name == "sunset" and user_settings()["config"]["theme"] == "sunset"
    await dispatch("/config reset theme", app)
    assert user_settings()["config"]["theme"] is None and current_theme().name == "nebula"    # User 檔保持完整：theme 留著，值回到預設


# ---- 互動選單：即時預覽，Esc 還原 ----

class _PreviewLayer:
    """模擬使用者在選單上下移動：依序把 moves 裡的選項交給 on_highlight，最後回傳 answer（或丟 EOFError＝Esc）。"""
    is_interactive_tty = True

    def __init__(self, moves: list[str], answer) -> None:
        self.moves, self.answer, self.seen = moves, answer, []
        self.screen = _ScreenSpy()

    async def ask_choice(self, prompt, choices, *, default=None, allow_free_text=False, on_highlight=None):
        by_name = {c.key: c for c in choices}
        for name in self.moves:
            on_highlight(by_name[name])
            self.seen.append(current_theme().name)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


@pytest.mark.asyncio
async def test_the_picker_previews_each_highlighted_theme_and_escape_restores_the_original(tmp_path):
    layer = _PreviewLayer(["sunset", "forest"], EOFError())
    app = make_app(tmp_path, input_layer=layer)
    await dispatch("/theme", app)
    assert layer.seen == ["sunset", "forest"] and layer.screen.status >= 3
    assert current_theme().name == "nebula" and "theme" not in user_settings().get("config", {})


@pytest.mark.asyncio
async def test_the_picker_saves_the_chosen_theme(tmp_path):
    layer = _PreviewLayer(["sunset", "sakura"], "sakura")
    app = make_app(tmp_path, input_layer=layer)
    await dispatch("/theme", app)
    assert current_theme().name == "sakura" and user_settings()["config"]["theme"] == "sakura"


def test_the_full_screen_question_calls_on_highlight_only_for_real_choices():
    from penna.cli.input_layer import Choice

    seen = []
    q = _Question(prompt="p", choices=[Choice("a", "A"), Choice("b", "B")], index=1, on_highlight=seen.append)
    q.highlight()
    q.free_mode = True
    q.highlight()
    assert [c.key for c in seen] == ["b"]


# ---- 畫面的顏色 ----

def _styles(text) -> set[str]:
    return {str(span.style) for span in text.spans}


def test_the_status_line_and_task_bits_follow_the_theme():
    console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", width=200)
    usage = {"prompt_tokens": 1200, "completion_tokens": 300, "turns": 2}

    class Task:
        id, status, subject, owner = "1", "in_progress", "寫測試", "lead"

    for name in THEME_NAMES:
        th = set_theme(name)
        line = status_line(console, task_bits=task_status_bits(console, [Task()]), usage=usage, ctx_tokens=1000,
                           window=32000)
        styles = _styles(line)
        assert {th.info, th.info_alt, th.secondary, th.muted, th.highlight_fg} <= styles, name
        assert f"bold {th.info_alt}" in styles


@pytest.mark.asyncio
async def test_the_question_prompt_follows_the_theme(tmp_path):
    from penna.cli.input_layer import Choice

    async with Harness(tmp_path) as h:
        set_theme("sakura")
        task = asyncio.create_task(h.router.ask_text("名稱？", default="x"))
        await until(lambda: h.screen.question is not None)
        th = current_theme()
        assert h.screen._prompt_fragments() == [(f"bold fg:{th.info}", "名稱？ "), (f"fg:{th.muted}", "[x] ")]
        h.keys("\r")
        await asyncio.wait_for(task, 5)
        task = asyncio.create_task(h.router.ask_choice("選？", [Choice("a", "A")], allow_free_text=True))
        await until(lambda: h.screen.question is not None)
        assert h.screen._prompt_fragments() == [(f"fg:{th.secondary}", "選擇 › ")]
        h.keys("\t")
        await until(lambda: h.screen.question.free_mode)
        assert h.screen._prompt_fragments() == [(f"bold fg:{th.highlight_fg}", "輸入：")]
        h.keys("\x1b")
        await until(lambda: not h.screen.question.free_mode)
        await asyncio.sleep(0.1)
        h.keys("\x1b")
        with pytest.raises(EOFError):
            await asyncio.wait_for(task, 5)


# ---- 真的終端機：切換之後分隔線馬上換色（Vt100 輸出 + pyte）----

@pytest.fixture
def plain_vt(monkeypatch):
    monkeypatch.setenv("PENNA_KITTY_KEYS", "0")
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")
    term = Term()
    term.output.default_color_depth = ColorDepth.DEPTH_24_BIT          # 預設 256 色會把 #334155 近似成 #444444
    return term


def _rule_color(term: Term) -> str | None:
    term.cursor()
    for y in range(term.screen.lines - 1, -1, -1):
        row = term.screen.buffer[y]
        if all(row[x].data == "─" for x in range(0, 10)):
            return "#" + row[0].fg
    return None


class _ScreenLayer:
    is_interactive_tty = True

    def __init__(self, router) -> None:
        self.screen = router.screen
        self.ask_choice = router.ask_choice


@pytest.mark.asyncio
async def test_switching_the_theme_recolors_the_rule_on_a_real_terminal_at_once(tmp_path, plain_vt):
    term = plain_vt
    async with Harness(tmp_path, output=term.output) as h:
        app = make_app(tmp_path, input_layer=_ScreenLayer(h.router))
        await term.stable()
        assert _rule_color(term) == THEMES["nebula"].rule
        res = await dispatch("/theme forest", app)
        assert not res.error
        await term.stable()
        assert _rule_color(term) == THEMES["forest"].rule

        # 互動選單：往下移一格就預覽 sunset；Esc 換回 forest，設定檔也還是 forest
        picker = asyncio.create_task(dispatch("/theme", app))
        await until(lambda: h.screen.question is not None)
        h.keys("\x1b[A")                                    # forest 的上一個是 sunset
        await until(lambda: current_theme().name == "sunset")
        await term.stable()
        assert _rule_color(term) == THEMES["sunset"].rule
        await asyncio.sleep(0.2)
        h.keys("\x1b")
        await asyncio.wait_for(picker, 5)
        await term.stable()
        assert current_theme().name == "forest" and _rule_color(term) == THEMES["forest"].rule
        assert user_settings()["config"]["theme"] == "forest"


def test_penna_theme_goes_through_the_one_resolver():
    from penna.config.sources import SourceInputs, DotenvFile
    from penna.context.config import resolve_config_settings

    layers = {"user": {"theme": "sakura"}}
    r = resolve_config_settings(SourceInputs(real_env={"PENNA_THEME": " Forest "}), layers)["theme"]
    assert (r.value, r.source, r.name) == ("forest", "env", "PENNA_THEME")
    assert [c.source for c in r.shadowed] == ["user"]
    dot = DotenvFile("user_env", "/h/.penna/.env", {"PENNA_THEME": "sunset"})
    assert resolve_config_settings(SourceInputs(dotenv=(dot,)), layers)["theme"].value == "sakura"     # User JSON beats ~/.penna/.env
    bad = resolve_config_settings(SourceInputs(real_env={"PENNA_THEME": "no-such"}), layers)["theme"]
    assert bad.value == "sakura" and bad.rejected
