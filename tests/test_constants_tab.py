"""Slice 5（Q13）：Settings 頁的第五個分頁 Constants（常數）。每個 Operational Constant 一列，依子系統分組；
`/` 依名稱與說明篩選；`s` 換寫入範圍；改值驗證上下限、寫進該範圍的 constants 區塊、立刻套用（Restart-Bound 除外）、
被較高來源蓋過時說出誰生效。假模型，不連網。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from penna.cli.commands import (change_constant, constant_resolutions, constant_rows, fmt_constant, open_settings)
from penna.cli.panel import ConstantRow, SettingsPanel, _cwidth
from penna.config.defaults import CONSTANTS, GROUPS, constant, set_constant_overrides
from penna.context.settings import (load_settings, local_settings_path, reset_constant, save_constant,
                                    settings_path_for_scope)
from penna.context.user_file import read_baseline, sync_user_file

from .helpers.settings_panel import PanelLayer, make_app, press, text

NORMAL = "READ_MAX_OUTPUT"                 # 即時生效，預設 30,000，範圍 1,000 ~ 10,000,000
RESTART = "MAX_PARALLEL_TOOLS"             # Restart-Bound，預設 8，範圍 1 ~ 256
FLOAT = "COMPACT_SOFT_RATIO"               # 浮點，Restart-Bound


@pytest.fixture(autouse=True)
def _no_overrides():
    set_constant_overrides({})
    yield
    set_constant_overrides({})


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def user_file(tmp_path: Path) -> Path:
    return settings_path_for_scope("user", tmp_path)


def make_panel_app(tmp_path: Path, keys: list[str] | None = None):
    layer = PanelLayer(keys or [])
    app = make_app(tmp_path, layer)
    return app, layer


def real_panel(app) -> SettingsPanel:
    return SettingsPanel(tab="Constants", views={}, rows=lambda: [], on_set=lambda k, v: (True, ""),
                         constants=lambda: constant_rows(app),
                         on_constant=lambda n, raw, scope: _on(app, n, raw, scope))


def _on(app, name, raw, scope):
    ch = change_constant(app, name, raw, scope)
    return not ch.error, ch.message


# ---- 寫入路徑（settings.py）----

def test_user_scope_write_is_validated_and_marked_explicit(tmp_path):
    sync_user_file(user_file(tmp_path).parent)
    with pytest.raises(ValueError):
        save_constant(NORMAL, 5, "user", tmp_path)                  # 低於下限：什麼都不寫
    assert read(user_file(tmp_path))["constants"][NORMAL] == 30_000
    assert save_constant(NORMAL, 12_000, "user", tmp_path)
    assert read(user_file(tmp_path))["constants"][NORMAL] == 12_000
    assert f"constants.{NORMAL}" in read_baseline(user_file(tmp_path).parent).explicit
    assert load_settings(tmp_path).constants == {NORMAL: 12_000}


def test_reset_writes_the_default_back_in_user_and_deletes_the_key_elsewhere(tmp_path):
    sync_user_file(user_file(tmp_path).parent)
    save_constant(NORMAL, 12_000, "user", tmp_path)
    save_constant(NORMAL, 15_000, "local", tmp_path)
    assert reset_constant(NORMAL, "local", tmp_path)
    assert "constants" not in read(local_settings_path(tmp_path))              # 區塊空了就整個移除
    assert reset_constant(NORMAL, "user", tmp_path)
    assert read(user_file(tmp_path))["constants"][NORMAL] == 30_000             # 檔案保持完整
    base = read_baseline(user_file(tmp_path).parent)
    assert f"constants.{NORMAL}" not in base.explicit and base.generated[f"constants.{NORMAL}"] == 30_000
    assert load_settings(tmp_path).constants == {}                              # 又是自動產生的預設值
    assert not reset_constant(NORMAL, "user", tmp_path)                         # 已經是預設值：沒有可還原的


# ---- 一列一個常數（commands.constant_rows）----

def test_every_registered_constant_has_one_row_with_its_facts(tmp_path):
    app, _ = make_panel_app(tmp_path)
    rows = constant_rows(app)
    assert [r.name for r in rows] == list(CONSTANTS)
    soft = next(r for r in rows if r.name == FLOAT)
    assert (soft.shown, soft.default, soft.bounds, soft.source) == ("0.72", "0.72", "0.05 ~ 1", "—")
    assert soft.restart_bound and soft.group == GROUPS["context"]
    read_row = next(r for r in rows if r.name == NORMAL)
    assert (read_row.shown, read_row.bounds, read_row.raw, read_row.restart_bound) == ("30,000", "1,000 ~ 10,000,000", "30000", False)
    assert fmt_constant(CONSTANTS["MODEL_REQUEST_TIMEOUT_S"], 600.0) == "600"


def test_row_shows_effective_source_shadowed_values_and_a_file_error(tmp_path):
    app, _ = make_panel_app(tmp_path)
    save_constant(NORMAL, 12_000, "user", tmp_path)
    save_constant(NORMAL, 15_000, "local", tmp_path)
    local_settings_path(tmp_path).write_text(json.dumps({"constants": {NORMAL: 15_000}}), encoding="utf-8")
    user_file(tmp_path).write_text(json.dumps({"constants": {NORMAL: 12_000, "MAX_IDENTICAL_TOOL_CALLS": 9999}}), encoding="utf-8")
    rows = {r.name: r for r in constant_rows(app)}
    assert (rows[NORMAL].shown, rows[NORMAL].source) == ("15,000", "local*")
    assert "user 範圍的設定 = 12,000" in rows[NORMAL].hidden
    bad = rows["MAX_IDENTICAL_TOOL_CALLS"]
    assert bad.shown == "3" and bad.source == "—" and "user 範圍的值不採用" in bad.error and "超出範圍 2 ~ 100" in bad.error


def test_a_restart_bound_row_says_the_running_value_is_the_old_one(tmp_path):
    app, _ = make_panel_app(tmp_path)
    save_constant(RESTART, 12, "user", tmp_path)
    row = next(r for r in constant_rows(app) if r.name == RESTART)
    assert row.shown == "12" and "執行中仍是 8，下次啟動才生效" in row.pending


# ---- 改值（change_constant）----

def test_edit_applies_to_the_session_and_writes_user_scope(tmp_path):
    app, _ = make_panel_app(tmp_path)
    sync_user_file(user_file(tmp_path).parent)
    ch = change_constant(app, NORMAL, "12,000", "user")
    assert ch.changed and not ch.error and constant(NORMAL) == 12_000
    assert read(user_file(tmp_path))["constants"][NORMAL] == 12_000
    assert f"constants.{NORMAL}" in read_baseline(user_file(tmp_path).parent).explicit


def test_restart_bound_edit_is_written_but_not_applied_and_says_so(tmp_path):
    app, _ = make_panel_app(tmp_path)
    set_constant_overrides({NORMAL: 20_000})
    ch = change_constant(app, RESTART, "12", "local")
    assert ch.changed and "下次啟動才生效" in ch.message
    assert read(local_settings_path(tmp_path))["constants"] == {RESTART: 12}
    assert constant(RESTART) == 8 and constant(NORMAL) == 20_000               # 其他常數的覆寫不受影響


def test_invalid_values_are_refused_before_anything_is_written(tmp_path):
    app, _ = make_panel_app(tmp_path)
    for raw in ("5", "abc", "1e99", "nan", "7.5"):
        ch = change_constant(app, NORMAL, raw, "local")
        assert ch.error and not ch.changed, raw
    assert not local_settings_path(tmp_path).exists() and constant(NORMAL) == 30_000
    assert "超出範圍 1000 ~ 10000000" in change_constant(app, NORMAL, "5", "local").message
    assert "必須是整數" in change_constant(app, NORMAL, "abc", "local").message
    assert change_constant(app, FLOAT, "0.5", "local").changed                  # 浮點收小數


def test_a_write_below_a_higher_source_prints_the_shadow_notice_and_keeps_the_value(tmp_path):
    app, _ = make_panel_app(tmp_path)
    save_constant(NORMAL, 15_000, "local", tmp_path)
    set_constant_overrides({NORMAL: 15_000})
    ch = change_constant(app, NORMAL, "12000", "user")
    assert not ch.changed and ch.style == "yellow"
    assert "已寫入 user" in ch.message and "但 local 範圍的設定優先，目前值維持 15,000" in ch.message
    assert read(user_file(tmp_path))["constants"][NORMAL] == 12_000 and constant(NORMAL) == 15_000


def test_untrusted_project_scope_is_written_with_a_notice_and_not_in_force(tmp_path):
    app, _ = make_panel_app(tmp_path)
    app.cfg.restrict_project = True
    ch = change_constant(app, NORMAL, "12000", "project")
    assert not ch.changed and "專案尚未受信任" in ch.message
    assert read(settings_path_for_scope("project", tmp_path))["constants"][NORMAL] == 12_000
    assert constant(NORMAL) == 30_000 and constant_resolutions(app)[0][NORMAL].source == "default"


def test_reset_follows_config_reset(tmp_path):
    app, _ = make_panel_app(tmp_path)
    sync_user_file(user_file(tmp_path).parent)
    change_constant(app, NORMAL, "12000", "user")
    change_constant(app, NORMAL, "15000", "local")
    kept = change_constant(app, NORMAL, None, "user")                          # local 還在上面：值維持
    assert not kept.changed and "目前值維持 15,000" in kept.message and "已把 user 範圍的 READ_MAX_OUTPUT 還原成內建預設值" in kept.message
    gone = change_constant(app, NORMAL, None, "local")
    assert gone.changed and "已從 local 移除" in gone.message and constant(NORMAL) == 30_000
    none = change_constant(app, NORMAL, None, "local")
    assert not none.changed and "local 範圍沒有設定" in none.message
    again = change_constant(app, NORMAL, None, "user")
    assert not again.changed and "已經是內建預設值" in again.message
    restart = change_constant(app, RESTART, "12", "user")
    undone = change_constant(app, RESTART, None, "user")
    assert restart.changed and undone.changed and "下次啟動才生效" in undone.message and constant(RESTART) == 8


# ---- 面板畫面與按鍵 ----

def test_screen_groups_rows_by_subsystem_and_fits_every_width(tmp_path):
    app, _ = make_panel_app(tmp_path)
    local_settings_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    local_settings_path(tmp_path).write_text(json.dumps({"constants": {"MAX_IDENTICAL_TOOL_CALLS": 9999, RESTART: 9999}}), encoding="utf-8")
    panel = real_panel(app)
    for width in (30, 40, 50, 60, 80, 100, 140):
        for height in (8, 20, 40):
            screen = text(panel.render(width, height))
            assert all(_cwidth(line) <= width for line in screen.split("\n")), (width, height)
    screen = text(panel.render(120, 40))
    assert "常數" in screen and "── 上下文與壓縮" in screen and "DEFAULT_CONTEXT_WINDOW" in screen
    assert "寫入範圍" in screen and "user" in screen and "重啟" in screen
    panel.constant_cursor = len([r for r in panel.constant_rows if r.group == GROUPS["context"]]) + 2
    assert "── 迴圈守衛" in text(panel.render(120, 12))                         # 捲動時分組標題跟著露出來


def test_filter_matches_name_and_description_and_escape_restores(tmp_path):
    app, _ = make_panel_app(tmp_path)
    panel = real_panel(app)
    press(panel, "/", "timeout")
    assert panel.editing and panel.filtering
    live = {r.name for r in panel.visible_constants()}
    assert "MODEL_REQUEST_TIMEOUT_S" in live and "READ_MAX_OUTPUT" not in live
    press(panel, "enter")
    assert not panel.editing and panel.filter == "timeout"
    screen = text(panel.render(120, 30))
    assert "篩選 /timeout" in screen and "DEFAULT_TOOL_TIMEOUT_S" in screen and "READ_MAX_OUTPUT" not in screen
    press(panel, "/")
    assert panel.field.text == "timeout"
    panel.field.text = "壓縮"
    assert {r.name for r in panel.visible_constants()} >= {"COMPACT_HARD_RATIO"}       # 說明裡的字也找得到
    press(panel, "escape")
    assert panel.filter == "timeout" and not panel.editing and not panel.closed
    panel.insert("/")
    panel.field.text = ""
    press(panel, "enter")
    assert panel.filter == "" and len(panel.visible_constants()) == len(CONSTANTS)
    panel.insert("/")
    panel.field.text = "zzzz-nothing"
    assert "沒有符合篩選的常數" in text(panel.render(100, 20))


def test_scope_key_cycles_user_project_local_and_edit_writes_there(tmp_path):
    app, _ = make_panel_app(tmp_path)
    panel = real_panel(app)
    assert panel.scope == "user"
    press(panel, "s")
    assert panel.scope == "project"
    press(panel, "s")
    assert panel.scope == "local" and "常數寫入範圍：local" in text(panel.render(100, 20))
    press(panel, "/", "READ_MAX", "enter", "enter")                           # 篩出 READ_MAX_OUTPUT，進入編輯
    assert panel.editing and panel.field.text == "30000"
    panel.field.text = "12000"
    press(panel, "enter")
    assert read(local_settings_path(tmp_path))["constants"] == {NORMAL: 12_000} and constant(NORMAL) == 12_000
    row = next(r for r in panel.constant_rows if r.name == NORMAL)
    assert row.source == "local" and "READ_MAX_OUTPUT = 12,000" in text(panel.render(100, 20))
    press(panel, "r")
    assert "已從 local 移除" in text(panel.render(100, 20)) and constant(NORMAL) == 30_000


def test_an_empty_value_cancels_and_a_bad_value_shows_the_range(tmp_path):
    app, _ = make_panel_app(tmp_path)
    panel = real_panel(app)
    press(panel, "/", "READ_MAX", "enter", "enter")
    assert "範圍 1,000 ~ 10,000,000" in text(panel.render(100, 20))
    panel.field.text = "  "
    press(panel, "enter")
    assert "沒有修改" in text(panel.render(100, 20)) and not user_file(tmp_path).exists()
    press(panel, "enter")
    panel.field.text = "5"
    press(panel, "enter")
    screen = text(panel.render(120, 20))
    assert "超出範圍" in screen and not user_file(tmp_path).exists()


def test_the_error_mark_and_restart_mark_show_on_the_row(tmp_path):
    app, _ = make_panel_app(tmp_path)
    local_settings_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    local_settings_path(tmp_path).write_text(json.dumps({"constants": {"MAX_IDENTICAL_TOOL_CALLS": 9999}}), encoding="utf-8")
    panel = real_panel(app)
    press(panel, "/", "IDENTICAL", "enter")
    screen = text(panel.render(120, 20))
    line = next(line for line in screen.split("\n") if "MAX_IDENTICAL_TOOL_CALLS" in line and "❯" in line)
    assert "✗" in line and "重啟" not in line
    assert "local 範圍的值不採用" in screen


@pytest.mark.asyncio
async def test_open_settings_runs_the_real_wiring_and_reports_the_changes(tmp_path):
    app, layer = make_panel_app(tmp_path)

    async def drive(panel):
        panel.insert("/"); panel.field.text = "READ_MAX"; press(panel, "enter", "enter")
        panel.field.text = "12000"; press(panel, "enter")
        panel.insert("/"); panel.field.text = "PARALLEL_TOOLS"; press(panel, "enter", "enter")
        panel.field.text = "12"; press(panel, "enter")
        layer.screens.append(text(panel.render(110, 20)))
        return True
    layer.open_panel = drive
    assert await open_settings(app, "Constants")
    assert constant(NORMAL) == 12_000 and constant(RESTART) == 8
    printed = app.console.file.getvalue()
    assert "已修改常數（user）：READ_MAX_OUTPUT = 12,000、MAX_PARALLEL_TOOLS = 12" in printed
    assert "MAX_PARALLEL_TOOLS = 12" in layer.screens[-1] and "下次啟動才生效" in layer.screens[-1]


@pytest.mark.asyncio
async def test_real_key_bindings_reach_the_constants_tab(tmp_path):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.input_layer import InputRouter

    app, _ = make_panel_app(tmp_path)
    with create_pipe_input() as inp:
        class Router(InputRouter):
            is_interactive_tty = True

            def _tty_panel_sync(self, panel):
                with create_app_session(input=inp, output=DummyOutput()):
                    return super()._tty_panel_sync(panel)

        router = Router(None, workdir=tmp_path)
        router._loop, router._started = asyncio.get_running_loop(), True
        router._tty_session = object()
        panel = real_panel(app)
        opened = asyncio.create_task(router.open_panel(panel))
        await asyncio.sleep(0.2)

        async def until(cond):
            for _ in range(300):
                if cond():
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("按鍵沒有作用")
        inp.send_text("s")
        await until(lambda: panel.scope == "project")
        inp.send_text("/")
        await until(lambda: panel.editing and panel.filtering)
        inp.send_text("READ_MAX")
        await until(lambda: panel.field.text == "READ_MAX")
        inp.send_text("\r")
        await until(lambda: not panel.editing and panel.filter == "READ_MAX")
        inp.send_text("\r")
        await until(lambda: panel.editing and panel.field.text == "30000")
        inp.send_text("\x1b")
        await until(lambda: not panel.editing)
        inp.send_text("\x1b")
        assert await asyncio.wait_for(opened, 5) is True
