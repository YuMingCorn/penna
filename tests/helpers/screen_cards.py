"""Helpers moved out of tests/test_screen_cards.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from penna.cli.render import Renderer
from penna.runtime import events as ev

from tests.helpers.screen import Harness


def calls(*ids: str, name: str = "Read") -> list[ev.ToolCall]:
    return [ev.ToolCall(id=i, name=name, args={"file_path": f"{i}.py"}) for i in ids]


def done(i: str, content: str, name: str = "Read", **kw) -> ev.ToolResult:
    return ev.ToolResult(tool_call_id=i, name=name, content=content, **kw)


def wire(h: Harness, **kw) -> Renderer:
    """和 amain 一樣的接法：Renderer 寫進全螢幕的 console 與狀態，卡片走 put_card，Ctrl+O 走 toggle_all_cards。"""
    r = Renderer(h.screen.console, ui_store=h.screen.ui.store, **kw)
    r.card_sink = h.screen.put_card
    h.screen.on_toggle_expand = r.toggle_all_cards
    return r
