"""UI controls, Question/UiContext models, and hint/completion constants."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, Never
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    HSplit,
    Layout,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

from penna.cli.keymap import (
    KITTY_KEYS_OFF,
    caret_point,
    caret_window,
    focus_window,
    hidden_field,
)
from penna.cli.screen.transcript import (
    Fragments,
    Transcript,
    composer_prompt_prefix,
    cut_cells,
    output_encoding,
    waiting_rows,
)
from penna.cli.theme import current_theme, no_color_enabled
from penna.cli.tui_state import AppStateStore, Focus, set_pending_approvals


class DeferredEchoLine(str):
    """Queued plain-text prompt that waits for dequeue before echoing to the transcript."""


@dataclass(frozen=True, slots=True)
class DeferredEchoPrompt:
    """Queued user prompt carrying validated attachments and its echo text."""

    text: str
    attachments: tuple[UserAttachment, ...]
    echo_text: str = ""

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.completion import Completion
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.controls import GetLinePrefixCallable
    from prompt_toolkit.mouse_events import MouseEvent
    from prompt_toolkit.widgets import SearchToolbar

    from penna.cli.ask_form import QuestionForm
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.screen.fullscreen import FullScreen
    from penna.cli.tui_state import Choice
    from penna.utils import events as ev
    from penna.utils.attachments import UserAttachment


class PanelLike(Protocol):
    """Minimal modal panel protocol rendered inside FullScreen."""

    editing: bool
    field: Buffer
    redraw: Callable[[], None]

    def render(self, width: int, height: int) -> Fragments: ...


_NO_FIELD = ConditionalContainer(Window(), filter=Never())
DIGEST_POLL_S = 0.25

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
            return UIContent(
                get_line=lambda i: FormattedText(rows[i]) if i < len(rows) else FormattedText(),
                line_count=max(1, len(rows)),
                cursor_position=cursor,
                show_cursor=cursor is not None,
            )
        self.has_caret = False
        self.screen.resize(width, height)
        rows = self.screen.transcript.with_dropped_notice(self.screen.transcript.view())
        return UIContent(
            get_line=lambda i: FormattedText(rows[i]) if i < len(rows) else FormattedText(),
            line_count=max(1, len(rows)),
            show_cursor=False,
        )

    def mouse_handler(self, mouse_event: MouseEvent) -> NotImplementedOrNone:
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

    def preferred_height(
        self,
        width: int,
        max_available_height: int,
        wrap_lines: bool,
        get_line_prefix: GetLinePrefixCallable | None,
    ) -> int:
        return len(self._rows(width))

    def create_content(self, width: int, height: int) -> UIContent:
        rows = self._rows(width)
        return UIContent(get_line=lambda i: FormattedText(rows[i]), line_count=len(rows))


class CompletionMenuControl(UIControl):
    """輸入框底線正下方的無框 inline Completion Menu：取代 FloatContainer，確保永遠往下展開。"""

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen
        self._scroll_top = 0
        self._last_state_id: int | None = None
        self._last_visible_count = 0

    def _window_spec(self, max_available_height: int | None = None) -> tuple[list[Completion], int | None, int, bool]:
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
        except (OSError, ValueError, AttributeError):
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

    def preferred_height(
        self,
        width: int,
        max_available_height: int,
        wrap_lines: bool,
        get_line_prefix: GetLinePrefixCallable | None,
    ) -> int:
        completions, _, visible_count, has_overflow = self._window_spec(max_available_height)
        if not completions:
            return 0
        return visible_count + (1 if has_overflow else 0)

    def create_content(self, width: int, height: int) -> UIContent:
        completions, selected, visible_count, has_overflow = self._window_spec(None)
        if not completions:
            return UIContent(get_line=lambda i: FormattedText(), line_count=0)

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

        return UIContent(
            get_line=lambda i: FormattedText(rows[i]) if i < len(rows) else FormattedText(),
            line_count=len(rows),
        )

    def mouse_handler(self, mouse_event: MouseEvent) -> NotImplementedOrNone:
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
    future: asyncio.Future[str] | None = None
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


def build_screen_layout(
    screen: FullScreen,
    *,
    output_window: Window,
    search: SearchToolbar,
    completion_control: CompletionMenuControl,
    showing_completion: Condition,
    render_activity: Callable[[], Fragments],
    render_memory_activity: Callable[[], FormattedText],
) -> Layout:
    """Assemble the FullScreen prompt_toolkit Layout tree."""
    no_panel = Condition(lambda: screen.panel is None)
    body = HSplit([
        output_window,
        DynamicContainer(lambda: screen._panel_field[1] if screen._panel_field is not None else _NO_FIELD),
        ConditionalContainer(
            Window(FormattedTextControl(lambda: FormattedText(render_activity())), height=1),
            filter=no_panel & Condition(lambda: screen.ui.store.get().activity is not None),
        ),
        ConditionalContainer(
            Window(FormattedTextControl(render_memory_activity), dont_extend_height=True),
            filter=no_panel & Condition(lambda: bool(render_memory_activity())),
        ),
        ConditionalContainer(
            Window(FormattedTextControl(lambda: FormattedText(screen._task_fragments())), dont_extend_height=True),
            filter=no_panel & Condition(lambda: bool(screen._task_fragments())),
        ),
        ConditionalContainer(
            HSplit([
                Window(
                    FormattedTextControl(lambda: FormattedText(screen._rule_fragments())),
                    height=1,
                    char="─",
                    style=lambda: f"fg:{current_theme().rule}",
                    align=WindowAlign.RIGHT,
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(lambda: FormattedText(screen._choice_fragments())),
                        dont_extend_height=True,
                        wrap_lines=True,
                    ),
                    filter=Condition(lambda: screen.question is not None and bool(screen.question.choices)),
                ),
                ConditionalContainer(
                    # Form text fields focus a hidden window; mirror the caret here so CJK IME composition windows track it.
                    caret_window(
                        FormattedTextControl(
                            lambda: FormattedText(screen.form.render()) if screen.form is not None else FormattedText([])
                        ),
                        lambda: screen._panel_field[0] if screen._panel_field is not None else None,
                        dont_extend_height=True,
                        wrap_lines=True,
                    ),
                    filter=Condition(lambda: screen.form is not None),
                ),
                ConditionalContainer(
                    Window(FormattedTextControl(screen._btw_fragments), dont_extend_height=True),
                    filter=Condition(lambda: screen.btw is not None),
                ),
                Window(WaitingControl(screen), dont_extend_height=True),
                screen.input_area,
                search,
                Window(height=1, char="─", style=lambda: f"fg:{current_theme().rule}"),
                ConditionalContainer(Window(completion_control, dont_extend_height=True), filter=showing_completion),
                ConditionalContainer(
                    Window(FormattedTextControl(lambda: FormattedText(screen._hint_fragments())), height=1),
                    filter=~showing_completion,
                ),
                ConditionalContainer(
                    Window(FormattedTextControl(lambda: FormattedText(screen._shortcut_fragments())), dont_extend_height=True),
                    filter=Condition(lambda: screen.show_shortcuts),
                ),
                Window(FormattedTextControl(lambda: FormattedText(screen._status_fragments())), height=1),
                ConditionalContainer(
                    Window(FormattedTextControl(lambda: FormattedText(screen._footer_fragments())), dont_extend_height=True),
                    filter=Condition(lambda: bool(screen._footer_fragments())),
                ),
            ]),
            filter=no_panel,
        ),
    ])
    return Layout(body, focused_element=screen.input_area)


def compute_tick_sleep(
    *,
    panel_open: bool,
    live_panel: bool,
    busy: bool,
    dock_active: bool,
    animate_spinner: bool,
    interval_ms: int,
    idle_poll_s: float,
) -> float:
    """Compute the coalesced tick sleep duration from live screen activity."""
    if animate_spinner:
        spin_s = max(0.06, min(0.5, interval_ms / 1000.0))
        return min(COALESCED_TICK_S, spin_s) if (busy or dock_active) else spin_s
    if live_panel or (not panel_open and (busy or dock_active)):
        return COALESCED_TICK_S
    return idle_poll_s


def poll_activity_and_dock_step(
    *,
    now: float,
    sec: int,
    last_footer_sec: int,
    last_digest_at: float,
    last_activity_digest: object,
    activity_digest_fn: Callable[[], object] | None,
    dock_now: bool,
    footer_next_expiry_fn: Callable[[], float | None] | None,
) -> tuple[tuple[str, ...], object, int, float]:
    """Evaluate background digest and dock expiry, returning dirty regions and updated timers."""
    digest_changed = False
    if activity_digest_fn is not None and (
        now < last_digest_at or now - last_digest_at >= DIGEST_POLL_S
    ):
        last_digest_at = now
        digest = activity_digest_fn()
        if digest != last_activity_digest:
            last_activity_digest = digest
            digest_changed = True

    if digest_changed:
        return ("footer", "status"), last_activity_digest, sec, last_digest_at
    if dock_now:
        exp = footer_next_expiry_fn() if footer_next_expiry_fn is not None else None
        if exp is not None and now >= exp:
            return ("footer", "status"), last_activity_digest, sec, last_digest_at
        if sec != last_footer_sec:
            return ("footer",), last_activity_digest, sec, last_digest_at
        return (), last_activity_digest, last_footer_sec, last_digest_at
    return (), last_activity_digest, sec, last_digest_at


def focus_form_window(screen: FullScreen) -> None:
    """Move prompt_toolkit focus to the active form text field or back to the output window."""
    form = screen.form
    if form is not None and form.on_text_row and not form.done:
        screen._panel_field = screen._form_fields[form.tab]
        focus_window(screen.app, screen._panel_field[0])
    else:
        focus_window(screen.app, screen._output_window)


def focus_panel_window(screen: FullScreen, editing: bool) -> None:
    """Move prompt_toolkit focus between a modal panel's hidden input field and the output window."""
    if screen._panel_field is not None:
        focus_window(screen.app, screen._panel_field[0] if editing else screen._output_window)


async def wait_for_approval_slot_impl(screen: FullScreen, *, defer_when_drafting: bool = False) -> None:
    """Defer modal approvals while another panel/footer is focused or while background requests wait for Alt+A."""
    if screen.closed or screen._exit_requested or not screen._should_defer_approval(defer_when_drafting=defer_when_drafting):
        return
    if screen._approval_ready is None:
        screen._approval_ready = asyncio.Event()
    screen._deferred_approvals += 1
    screen.ui.store.update(set_pending_approvals(screen._deferred_approvals))
    screen.invalidate_status()
    screen.app.invalidate()
    try:
        while True:
            if screen.closed or screen._exit_requested:
                break
            if screen.panel is None and screen._footer_sel is None and screen._approval_grants > 0:
                screen._approval_grants -= 1
                if screen._approval_grants == 0 and screen._should_defer_approval(defer_when_drafting=defer_when_drafting):
                    screen._approval_ready.clear()
                break
            if not screen._should_defer_approval(defer_when_drafting=defer_when_drafting):
                break
            screen._approval_ready.clear()
            await screen._approval_ready.wait()
    finally:
        screen._deferred_approvals = max(0, screen._deferred_approvals - 1)
        screen._approval_grants = min(screen._approval_grants, screen._deferred_approvals)
        screen.ui.store.update(set_pending_approvals(screen._deferred_approvals))
        screen.invalidate_status()
        screen.app.invalidate()


async def run_ask_question(screen: FullScreen, q: Question) -> str:
    """Run a modal text or choice prompt under FullScreen._ask_lock while preserving draft and notice."""
    async with screen._ask_lock:
        if screen.closed:
            raise EOFError
        buf = screen.input_area.buffer
        draft = buf.document
        notice = screen.notice
        screen._saved_draft_nonempty = bool(draft.text.strip()) or bool(screen._attachments)
        screen._swapping_draft = True
        try:
            buf.set_document(Document(), bypass_readonly=True)
        finally:
            screen._swapping_draft = False
        screen.notice = notice
        q.future = asyncio.get_running_loop().create_future()
        q.quiet_since = screen.clock()
        screen.question = q
        screen.app.invalidate()
        try:
            result = await q.future
            return str(result)
        finally:
            if screen.question is q:
                screen.question = None
            notice = screen.notice
            screen._swapping_draft = True
            try:
                buf.set_document(draft, bypass_readonly=True)
            finally:
                screen._swapping_draft = False
                screen._saved_draft_nonempty = False
            screen.notice = notice
            screen.app.invalidate()


async def run_open_panel(
    screen: FullScreen,
    panel: PanelLike,
    ensure_bindings: Callable[[FullScreen], None],
) -> bool:
    """Present a full-screen modal panel under FullScreen._ask_lock and restore composer focus on close."""
    async with screen._ask_lock:
        if screen.closed:
            return False
        ensure_bindings(screen)
        screen._panel_done = asyncio.get_running_loop().create_future()
        screen.panel = panel
        screen._panel_field = hidden_field(panel.field)
        focus_panel_window(screen, False)
        if hasattr(panel, "redraw"):
            panel.redraw = screen.app.invalidate
        screen.app.invalidate()
        try:
            await screen._panel_done
        finally:
            if hasattr(panel, "redraw"):
                panel.redraw = lambda: None
            screen.panel = None
            screen._panel_done = None
            screen._footer_sel = None
            screen._footer_order = []
            screen.mark_dirty("status", "footer")
            focus_window(screen.app, screen.input_area.window)
            screen._panel_field = None
            screen._wake_deferred_approvals()
            screen.app.invalidate()
    return True


async def run_ask_form(
    screen: FullScreen,
    form: QuestionForm,
    ensure_bindings: Callable[[FullScreen], None],
) -> list[ev.QuestionAnswer]:
    """Display an AskUser multi-question form under FullScreen._ask_lock and return collected answers."""
    async with screen._ask_lock:
        if screen.closed:
            form.handle("c-c")
            return form.answers()
        ensure_bindings(screen)
        screen._form_done = asyncio.get_running_loop().create_future()
        screen._form_fields = [hidden_field(field) for field in form.fields]
        screen._form_quiet = screen.clock()
        screen.form = form
        focus_form_window(screen)
        screen.app.invalidate()
        try:
            await screen._form_done
        finally:
            screen.form = None
            screen._form_done = None
            screen._form_fields = []
            screen._panel_field = None
            focus_window(screen.app, screen.input_area.window)
            screen.app.invalidate()
        return form.answers()


def restore_terminal_state(screen: FullScreen) -> None:
    """Idempotently disable kitty keys, detach Win32 handles, reset renderer, and re-enable autowrap."""
    # If frame 1 fails, prompt_toolkit skips renderer.reset() and replay's flush would emit queued alt-screen/mouse sequences; last-frame failure skips autowrap restore.
    if screen._terminal_restored:
        return
    try:
        if screen._kitty_on:
            screen._kitty_on = False
            screen.output.write_raw(KITTY_KEYS_OFF)
        detach_win32_input_handle(screen.app.input)
        screen.app.renderer.reset()
        screen.output.show_cursor()
        screen.output.enable_autowrap()
        if screen.sync is not None:
            screen.sync.disable()
        screen.output.flush()
    except (OSError, ValueError):
        pass
    finally:
        screen._terminal_restored = True


def detach_win32_input_handle(inp: object) -> None:
    """Best-effort removal of a Win32Input handle before executor shutdown."""
    if sys.platform != "win32":
        return
    win32_handles = getattr(inp, "win32_handles", None)
    handle = getattr(inp, "handle", None)
    remove = getattr(win32_handles, "remove_win32_handle", None)
    if handle is None or not callable(remove):
        return
    try:
        remove(handle)
    except (OSError, ValueError):
        pass


def install_safe_win32_handles(inp: object) -> bool:
    """Replace prompt_toolkit's per-instance _Win32Handles with a teardown-safe subclass on Windows.

    Upstream _Win32Handles.add_win32_handle.<locals>.ready() unconditionally calls
    run_in_executor_with_context(wait, loop=loop) in its finally block, even after
    remove_win32_handle() ran or loop.shutdown_default_executor() was called.
    """
    if sys.platform == "win32":
        existing = getattr(inp, "win32_handles", None)
        if existing is None or type(existing).__name__ == "_SafeWin32Handles":
            return False
        from ctypes import windll
        from ctypes.wintypes import HANDLE

        from prompt_toolkit.eventloop.utils import run_in_executor_with_context
        from prompt_toolkit.eventloop.win32 import create_win32_event, wait_for_handles
        from prompt_toolkit.input.win32 import _Win32Handles

        if not isinstance(existing, _Win32Handles):
            return False

        class _SafeWin32Handles(_Win32Handles):
            def __init__(self) -> None:
                super().__init__()
                self._reg_lock = threading.Lock()

            def remove_win32_handle(self, handle: HANDLE) -> Callable[[], None] | None:
                handle_value = handle.value
                if handle_value is None:
                    return None
                with self._reg_lock:
                    event = self._remove_events.pop(handle_value, None)
                    cb = self._handle_callbacks.pop(handle_value, None)
                    if event is not None:
                        windll.kernel32.SetEvent(event)
                return cb

            def add_win32_handle(self, handle: HANDLE, callback: Callable[[], None]) -> None:
                handle_value = handle.value
                if handle_value is None:
                    raise ValueError("Invalid handle.")
                self.remove_win32_handle(handle)
                loop = asyncio.get_running_loop()
                remove_event = create_win32_event()
                with self._reg_lock:
                    self._handle_callbacks[handle_value] = callback
                    self._remove_events[handle_value] = remove_event
                closed = False

                def _is_active() -> bool:
                    with self._reg_lock:
                        return (
                            self._remove_events.get(handle_value) is remove_event
                            and not loop.is_closed()
                        )

                def _close_remove_event(*, drop: bool = False) -> None:
                    nonlocal closed
                    with self._reg_lock:
                        if drop and self._remove_events.get(handle_value) is remove_event:
                            self._remove_events.pop(handle_value, None)
                            self._handle_callbacks.pop(handle_value, None)
                        if closed:
                            return
                        closed = True
                        windll.kernel32.CloseHandle(remove_event)

                def _schedule_wait() -> None:
                    if not _is_active():
                        _close_remove_event()
                        return
                    try:
                        run_in_executor_with_context(wait, loop=loop)
                    except RuntimeError:
                        _close_remove_event(drop=True)

                def ready() -> None:
                    if not _is_active():
                        _close_remove_event()
                        return
                    try:
                        callback()
                    finally:
                        _schedule_wait()

                def wait() -> None:
                    result = wait_for_handles([remove_event, handle])
                    if result is remove_event or result is not handle or not _is_active():
                        _close_remove_event()
                        return
                    try:
                        loop.call_soon_threadsafe(ready)
                    except RuntimeError:
                        _close_remove_event(drop=True)

                _schedule_wait()

        setattr(inp, "win32_handles", _SafeWin32Handles())
        return True
    return False
