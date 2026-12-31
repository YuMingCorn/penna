"""FullScreen prompt_toolkit application controller for Penna CLI."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, TypeVar

logger = logging.getLogger(__name__)

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.completion import CompleteEvent, DynamicCompleter
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import History
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.widgets import SearchToolbar, TextArea

import penna.cli.keymap as keymap
from penna.cli.keymap import (
    ESC_TIMEOUT_S,
    KITTY_KEYS_OFF,
    KITTY_KEYS_ON,
    caret_window,
    install_vt_parser_guard,
    menu_open,
    set_unhandled_key_hook,
)
from penna.cli.screen.bindings import (
    answer_active_question,
    build_choice_question,
    build_key_bindings,
    cleanup_screen_after_run,
    clear_screen_transcript,
    commit_completion_choice,
    ensure_form_bindings,
    ensure_panel_bindings,
    fail_active_question,
    footer_selectable_rows,
    open_activity_viewer_panel,
    pick_active_choice,
    resolve_footer_sel_for_screen,
    select_footer_for_screen,
    trigger_screen_forced_exit,
)
from penna.cli.screen.controls import (
    COALESCED_TICK_S,
    DIGEST_POLL_S,
    CompletionMenuControl,
    DeferredEchoPrompt,
    OutputControl,
    PanelLike,
    Question,
    UiContext,
    build_screen_layout,
    compute_tick_sleep,
    detach_win32_input_handle,
    focus_form_window,
    focus_panel_window,
    install_safe_win32_handles,
    poll_activity_and_dock_step,
    restore_terminal_state,
    run_ask_form,
    run_ask_question,
    run_open_panel,
    wait_for_approval_slot_impl,
)
from penna.cli.screen.overlays import (
    SHORTCUTS,
    apply_prefill_text,
    apply_restore_draft,
    apply_select_mode_toggle,
    build_rich_console,
    can_consolidate_memory_activity,
    choice_fragments,
    collapse_known_pastes,
    collapse_paste,
    compose_hint_fragments,
    compose_rule_fragments,
    compute_footer_bar,
    compute_task_bar,
    copy_response_with_notice,
    expand_pastes,
    format_echo_prompt,
    handle_btw_overlay_escape,
    prompt_fragments,
    render_activity_bar,
    replay_screen_output,
    rich_fragments,
    shortcut_fragments,
    status_prefix,
    strip_stale_attachments,
    unambiguous_completion,
)
from penna.cli.screen.transcript import (
    Fragments,
    Transcript,
    TranscriptSink,
    output_encoding,
)
from penna.cli.spinner import SpinnerSpec
from penna.cli.term import (
    DECRQM_SYNC,
    SyncOutput,
    flag_cells,
    flush_stdio,
    is_vt_output,
    parse_sync_reply,
    set_flag_cells,
    supports_sync,
    sync_override,
)
from penna.cli.theme import no_color_enabled
from penna.cli.tui_state import (
    AppStateStore,
    Focus,
    focus_of,
    unseen,
)
from penna.config.primitives import env_raw

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import ModuleType
    from typing import TextIO

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.layout import ConditionalContainer, Layout, Window
    from prompt_toolkit.output import Output
    from rich.console import Console
    from rich.text import Text

    from penna.cli.ask_form import QuestionForm
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.history import PennaHistory
    from penna.cli.panels.btw import BtwOverlayState
    from penna.cli.screen.overlays import DraftItemLike
    from penna.cli.tui_state import Choice
    from penna.utils import events as ev
    from penna.utils.attachments import PromptInput, UserAttachment

__all__ = [
    "BUSY_LINGER_S",
    "CHOICE_GUARD_S",
    "CHOICE_PLACEHOLDER",
    "DIGEST_POLL_S",
    "FRAME_S",
    "IDLE_POLL_S",
    "INTERRUPT_HINT",
    "NOTICE_TTL_S",
    "SHORTCUTS",
    "SHUTDOWN_NOTICE",
    "SPINNER",
    "STATUS_IDLE_S",
    "STATUS_TTL_S",
    "TICK_S",
    "FullScreen",
    "detach_win32_input_handle",
    "install_safe_win32_handles",
]

CHOICE_GUARD_S = 0.5
STATUS_TTL_S = 0.4
STATUS_IDLE_S = 5.0
NOTICE_TTL_S = 4.0
FRAME_S = 1 / 30
TICK_S = COALESCED_TICK_S
IDLE_POLL_S = 0.5
BUSY_LINGER_S = 1.0
_DIRTY_REGIONS = ("status", "footer", "tasks", "activity", "panel", "transcript")
SPINNER = "·◇◈◆❖"
INTERRUPT_HINT = "Esc 中斷"
_INTERRUPTIBLE = frozenset({Focus.AUTOCOMPLETE, Focus.RUNNING, Focus.COMPOSER})
SHUTDOWN_NOTICE = "正在收尾…再按 Ctrl+C 立即強制結束"
CHOICE_PLACEHOLDER = "(type something)"

_AppT = TypeVar("_AppT")


class _PromptHistoryAdapter(History):
    """Bridge PennaHistory to prompt_toolkit's History ABC without eager import coupling."""

    def __init__(self, inner: PennaHistory) -> None:
        super().__init__()
        self._inner = inner

    @property
    def count(self) -> int:
        return self._inner.count

    @property
    def limit(self) -> int:
        return self._inner.limit

    async def load(self) -> AsyncGenerator[str, None]:
        async for item in self._inner.load():
            yield item

    def get_strings(self) -> list[str]:
        return self._inner.get_strings()

    def load_history_strings(self) -> Iterable[str]:
        return self._inner.load_history_strings()

    def store_string(self, string: str) -> None:
        self._inner.store_string(string)

    def append_string(self, string: str) -> None:
        self._inner.append_string(string)

    def record(self, text: str) -> bool:
        return self._inner.record(text)


def _as_pt_history(history: History | PennaHistory) -> History:
    if isinstance(history, History):
        return history
    return _PromptHistoryAdapter(history)


class _TranscriptTextIO(io.StringIO):
    """IO[str]-compatible stream adapter forwarding Rich Console writes to TranscriptSink."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, sink: TranscriptSink) -> None:
        super().__init__()
        self._sink = sink
        self.encoding = sink.encoding
        self.errors = sink.errors

    def write(self, s: str) -> int:
        return self._sink.write(s)

    def flush(self) -> None:
        self._sink.flush()

    def isatty(self) -> bool:
        return self._sink.isatty()

    def fileno(self) -> int:
        return self._sink.fileno()

    def writable(self) -> bool:
        return self._sink.writable()


class FullScreen:
    def __init__(self, *, commands: list[tuple[str, str]] | None = None, workdir: Path | None = None,
                 history: History | PennaHistory | None = None, input: Input | None = None, output: Output | None = None, mouse: bool = True,
                 guard_s: float = CHOICE_GUARD_S, clock: Callable[[], float] = time.monotonic,
                 defer_completion: bool = False, boot: BootstrapState | None = None,
                 spinner_spec: SpinnerSpec | None = None,
                 editor_command: str | Sequence[str] | None = None,
                 editor_runner: Callable[[list[str]], object] | None = None) -> None:
        install_vt_parser_guard()
        if output is None:
            from prompt_toolkit.output import create_output
            output = create_output(stdout=sys.stdout)
        self.output = output
        self._vt = is_vt_output(output)
        self.sync = SyncOutput(output) if self._vt else None
        self._sync_override = sync_override()
        if self.sync is not None and self._sync_override:
            self.sync.enabled = True
        self._sync_query_pending = self.sync is not None and self._sync_override is None
        self._kitty_pending = self._vt and env_raw("PENNA_KITTY_KEYS", "1") != "0"
        self._kitty_on = False
        self._prev_key_hook: Callable[[str], None] | None = None
        cells = flag_cells()
        if cells is not None:
            set_flag_cells(cells)
        size = output.get_size()
        self.transcript = Transcript(width=size.columns, height=size.rows)
        self.ui = UiContext(boot, AppStateStore(), self.transcript)
        self.ui.store.listen(self._request_frame)
        self.sink = TranscriptSink(self)
        self._console: Console | None = None
        self._status_con: Console | None = None
        self._status_fn: Callable[[], Text | None] | None = None
        self.on_submit: Callable[[str | PromptInput | DeferredEchoPrompt | None], None] | None = None
        self._pending: list[str | PromptInput | DeferredEchoPrompt | None] = []
        self.on_interrupt: Callable[[], bool] | None = None
        self.on_cycle_mode: Callable[[], str] | None = None
        self.on_toggle_expand: Callable[[], object] | None = None
        self.get_last_assistant_text: Callable[[], str | None] | None = None
        self.on_open_activity_viewer: Callable[..., PanelLike | None] | None = None
        self.on_clear_transcript: Callable[[], None] | None = None
        self.on_reset_footer: Callable[[], None] | None = None
        self.on_rewind: Callable[[], None] | None = None
        self.on_force_exit: Callable[[], None] | None = None
        self.live_background_count: Callable[[], int] | None = None
        self._confirm_exit_count: int | None = None
        self._confirm_exit_forced = False
        self.forced_exit_requested = False
        self.starting_up = False
        self._render_paused = 0
        self._cancel_started_at: float | None = None
        self._cancel_escalated = False
        self._shutting_down = False
        self._terminal_restored = False
        self._replayed = False
        self._saved_streams: tuple[TextIO, TextIO] | None = None
        self.status_reserved_cells: int = 0
        self._mouse_enabled = bool(mouse)
        self.waiting: Callable[[], tuple[list[str], list[str]]] = lambda: ([], [])
        self._default_waiting: Callable[[], tuple[list[str], list[str]]] | None = None
        self.waiting_ordered: Callable[[], list[tuple[str, str]]] | None = None
        self.take_back: Callable[[], str | None] = lambda: None
        self.is_idle: Callable[[], bool] = lambda: True
        self.mode_fn: Callable[[], str] | None = None
        self.guard_s = guard_s
        self.clock = clock
        self.question: Question | None = None
        self.panel: PanelLike | None = None
        self.btw: BtwOverlayState | None = None
        self._panel_done: asyncio.Future[bool] | None = None
        self._panel_bound = False
        self._form_bound = False
        self._notice = ""
        self._notice_until: float | None = None
        self.closed = False
        self._exit_requested = False
        self._ask_lock = asyncio.Lock()
        self._deferred_approvals = 0
        self._approval_ready: asyncio.Event | None = None
        self._approval_grants = 0
        self._swapping_draft = False
        self._saved_draft_nonempty = False
        self._writes = 0
        self._dirty: set[str] = set(_DIRTY_REGIONS)
        self._dirty_epoch: dict[str, int] = {r: 0 for r in _DIRTY_REGIONS}
        self._status_cache: tuple[float, int, int, Fragments] = (-1e9, -1, 0, [])
        self.activity_digest_fn: Callable[[], object] | None = None
        self._last_activity_digest: object = None
        self._footer_fn: Callable[[int, str | None, bool], list[Text]] | None = None
        self.footer_selectable_fn: Callable[[str | None, bool], list[object]] | None = None
        self.footer_next_expiry_fn: Callable[[], float | None] | None = None
        self._footer_sel: str | None = None
        self._footer_order: list[str] = []
        self._footer_cache: tuple[int, str | None, bool, int, Fragments] | None = None
        self._footer_visible_rows: int = 0
        self._task_fn: Callable[[int], list[Text]] | None = None
        self.task_collapse_due_fn: Callable[[], float | None] | None = None
        self.show_tasks = True
        self._task_cache: tuple[int, int, Fragments] | None = None
        self._status_drawn: Fragments | None = None
        self._last_write = -1e9
        self._last_frame = -1e9
        self._frame_timer: asyncio.TimerHandle | None = None
        self._rendered_writes = 0
        self._ticker: asyncio.Task[None] | None = None
        self._spin = 0
        self.spinner_spec: SpinnerSpec = spinner_spec or SpinnerSpec()
        self.editor_command: str | Sequence[str] | None = editor_command
        self.editor_runner: Callable[[list[str]], object] | None = editor_runner
        self._last_esc: float = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

        self._commands = list(commands or [])
        self._workdir = os.fspath(workdir) if workdir else os.getcwd()
        self.read_denied: Callable[[], Callable[[Path], bool] | None] | None = None
        self.is_remote: bool = False
        self._completer_obj: Completer | None = None
        # Defer completion until set_commands: first completer build imports input_layer, deadlocking on the import lock while cli.app loads in a background thread.
        self._completion_deferred = defer_completion
        search = SearchToolbar(text_if_not_searching="")
        # Never set read_only during choice menus: emacs n/N///? bindings on read-only buffers override option hotkeys (breaking [n] deny).
        self.input_area = TextArea(
            multiline=True,
            wrap_lines=True,
            prompt=lambda: FormattedText(self._prompt_fragments()),
            history=_as_pt_history(history) if history is not None else None,
            search_field=search,
            completer=DynamicCompleter(self._completer),
            complete_while_typing=Condition(lambda: self.question is None),
            height=Dimension(min=1, max=10),
            dont_extend_height=True,
        )
        # Panel/form text fields focus a hidden window; mirror the caret here so CJK IME composition windows track it.
        self._output_window = caret_window(
            OutputControl(self),
            lambda: self._panel_field[0] if self._panel_field is not None else None,
        )
        self._panel_field: tuple[Window, ConditionalContainer] | None = None
        self.form: QuestionForm | None = None
        self._form_fields: list[tuple[Window, ConditionalContainer]] = []
        self._form_done: asyncio.Future[object] | None = None
        self._form_quiet = 0.0
        self.show_shortcuts = False
        self._pastes: dict[str, str] = {}
        self._paste_count = 0
        self._attachments: dict[str, UserAttachment] = {}
        self._attachment_count = 0
        self._completion_control = CompletionMenuControl(self)
        showing_completion = Condition(lambda: self.question is None and menu_open(self.input_area.buffer))
        self.memory_activity_fn: Callable[[], list[tuple[str, str]]] | None = None
        self.memory_activity_labels_fn: Callable[[], Sequence[str]] | None = None

        def _render_activity() -> Fragments:
            state = self.ui.store.get()
            mem_labels = (
                self.memory_activity_labels_fn()
                if self.memory_activity_labels_fn is not None and can_consolidate_memory_activity(state)
                else ()
            )
            return render_activity_bar(
                width=self.transcript.width, state=state, spin=self._spin, spec=self.spinner_spec,
                encoding=output_encoding(self.output, self._console), now=self.clock(),
                interruptible=self.focus() in _INTERRUPTIBLE, interrupt_hint=INTERRUPT_HINT,
                memory_labels=mem_labels,
            )

        def _render_memory_activity() -> FormattedText:
            if (
                self.memory_activity_labels_fn is not None
                and can_consolidate_memory_activity(self.ui.store.get())
                and self.memory_activity_labels_fn()
            ):
                return FormattedText([])
            return FormattedText(self.memory_activity_fn() if self.memory_activity_fn is not None else [])

        layout = build_screen_layout(
            self,
            output_window=self._output_window,
            search=search,
            completion_control=self._completion_control,
            showing_completion=showing_completion,
            render_activity=_render_activity,
            render_memory_activity=_render_memory_activity,
        )
        self._kb: KeyBindings = build_key_bindings(self)
        self.app: Application[object] = Application(
            layout=layout,
            key_bindings=self._kb,
            full_screen=True,
            mouse_support=Condition(lambda: self._mouse_enabled),
            input=input,
            output=self.sync if self.sync is not None else output,
            color_depth=ColorDepth.DEPTH_1_BIT if no_color_enabled() else None,
        )
        install_safe_win32_handles(self.app.input)
        renderer_reset = self.app.renderer.reset
        renderer_render = self.app.renderer.render

        def render_if_live(app: Application[_AppT], layout: Layout, is_done: bool = False) -> None:
            if self._terminal_restored:
                return
            ok = False
            try:
                renderer_render(app, layout, is_done=is_done)
                ok = True
            finally:
                if not ok and self.sync is not None:
                    self.sync.flush()

        def reset_then_leave(_scroll: bool = False, leave_alternate_screen: bool = True) -> None:
            # Pop kitty protocol before leaving alt screen (exit or Ctrl+L): main/alt stacks are separate, so popping after pops main; re-enable next frame if not exiting.
            if self._terminal_restored and leave_alternate_screen:
                return
            leaving = leave_alternate_screen and self.app.renderer._in_alternate_screen
            if self._kitty_on and leaving:
                self._kitty_on = False
                self.output.write_raw(KITTY_KEYS_OFF)
                self._kitty_pending = not self._exiting()
            renderer_reset(_scroll, leave_alternate_screen=leave_alternate_screen)

        setattr(self.app.renderer, "render", render_if_live)
        setattr(self.app.renderer, "reset", reset_then_leave)
        self.app.timeoutlen = self.app.ttimeoutlen = ESC_TIMEOUT_S
        self._armed: tuple[str, float] | None = None
        self.app.before_render += self._on_render_start
        if self.sync is not None:
            self.app.before_render += self.sync.begin
        self.app.after_render += self._on_frame
        self.input_area.buffer.on_text_changed += self._drop_notice
        self.input_area.buffer.on_text_changed += self._prune_stale_attachments
        self.input_area.buffer.on_text_changed += self._on_draft_changed

    def _on_loop(self, fn: Callable[..., object], *args: object) -> bool:
        """Marshal calls from background threads onto the UI event loop; return True if deferred."""
        if self._loop is not None and self._thread_id is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(fn, *args)
            except RuntimeError:
                pass
            return True
        return False

    def _invalidate_if_live(self) -> None:
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()

    @property
    def console(self) -> Console:
        if self._console is None:
            self._console = build_rich_console(
                _TranscriptTextIO(self.sink),
                width=self.transcript.width,
                height=self.output.get_size().rows,
            )
        return self._console

    @property
    def _status_console(self) -> Console:
        if self._status_con is None:
            self._status_con = build_rich_console(io.StringIO(), width=self.transcript.width)
        return self._status_con

    def set_spinner_spec(self, spec: SpinnerSpec) -> None:
        self.spinner_spec = spec
        if spec.reduced_motion or spec.visual == "minimal":
            self._spin = 0
        self._invalidate_if_live()

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._commands = list(commands)
        self._completer_obj = None
        if self._completion_deferred:
            self._completion_deferred = False
            self._complete_draft()

    def _complete_draft(self) -> None:
        buf = self.input_area.buffer
        if buf.text and self.question is None and not self._completion_deferred and self.app.is_running:
            with set_app(self.app):
                buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))

    def _completer(self) -> Completer | None:
        if self.question is not None or self._completion_deferred:
            return None
        if self._completer_obj is None:
            from pathlib import Path

            from penna.cli.completion import make_completer
            self._completer_obj = make_completer(self._commands, Path(self._workdir),
                                                 lambda: self.read_denied() if self.read_denied else None,
                                                 is_remote=lambda: self.is_remote)
        return self._completer_obj

    def set_history(self, history: History | PennaHistory) -> None:
        buf = self.input_area.buffer
        buf.history = _as_pt_history(history)
        record = getattr(history, "record", None)
        if callable(record):
            for line in self._pending:
                if isinstance(line, str):
                    record(line)
                elif line is not None and line.text.strip():
                    record(line.text)
        buf.reset(document=buf.document)
        if self.app.is_running:
            buf.load_history_if_not_yet_loaded()
            self.app.invalidate()
            self._complete_draft()

    def has_draft(self) -> bool:
        return self._saved_draft_nonempty or bool(self.input_area.buffer.text.strip()) or bool(self._attachments)

    def take_pending(self) -> list[str | PromptInput | DeferredEchoPrompt | None]:
        pending, self._pending = self._pending, []
        return pending

    @property
    def notice(self) -> str:
        return self._notice

    @notice.setter
    def notice(self, value: str) -> None:
        self._notice = value
        self._notice_until = (self.clock() + NOTICE_TTL_S) if value else None

    @property
    def status_fn(self) -> Callable[[], Text | None] | None:
        return self._status_fn

    @status_fn.setter
    def status_fn(self, fn: Callable[[], Text | None] | None) -> None:
        self._status_fn = fn
        self.mark_dirty("status")

    @property
    def footer_fn(self) -> Callable[[int, str | None, bool], list[Text]] | None:
        return self._footer_fn

    @footer_fn.setter
    def footer_fn(self, fn: Callable[[int, str | None, bool], list[Text]] | None) -> None:
        self._footer_fn = fn
        self.mark_dirty("footer")

    @property
    def task_fn(self) -> Callable[[int], list[Text]] | None:
        return self._task_fn

    @task_fn.setter
    def task_fn(self, fn: Callable[[int], list[Text]] | None) -> None:
        self._task_fn = fn
        self.mark_dirty("tasks")

    def mark_dirty(self, *regions: str) -> None:
        """Mark UI regions dirty, bump their dirty epochs, clear region caches, and schedule a coalesced frame."""
        if self._on_loop(self.mark_dirty, *regions):
            return
        for region in (regions or _DIRTY_REGIONS):
            self._dirty.add(region)
            self._dirty_epoch[region] = self._dirty_epoch.get(region, 0) + 1
            if region == "status":
                self._status_cache = (-1e9, -1, 0, [])
            elif region == "footer":
                self._footer_cache = None
            elif region == "tasks":
                self._task_cache = None
        self._request_frame()

    def write(self, text: str) -> None:
        if self._on_loop(self.write, text):
            return
        self.transcript.write(text)
        if not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    def put_card(self, key: str, text: Text) -> None:
        if self._on_loop(self.put_card, key, text):
            return
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        if self.transcript.put_block(key, cap.get() + "\n") and not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    def _set_swapping_draft(self, swapping: bool) -> None:
        self._swapping_draft = swapping

    def clear_transcript(self) -> None:
        """/clear: reset visible transcript, cards, footer selection, and trigger optimistic redraw."""
        if not self._on_loop(self.clear_transcript):
            clear_screen_transcript(self)

    def prefill_draft(self, text: str) -> None:
        """Refill the composer with an earlier prompt for editing without auto-submitting."""
        if self._on_loop(self.prefill_draft, text):
            return
        apply_prefill_text(self.input_area.buffer, text, self.collapse_known_pastes, self._set_swapping_draft, self._on_draft_changed)
        self.app.invalidate()

    def restore_draft_or_notice(self, drained: Sequence[str | DraftItemLike]) -> None:
        """Restore the last drained prompt (and its attachments) when composer is empty, or show a notice."""
        if self._on_loop(self.restore_draft_or_notice, list(drained)):
            return
        notice = apply_restore_draft(
            self.input_area.buffer,
            drained,
            self.collapse_known_pastes,
            self._set_swapping_draft,
            self._on_draft_changed,
            attach_fn=lambda items: self.attach_items(items, insert_markers=False),
        )
        if notice is not None:
            self.notice = notice
        if drained:
            self.app.invalidate()

    @property
    def _request_running(self) -> bool:
        return not self.is_idle()

    @contextmanager
    def suspend_frames(self) -> Iterator[None]:
        """Pause intermediate frame scheduling so batch writes render in one coalesced frame."""
        self._render_paused += 1
        try:
            yield
        finally:
            self._render_paused = max(0, self._render_paused - 1)

    def flush_now(self) -> None:
        """Cancel the throttle timer and immediately invalidate the screen for optimistic clear."""
        if self._on_loop(self.flush_now):
            return
        if self._render_paused > 0:
            return
        timer, self._frame_timer = self._frame_timer, None
        if timer is not None:
            timer.cancel()
        self._invalidate_if_live()

    def _request_frame(self) -> None:
        if (self._render_paused > 0 or self._frame_timer is not None or self._loop is None
                or self.closed or not self.app.is_running):
            return
        wait = self._last_frame + FRAME_S - time.monotonic()
        if wait <= 0:
            self.app.invalidate()
            return
        try:
            self._frame_timer = self._loop.call_later(wait, self._fire_frame)
        except RuntimeError:
            pass

    def _fire_frame(self) -> None:
        self._frame_timer = None
        self.app.invalidate()

    def _on_render_start(self, _app: Application[_AppT]) -> None:
        self._rendered_writes = self._writes

    def _on_frame(self, _app: Application[_AppT]) -> None:
        self._last_frame = time.monotonic()
        if self._kitty_pending and not self.closed and not self._exiting():
            self._kitty_pending = False
            self._kitty_on = True
            self.output.write_raw(KITTY_KEYS_ON)
            self.output.flush()
        if self._sync_query_pending and not self.closed and not self._exiting():
            self._sync_query_pending = False
            self.output.write_raw(DECRQM_SYNC)
            self.output.flush()
        if self._ticker is None and not self.closed:
            self._ticker = self.app.create_background_task(self._tick())
        if self._writes != self._rendered_writes:
            return
        timer, self._frame_timer = self._frame_timer, None
        if timer is not None:
            timer.cancel()

    def _task_fragments(self) -> Fragments:
        frags, self._task_cache, touched = compute_task_bar(
            task_fn=self._task_fn, show_tasks=self.show_tasks, width=self.transcript.width,
            epoch=self._dirty_epoch.get("tasks", 0), cache=self._task_cache, console=self._status_console,
        )
        if touched:
            self._dirty.discard("tasks")
        return frags

    @property
    def in_footer(self) -> bool:
        return self._footer_sel is not None

    def _footer_pause_fade(self) -> bool:
        return self.panel is not None

    def _footer_selectable(self) -> list[object]:
        return footer_selectable_rows(self)

    def _resolve_footer_sel(self) -> str | None:
        return resolve_footer_sel_for_screen(self)

    def _select_footer(self, sel: str | None) -> None:
        select_footer_for_screen(self, sel)

    def _footer_fragments(self) -> Fragments:
        frags, visible_rows, self._footer_cache, touched = compute_footer_bar(
            footer_fn=self._footer_fn, width=self.transcript.width, sel=self._footer_sel,
            pause_fade=self._footer_pause_fade(), epoch=self._dirty_epoch.get("footer", 0),
            cache=self._footer_cache, resolve_sel=self._resolve_footer_sel, console=self._status_console,
        )
        if visible_rows is not None:
            self._footer_visible_rows = visible_rows
        if touched:
            self._dirty.discard("footer")
        return frags

    def open_activity_viewer(self, *, initial_id: str | None = None, initial_subview: str = "list", single_item: bool = False) -> bool:
        """Open the background activity viewer or a single-item subagent transcript view."""
        return open_activity_viewer_panel(self, initial_id=initial_id, initial_subview=initial_subview, single_item=single_item)

    async def _tick(self) -> None:
        busy = False
        last_footer_sec = int(self.clock())
        last_spin_at = self.clock()
        last_digest_at = -1e9
        while True:
            panel_open = self.panel is not None
            live_panel = panel_open and getattr(self.panel, "live", False)
            spec = self.spinner_spec
            animate_spinner = (
                not panel_open
                and self.ui.store.get().activity is not None
                and not spec.reduced_motion
                and spec.visual != "minimal"
            )
            dock_active = not panel_open and self.footer_fn is not None and self._footer_visible_rows > 0
            sleep_s = compute_tick_sleep(
                panel_open=panel_open,
                live_panel=live_panel,
                busy=busy,
                dock_active=dock_active,
                animate_spinner=animate_spinner,
                interval_ms=spec.interval_ms,
                idle_poll_s=IDLE_POLL_S,
            )
            await asyncio.sleep(sleep_s)
            try:
                now = self.clock()
                sec = int(now)
                if self.panel is not None:
                    busy = False
                    if getattr(self.panel, "live", False):
                        self._request_frame()
                    continue
                was, busy = busy, self._status_fn is not None and (
                    self._request_running or time.monotonic() - self._last_write < BUSY_LINGER_S
                )
                if busy or was:
                    self._refresh_status(force=busy != was)
                spec = self.spinner_spec
                animate_now = (
                    self.ui.store.get().activity is not None
                    and not spec.reduced_motion
                    and spec.visual != "minimal"
                )
                if animate_now:
                    interval_s = max(0.06, min(0.5, spec.interval_ms / 1000.0))
                    if now - last_spin_at >= interval_s - 1e-6:
                        self._spin += 1
                        last_spin_at = now
                        self._request_frame()
                else:
                    last_spin_at = now

                last_footer_sec, last_digest_at = self._poll_activity_and_dock(now, sec, last_footer_sec, last_digest_at)

                if self.task_collapse_due_fn is not None:
                    due = self.task_collapse_due_fn()
                    if due is not None and now >= due:
                        self.mark_dirty("tasks", "status")

                if (
                    self._notice_until is not None
                    and now >= self._notice_until
                    and not self._shutting_down
                    and self._confirm_exit_count is None
                ):
                    self.notice = ""
                    self._notice_until = None
                    self._request_frame()
            except Exception:  # noqa: BLE001 - isolate background tick callback errors
                logger.debug("status tick failed", exc_info=True)

    def _poll_activity_and_dock(self, now: float, sec: int, last_footer_sec: int, last_digest_at: float) -> tuple[int, float]:
        dirty_regions, self._last_activity_digest, last_footer_sec, last_digest_at = poll_activity_and_dock_step(
            now=now, sec=sec, last_footer_sec=last_footer_sec, last_digest_at=last_digest_at,
            last_activity_digest=self._last_activity_digest, activity_digest_fn=self.activity_digest_fn,
            dock_now=self.footer_fn is not None and self._footer_visible_rows > 0,
            footer_next_expiry_fn=self.footer_next_expiry_fn,
        )
        if dirty_regions:
            self.mark_dirty(*dirty_regions)
        return last_footer_sec, last_digest_at

    def _refresh_status(self, force: bool = False) -> None:
        if self._status_fn is None or self.panel is not None:
            return
        prefix, prefix_cells = self._status_prefix()
        at, _, cached_reserved, frags = self._status_cache
        if force or cached_reserved != prefix_cells or time.monotonic() - at >= STATUS_TTL_S:
            frags = self._compute_status(prefix_cells)
        out = [*prefix, *frags] if prefix else frags
        if out != self._status_drawn:
            self._request_frame()

    def resize(self, width: int, height: int) -> None:
        if width != self.transcript.width:
            for console in (self._console, self._status_con):
                if console is not None:
                    console.width = width
            self.mark_dirty("status", "footer", "tasks")
        self.transcript.resize(width, height)
        self._clear_unseen()

    def scroll(self, rows: int) -> None:
        self.transcript.scroll(rows)
        self._clear_unseen()
        self.app.invalidate()

    def scroll_to_top(self) -> None:
        self.transcript.scroll_to_top()
        self._clear_unseen()
        self.app.invalidate()

    def scroll_to_bottom(self) -> None:
        self.transcript.scroll_to_bottom()
        self._clear_unseen()
        self.app.invalidate()

    def _clear_unseen(self) -> None:
        if self.ui.store.get().unseen_output and self.transcript.at_bottom():
            self.ui.store.update(unseen(False))

    def _drop_notice(self, _buf: Buffer) -> None:
        self._armed = None
        self._notice = ""
        self._notice_until = None
        self.show_shortcuts = False

    def _prune_stale_attachments(self, buf: Buffer) -> None:
        if self._swapping_draft or self.question is not None or not self._attachments:
            return
        strip_stale_attachments(buf.text, self._attachments)

    @staticmethod
    def _attachments_ui() -> ModuleType:
        import penna.cli.screen.attachments as attachments_ui

        return attachments_ui

    def try_attach_dropped_paths(self, text: str) -> bool:
        """Convert pasted terminal drag-and-drop file paths into composer attachment chips."""
        return bool(self._attachments_ui().try_attach_dropped_paths(self, text))

    def attach_items(
        self,
        items: Sequence[UserAttachment],
        *,
        insert_markers: bool = True,
    ) -> list[str]:
        """Register validated attachments as composer chips and optionally insert markers into the buffer."""
        result: list[str] = self._attachments_ui().attach_items(self, items, insert_markers=insert_markers)
        return result

    def clear_attachments(self) -> int:
        """Remove all pending attachment markers from the composer buffer and internal map."""
        return int(self._attachments_ui().clear_attachments(self))

    def _has_attachments_only(self) -> bool:
        return bool(self._attachments_ui().has_attachments_only(self)) if self._attachments else False

    def _on_draft_changed(self, _buf: Buffer) -> None:
        return

    def _wake_deferred_approvals(self) -> None:
        if self._approval_ready is not None:
            self._approval_ready.set()

    def _should_defer_approval(self, *, defer_when_drafting: bool) -> bool:
        if self.panel is not None or self._footer_sel is not None:
            return True
        return bool(defer_when_drafting)

    async def wait_for_approval_slot(self, *, defer_when_drafting: bool = False) -> None:
        """Defer approvals behind open panels/footer selection or background requests until Alt+A."""
        await wait_for_approval_slot_impl(self, defer_when_drafting=defer_when_drafting)

    def open_deferred_approval(self) -> bool:
        """Alt+A / /approve: release one deferred background permission prompt without losing draft."""
        if self._deferred_approvals <= 0:
            return False
        self._approval_grants += 1
        self._wake_deferred_approvals()
        self.invalidate_status()
        self.app.invalidate()
        return True

    def _collapse_paste(self, text: str) -> str:
        mark, self._paste_count = collapse_paste(text, self._pastes, self._paste_count)
        return mark

    def expand_pastes(self, text: str) -> str:
        return expand_pastes(text, self._pastes)

    def collapse_known_pastes(self, text: str) -> str:
        return collapse_known_pastes(text, self._pastes)

    def _shortcut_fragments(self) -> Fragments:
        return shortcut_fragments(self.transcript.width, SHORTCUTS)

    def focus(self) -> Focus:
        return focus_of(panel=self.panel is not None, searching=self.app.layout.is_searching,
                        asking=self.question is not None or self.form is not None,
                        completing=menu_open(self.input_area.buffer),
                        running=self._request_running)

    def _picking(self) -> bool:
        q = self.question
        return q is not None and bool(q.choices) and not q.free_mode

    def _prompt_fragments(self) -> Fragments:
        return prompt_fragments(
            question=self.question,
            starting_up=self.starting_up,
            input_text=self.input_area.text,
            has_form=self.form is not None,
            encoding=output_encoding(self.output, self._console),
        )

    def _rule_fragments(self) -> Fragments:
        return compose_rule_fragments(transcript=self.transcript, state=self.ui.store.get(), buf=self.input_area.buffer)

    def _hint_fragments(self) -> Fragments:
        return compose_hint_fragments(
            notice=self.notice, starting_up=self.starting_up, has_status=self._status_fn is not None,
            in_footer=self._footer_sel is not None, focus=self.focus(), empty_input=not self.input_area.text,
            footer_visible_rows=self._footer_visible_rows, footer_selectable_fn=self.footer_selectable_fn,
            get_footer_selectable=self._footer_selectable, live_background_count=self.live_background_count,
        )

    def _choice_fragments(self) -> Fragments:
        return choice_fragments(self.question, max(3, self.output.get_size().rows - 9))

    def _editing_field(self) -> bool:
        if self.panel is not None:
            return bool(self.panel.editing)
        if self.form is not None:
            return bool(self.form.on_text_row)
        q = self.question
        return q is not None and (not q.choices or q.free_mode)

    def _status_prefix(self) -> tuple[Fragments, int]:
        return status_prefix(self._mouse_enabled)

    def invalidate_status(self) -> None:
        self.mark_dirty("status", "footer")
        self._refresh_status(force=True)

    def _compute_status(self, reserved_cells: int | None = None) -> Fragments:
        now = time.monotonic()
        if reserved_cells is None:
            _, reserved_cells = self._status_prefix()
        self.status_reserved_cells = reserved_cells
        failed = False
        try:
            text = self._status_fn() if self._status_fn is not None else None
        except Exception:  # noqa: BLE001 - isolate user status callback errors
            text = None
            failed = True
        frags = rich_fragments(self._status_console, text) if text is not None else []
        cache_at = (now + STATUS_IDLE_S) if failed else now
        self._status_cache = (cache_at, self._writes, reserved_cells, frags)
        return frags

    def toggle_select_mode(self) -> bool:
        """F2: toggle terminal native selection mode by disabling or enabling mouse capture."""
        self._mouse_enabled, self.notice = apply_select_mode_toggle(self.app, not self._mouse_enabled, Condition(lambda: self._mouse_enabled))
        self.invalidate_status()
        self.app.invalidate()
        return not self._mouse_enabled

    def copy_last_response(self) -> bool:
        """F3: copy the last assistant response to the clipboard (falling back to OSC 52)."""
        text = self.get_last_assistant_text() if self.get_last_assistant_text is not None else None
        ok, notice = copy_response_with_notice(text, self.app.output)
        self.notice = notice
        self.app.invalidate()
        return ok

    def _status_fragments(self) -> Fragments:
        prefix, prefix_cells = self._status_prefix()
        self.status_reserved_cells = prefix_cells
        if self._status_fn is None:
            self._status_drawn = prefix
            return prefix
        at, seen, cached_reserved, frags = self._status_cache
        age = time.monotonic() - at
        if cached_reserved != prefix_cells or (age >= STATUS_TTL_S and (seen != self._writes or age >= STATUS_IDLE_S)):
            frags = self._compute_status(prefix_cells)
        out = [*prefix, *frags] if prefix else frags
        self._status_drawn = out
        self._dirty.discard("status")
        return out

    def _form_held(self, _data: str) -> bool:
        now = self.clock()
        if now - self._form_quiet < self.guard_s:
            self._form_quiet = now
            return True
        return False

    def _after_form_key(self, _event: KeyPressEvent, form: QuestionForm) -> None:
        if form.done:
            if self._form_done is not None and not self._form_done.done():
                self._form_done.set_result(None)
        else:
            self._focus_form()

    def _focus_form(self) -> None:
        focus_form_window(self)

    def _focus_panel(self, editing: bool) -> None:
        focus_panel_window(self, editing)

    def _settled(self) -> bool:
        q = self.question
        if q is None:
            return True
        now = self.clock()
        if now - q.quiet_since < self.guard_s:
            q.quiet_since = now
            return False
        return True

    def _commit_completion(self, chosen: Completion, *, submit_if_command: bool) -> None:
        commit_completion_choice(self, chosen, submit_if_command=submit_if_command)

    @staticmethod
    def _unambiguous(buf: Buffer, completions: list[Completion]) -> Completion | None:
        return unambiguous_completion(buf, completions)

    def _submit(self) -> None:
        self._attachments_ui().submit_composer_input(self)

    def echo_prompt(self, text: str) -> None:
        shown = self.collapse_known_pastes(text)
        self.console.print(format_echo_prompt(shown, self.console.encoding), soft_wrap=True)

    def _deliver(self, line: str | PromptInput | DeferredEchoPrompt | None) -> None:
        if self.on_submit is not None:
            self.on_submit(line)
        else:
            self._pending.append(line)

    def _pick(self, index: int) -> None:
        pick_active_choice(self, index)

    def _answer(self, value: str, shown: str) -> None:
        answer_active_question(self, value, shown)

    def _fail_question(self) -> None:
        fail_active_question(self)

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        return await self._ask(Question(prompt=prompt, default=default))

    async def ask_choice(self, prompt: str, choices: list[Choice], *, default: str | None = None,
                         allow_free_text: bool = False,
                         on_highlight: Callable[[Choice], None] | None = None) -> str:
        return await self._ask(build_choice_question(prompt, choices, default=default, allow_free_text=allow_free_text, on_highlight=on_highlight))

    async def _ask(self, q: Question) -> str:
        return await run_ask_question(self, q)

    async def open_panel(self, panel: PanelLike) -> bool:
        return await run_open_panel(self, panel, ensure_panel_bindings)

    async def ask_form(self, form: QuestionForm) -> list[ev.QuestionAnswer]:
        return await run_ask_form(self, form, ensure_form_bindings)

    def set_btw_overlay(self, overlay: BtwOverlayState | None) -> None:
        """Show, replace, or clear the ephemeral /btw overlay without touching _ask_lock."""
        if self._on_loop(self.set_btw_overlay, overlay):
            return
        prev = self.btw
        if prev is not None and prev is not overlay and prev.is_active:
            prev.cancel()
        self.btw = overlay
        self._invalidate_if_live()

    def refresh_btw_overlay(self) -> None:
        """Schedule a coalesced redraw for live /btw streaming deltas."""
        if self._on_loop(self.refresh_btw_overlay):
            return
        self._request_frame()

    def dismiss_btw(self) -> bool:
        """Dismiss a finished /btw overlay cleanly without leaving clutter in the transcript."""
        overlay = self.btw
        if overlay is None or overlay.is_active:
            return False
        self.btw = None
        self._invalidate_if_live()
        return True

    def handle_btw_escape(self) -> bool:
        """Cancel an active /btw (leaving the main turn untouched) or dismiss a finished overlay."""
        handled, notice = handle_btw_overlay_escape(self.btw)
        if not handled:
            return False
        self.btw = None
        if notice is not None:
            self.notice = notice
        self._invalidate_if_live()
        return True

    def _btw_fragments(self) -> FormattedText:
        overlay = self.btw
        if overlay is None:
            return FormattedText([])
        return FormattedText(overlay.render_fragments(max(24, self.transcript.width)))

    def _close_panel(self) -> None:
        if self._panel_done is not None and not self._panel_done.done():
            self._panel_done.set_result(True)

    def reset_cancel_state(self) -> None:
        self._cancel_started_at = None
        self._cancel_escalated = False

    def begin_shutdown(self, notice: str = SHUTDOWN_NOTICE) -> None:
        """Enter graceful shutdown and display a notice that Ctrl+C forces exit."""
        self._shutting_down = True
        self._confirm_exit_count = None
        self._confirm_exit_forced = False
        self._armed = None
        self.notice = notice
        self.app.invalidate()

    def _trigger_forced_exit(self) -> None:
        trigger_screen_forced_exit(self)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread_id = threading.get_ident()
        self.ui.store.bind(self._loop)
        saved = sys.stdout, sys.stderr
        self._saved_streams = saved
        sys.stdout = sys.stderr = self.sink
        self._prev_key_hook = keymap._unhandled_hook
        set_unhandled_key_hook(self._on_unhandled_key)

        def pre_run() -> None:
            if self._exit_requested:
                self.app.exit()

        try:
            await self.app.run_async(pre_run=pre_run, handle_sigint=False, set_exception_handler=False)
        finally:
            if self._saved_streams is not None:
                sys.stdout, sys.stderr = self._saved_streams
                self._saved_streams = None
            set_unhandled_key_hook(self._prev_key_hook)
            self.closed = True
            self._wake_deferred_approvals()
            try:
                self._restore_terminal()
            finally:
                cleanup_screen_after_run(self)

    def close(self) -> None:
        self._exit_requested = True
        self._wake_deferred_approvals()
        if self.app.is_running and self.app.future is not None and not self.app.future.done():
            self.app.exit()

    def restore_terminal_now(self, *, replay: bool = True) -> None:
        """Idempotently restore terminal state and optionally replay the transcript before os._exit."""
        self._exit_requested = True
        self.closed = True
        if self._saved_streams is not None:
            sys.stdout, sys.stderr = self._saved_streams
            self._saved_streams = None
        self._restore_terminal()
        if replay:
            self.replay()
        flush_stdio()

    def _exiting(self) -> bool:
        future = self.app.future
        return self._exit_requested or (future is not None and future.done())

    def _on_unhandled_key(self, sequence: str) -> None:
        status = parse_sync_reply(sequence)
        if status is None:
            if self._prev_key_hook is not None:
                self._prev_key_hook(sequence)
        elif self.sync is not None and self._sync_override is None:
            self.sync.enabled = supports_sync(status)

    def _restore_terminal(self) -> None:
        restore_terminal_state(self)

    def replay(self) -> None:
        if self._replayed:
            return
        self._replayed = True
        replay_screen_output(
            output=self.output,
            transcript=self.transcript,
            color_depth=self.app.color_depth,
            is_vt=self._vt,
        )
