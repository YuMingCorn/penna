"""UI controls, Question/UiContext models, and hint/completion constants."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

from penna.cli.keymap import caret_point
from penna.cli.screen.transcript import (
    Fragments,
    Transcript,
    composer_prompt_prefix,
    cut_cells,
    output_encoding,
    waiting_rows,
)
from penna.cli.theme import current_theme, no_color_enabled
from penna.cli.tui_state import AppStateStore, Focus


class DeferredEchoLine(str):
    """Queued plain-text prompt that waits for dequeue before echoing to the transcript."""


@dataclass(frozen=True, slots=True)
class DeferredEchoPrompt:
    """Queued user prompt carrying validated attachments and its echo text."""

    text: str
    attachments: tuple[UserAttachment, ...]
    echo_text: str = ""

if TYPE_CHECKING:
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.screen.fullscreen import FullScreen
    from penna.cli.tui_state import Choice
    from penna.utils.attachments import UserAttachment

COALESCED_TICK_S = 0.1
WHEEL_ROWS = 3
COMPLETION_MAX_ROWS = 8
COMPLETION_MIN_TRANSCRIPT_ROWS = 3
SECOND_PRESS_S = {"c-c": 2.0, "escape": 0.8}
CANCEL_ESCALATE_S = 0.5
CANCEL_ESCALATE_NOTICE = "請求尚未回應取消，再按一次 Ctrl+C 強制退出"

_SCROLL = ("PgUp/PgDn", " 捲動")
HINTS: dict[Focus, tuple[tuple[str, str], ...]] = {
    Focus.MODAL: (),
    Focus.SEARCH: (("Ctrl+R", " 上一筆"), ("Enter", " 選用"), ("Ctrl+C / Ctrl+G", " 取消")),
    Focus.APPROVAL: (("Enter", " 確認"), ("Esc", " 取消"), _SCROLL),
    Focus.AUTOCOMPLETE: (),     # 補全選單浮在游標下方、蓋住這一列：選單本身就是提示，這一列留白免得混在一起
    Focus.RUNNING: (("Enter", " 排隊待注入（主回合執行中）"), ("Esc", " 中斷")),
    Focus.COMPOSER: (("Enter", " 送出"), ("Alt+Enter", " 換行"), _SCROLL, ("?", " 快捷鍵")),
}


def composer_bg_ready_hints(
    bg_count: int,
    *,
    include_footer_hint: bool = False,
) -> tuple[tuple[str, str], ...]:
    """Return composer hint tuples when lead is idle while background work runs."""
    hints: tuple[tuple[str, str], ...] = (
        (f"背景執行中 ({bg_count})", " 可直接輸入"),
        ("Enter", " 送出"),
        ("Alt+Enter", " 換行"),
        _SCROLL,
        ("?", " 快捷鍵"),
    )
    if include_footer_hint:
        return (*hints, ("↓", " 任務列"))
    return hints


def format_bg_ready_hints(
    bg_count: int,
    *,
    include_footer_hint: bool = False,
) -> Fragments:
    """Render light-terminal-safe hint fragments for lead-idle + background-running state."""
    t = current_theme()
    frags: Fragments = [("", "  ")]
    for idx, (key, desc) in enumerate(
        composer_bg_ready_hints(bg_count, include_footer_hint=include_footer_hint)
    ):
        if idx:
            frags.append(("dim", " · "))
        frags.append((f"fg:{t.highlight_fg}", key))
        frags.append(("dim", desc))
    return frags


class OutputControl(UIControl):
    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen
        self.has_caret = False

    def create_content(self, width: int, height: int) -> UIContent:
        panel = self.screen.panel
        if panel is not None:           # 只有 /settings 這類整頁面板蓋掉對話；AskUser 表單畫在分隔線下方
            from penna.cli.panels.common import split_lines
            rows = split_lines(panel.render(width - 1, height))
            cursor = caret_point(rows)
            self.has_caret = cursor is not None
            return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)),
                             cursor_position=cursor, show_cursor=cursor is not None)
        self.has_caret = False
        self.screen.resize(width, height)
        rows = self.screen.transcript.with_dropped_notice(self.screen.transcript.view())
        return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)),
                         show_cursor=False)

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.screen.scroll(WHEEL_ROWS)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.screen.scroll(-WHEEL_ROWS)
            return None
        return NotImplemented


class WaitingControl(UIControl):
    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def _rows(self, width: int) -> list[Fragments]:
        s = self.screen
        if s.waiting_ordered is not None and s.waiting == s._default_waiting:
            return waiting_rows([], [], width, ordered=s.waiting_ordered())
        return waiting_rows(*s.waiting(), width)

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix) -> int:
        return len(self._rows(width))

    def create_content(self, width: int, height: int) -> UIContent:
        rows = self._rows(width)
        return UIContent(get_line=lambda i: rows[i], line_count=len(rows))


class CompletionMenuControl(UIControl):
    """輸入框底線正下方的無框 inline Completion Menu：取代 FloatContainer，確保永遠往下展開。"""

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen
        self._scroll_top = 0
        self._last_state_id: int | None = None
        self._last_visible_count = 0

    def _window_spec(self, max_available_height: int | None = None) -> tuple[list[Any], int | None, int, bool]:
        buf = self.screen.input_area.buffer
        state = buf.complete_state
        if self.screen.question is not None or state is None or not state.completions:
            self._scroll_top = 0
            self._last_state_id = None
            self._last_visible_count = 0
            return [], None, 0, False
        completions = state.completions
        total = len(completions)
        selected = state.complete_index
        state_id = id(state)
        if state_id != self._last_state_id:
            self._scroll_top = 0
            self._last_state_id = state_id

        try:
            term_rows = self.screen.app.output.get_size().rows
        except Exception:  # noqa: BLE001
            term_rows = max_available_height or 24

        input_rows = min(10, max(1, buf.document.line_count))
        other_chrome = 3 + input_rows   # 上分隔線 + 下分隔線 + 狀態列 + 輸入框
        max_menu_total = max(1, term_rows - COMPLETION_MIN_TRANSCRIPT_ROWS - other_chrome)
        if max_available_height is not None and max_available_height > 0:
            max_menu_total = min(max_menu_total, max_available_height)

        if total <= min(COMPLETION_MAX_ROWS, max_menu_total):
            visible_count = total
            has_overflow = False
        elif max_menu_total >= 2:
            visible_count = min(COMPLETION_MAX_ROWS, max_menu_total - 1)
            has_overflow = True
        else:
            visible_count = 1
            has_overflow = False

        max_top = max(0, total - visible_count)
        self._scroll_top = min(max(0, self._scroll_top), max_top)
        if selected is not None:
            if selected < self._scroll_top:
                self._scroll_top = selected
            elif selected >= self._scroll_top + visible_count:
                self._scroll_top = selected - visible_count + 1
        self._last_visible_count = visible_count
        return completions, selected, visible_count, has_overflow

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix) -> int:
        completions, _, visible_count, has_overflow = self._window_spec(max_available_height)
        if not completions:
            return 0
        return visible_count + (1 if has_overflow else 0)

    def create_content(self, width: int, height: int) -> UIContent:
        completions, selected, visible_count, has_overflow = self._window_spec(None)
        if not completions:
            return UIContent(get_line=lambda i: [], line_count=0)

        w = max(1, width)
        top = self._scroll_top
        visible = completions[top:top + visible_count]
        has_meta = any(c.display_meta_text for c in visible)
        prefix_w = 2
        sel_prefix = composer_prompt_prefix(output_encoding(self.screen.output, self.screen._console))

        if has_meta:
            max_label = max((get_cwidth(c.display_text) for c in visible), default=0)
            label_cap = max(12, int(w * 0.35))
            label_col = min(max(max_label, 12), label_cap, max(1, w - prefix_w))
            gap = 2
            meta_room = max(0, w - prefix_w - label_col - gap)
        else:
            label_col = max(1, w - prefix_w)
            gap = 0
            meta_room = 0

        no_color = no_color_enabled()
        rows: list[Fragments] = []

        for offset, comp in enumerate(visible):
            idx = top + offset
            is_sel = selected == idx
            prefix = sel_prefix if is_sel else "  "
            label = cut_cells(comp.display_text, label_col)
            pad = " " * max(0, label_col - get_cwidth(label))
            meta = cut_cells(comp.display_meta_text, meta_room) if meta_room > 0 and comp.display_meta_text else ""

            if is_sel:
                row_style = "bold reverse" if not no_color else "reverse"
                meta_style = "reverse dim" if not no_color else "reverse"
            else:
                row_style = ""
                meta_style = "dim"

            frags: Fragments = [(row_style, prefix + label + pad)]
            used = get_cwidth(prefix) + get_cwidth(label) + len(pad)
            if meta:
                frags.append((row_style, " " * gap))
                frags.append((meta_style, meta))
                used += gap + get_cwidth(meta)
            if is_sel and used < w:
                frags.append((row_style, " " * (w - used)))
            rows.append(frags)

        if has_overflow:
            total = len(completions)
            ind = f"  ↑↓ 捲動（{selected + 1}/{total}）" if selected is not None else f"  ↑↓ 捲動（共 {total} 項）"
            rows.append([("dim", cut_cells(ind, w))])

        return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=len(rows))

    def mouse_handler(self, mouse_event):
        buf = self.screen.input_area.buffer
        state = buf.complete_state
        if self.screen.question is not None or state is None or not state.completions:
            return NotImplemented
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            buf.complete_previous()
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            buf.complete_next()
            return None
        if mouse_event.event_type == MouseEventType.MOUSE_UP and mouse_event.button == MouseButton.LEFT:
            y = mouse_event.position.y
            if 0 <= y < self._last_visible_count:
                idx = self._scroll_top + y
                if 0 <= idx < len(state.completions):
                    self.screen._commit_completion(state.completions[idx], submit_if_command=True)
                    return None
        return NotImplemented


@dataclass
class Question:
    prompt: str
    choices: list[Choice] = field(default_factory=list)
    index: int = 0
    allow_free_text: bool = False
    free_mode: bool = False
    default: str = ""
    quiet_since: float = 0.0
    future: asyncio.Future | None = None
    on_highlight: Callable[[Choice], None] | None = None     # 上下移到另一個選項時呼叫（即時預覽）
    scroll_top: int = 0

    def highlight(self) -> None:
        if self.on_highlight is not None and self.choices and not self.free_mode:
            self.on_highlight(self.choices[self.index])


@dataclass(frozen=True)
class UiContext:
    boot: BootstrapState | None
    store: AppStateStore
    transcript: Transcript
