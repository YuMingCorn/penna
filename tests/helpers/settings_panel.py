"""Helpers moved out of tests/test_settings_panel.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console

from penna.cli.commands import App
from penna.cli.panels.panel import TABS, ConfigRow, SettingsPanel
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.task.store import TaskStore

from tests.fake import FakeModel
from tests.agent_factory import make_agent, scoped_engine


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

    def on_set(key, value, scope):
        calls.append((key, value, scope))
        return True, f"{key} 已更新"

    views = {t: (lambda width, t=t: [[("", f"{t} 內容")]]) for t in TABS}
    return SettingsPanel(tab=tab, views=views, rows=lambda: rows, on_set=on_set), calls
