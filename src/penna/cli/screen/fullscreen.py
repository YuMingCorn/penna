"""FullScreen prompt_toolkit application controller for Penna CLI."""

from __future__ import annotations

import asyncio
import io
import math
import os
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable

from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.application.current import set_app
from prompt_toolkit.completion import CompleteEvent, DynamicCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, Never
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    HSplit,
    Layout,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar, TextArea

from ...config.defaults import int_constant
from ...config.primitives import env_present, env_raw
from .. import keymap as _keymap
from ..editor import edit_text_in_temp_file
from ..history import mask_command_secrets
from ..keymap import (
    ACTIVITY_VIEWER_LABEL,
    ESC_TIMEOUT_S,
    KITTY_KEYS_OFF,
    KITTY_KEYS_ON,
    SCREEN_ACTION_SHORTCUTS,
    caret_window,
    focus_window,
    hidden_field,
    install_vt_parser_guard,
    menu_open,
    set_unhandled_key_hook,
    strip_continuation,
)
from ..spinner import SpinnerSpec, frame_at, shimmer_fragments
from ..term import (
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
from ..theme import current_theme, no_color_enabled
from ..tui_state import AppStateStore, Focus, focus_of, set_pending_approvals, unseen
from .bindings import build_key_bindings, ensure_form_bindings, ensure_panel_bindings
from .controls import (
    COALESCED_TICK_S,
    HINTS,
    CompletionMenuControl,
    OutputControl,
    Question,
    UiContext,
    WaitingControl,
)
from .transcript import (
    Fragments,
    Transcript,
    TranscriptSink,
    ansi_fragments,
    composer_prompt_prefix,
    cut_cells,
    fmt_elapsed,
    output_encoding,
)

if TYPE_CHECKING:
    from pathlib import Path

    from rich.console import Console
    from rich.text import Text

    from ...runtime import events as ev
    from ..ask_form import QuestionForm
    from ..bootstrap import BootstrapState
    from ..input_layer import Choice

_NO_FIELD = ConditionalContainer(Window(), filter=Never())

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
# ? 打開的快捷鍵說明（輸入框空白時）：兩欄排，再按 ? 或 Esc 關閉，打字也會關掉
SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("Enter", "送出（執行中：排入下個回合邊界）"), ("Alt+Enter / Ctrl+J", "換行（支援的終端機也可用 Shift+Enter）"),
    ("Esc", "關補全 · 中斷 · 清空輸入 · 空白連按兩下回溯"), ("Ctrl+C", "清空輸入 · 中斷 · 按兩次離開"),
    ("Ctrl+G", "用外部編輯器 ($EDITOR) 編輯草稿"),
    ("↑ / ↓", "歷史 · 取回排隊的訊息"), ("Ctrl+R", "搜尋歷史"),
    ("Shift+Tab", "切換模式"), ("Ctrl+O", "展開/收合全部工具輸出"), ("Ctrl+T", "顯示/隱藏任務清單"),
    ("Alt+A", "處理待核准背景權限"),
    ("/", "斜線指令"), ("@", "插入檔案路徑"),
    ("!", "行首 ! 直接執行本機 Shell（輸出注入上下文）"),
    ("PgUp / PgDn", "捲動對話"), ("Ctrl+Home / Ctrl+End", "回到頂部 / 回到底部"),
    ("Ctrl+L", "重畫畫面"),
    ("Ctrl+A / Ctrl+E", "行首 / 行尾（Home / End 亦同）"), ("Ctrl+Shift+A", "全選（支援的終端機；Shift+方向鍵選取）"),
    ("Ctrl+W / Ctrl+U / Ctrl+K", "刪字 / 刪到行首 / 刪到行尾"),
    *SCREEN_ACTION_SHORTCUTS,
)
_INTERRUPTIBLE = frozenset({Focus.AUTOCOMPLETE, Focus.RUNNING, Focus.COMPOSER})   # 這些焦點下 Esc 會中斷請求
SHUTDOWN_NOTICE = "正在收尾…再按 Ctrl+C 立即強制結束"
CHOICE_PLACEHOLDER = "(type something)"


class FullScreen:
    def __init__(self, *, commands: list[tuple[str, str]] | None = None, workdir: Path | None = None,
                 history: Any = None, input: Any = None, output: Any = None, mouse: bool = True,
                 guard_s: float = CHOICE_GUARD_S, clock: Callable[[], float] = time.monotonic,
                 defer_completion: bool = False, boot: BootstrapState | None = None,
                 spinner_spec: SpinnerSpec | None = None,
                 editor_command: str | Sequence[str] | None = None,
                 editor_runner: Callable[[list[str]], Any] | None = None) -> None:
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
        # Shift+Enter 換行要靠 kitty 鍵盤協定；PENNA_KITTY_KEYS=0 不開（終端機把它處理壞了時的退路）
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
        self.on_submit: Callable[[str | None], None] | None = None
        self._pending: list[str | None] = []
        self.on_interrupt: Callable[[], bool] | None = None
        self.on_cycle_mode: Callable[[], str] | None = None
        self.on_toggle_expand: Callable[[], Any] | None = None
        self.get_last_assistant_text: Callable[[], str | None] | None = None
        self.on_background_agent: Callable[[], list[str]] | None = None
        self.on_open_activity_viewer: Callable[..., Any] | None = None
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
        self._saved_streams: tuple[Any, Any] | None = None
        self.status_reserved_cells: int = 0
        self._mouse_enabled = bool(mouse)
        self.waiting: Callable[[], tuple[list[str], list[str]]] = lambda: ([], [])
        self._default_waiting: Any = None
        self.waiting_ordered: Callable[[], list[tuple[str, str]]] | None = None
        self.take_back: Callable[[], str | None] = lambda: None
        self.is_idle: Callable[[], bool] = lambda: True
        self.mode_fn: Callable[[], str] | None = None
        self.guard_s = guard_s
        self.clock = clock
        self.question: Question | None = None
        self.panel: Any = None
        self._panel_done: asyncio.Future | None = None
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
        self.activity_digest_fn: Callable[[], Any] | None = None    # 閒置時檢查背景活動是否變動（更新狀態列與底部面板）
        self._last_activity_digest: Any = None
        self._footer_fn: Callable[[int, str | None, bool], list[Text]] | None = None
        self.footer_selectable_fn: Callable[[str | None, bool], list[Any]] | None = None
        self.footer_next_expiry_fn: Callable[[], float | None] | None = None
        self._footer_sel: str | None = None
        self._footer_order: list[str] = []
        self._footer_cache: tuple[int, str | None, bool, int, Fragments] | None = None
        self._footer_visible_rows: int = 0
        self._task_fn: Callable[[int], list[Text]] | None = None     # 任務清單：寬度 → 各列；沒有任務就整個隱藏
        self.task_collapse_due_fn: Callable[[], float | None] | None = None
        self.show_tasks = True                                      # Ctrl+T
        self._task_cache: tuple[int, int, Fragments] | None = None
        self._status_drawn: Fragments | None = None
        self._last_write = -1e9
        self._last_frame = -1e9
        self._frame_timer: asyncio.TimerHandle | None = None
        self._rendered_writes = 0
        self._ticker: asyncio.Task | None = None
        self._spin = 0
        self.spinner_spec: SpinnerSpec = spinner_spec or SpinnerSpec()
        self.editor_command: str | Sequence[str] | None = editor_command
        self.editor_runner: Callable[[list[str]], Any] | None = editor_runner
        self._last_esc: float = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

        self._commands = list(commands or [])
        self._workdir = os.fspath(workdir) if workdir else os.getcwd()
        self.read_denied: Callable[[], Callable[[Path], bool] | None] | None = None
        self._completer_obj: Any = None
        # 啟動時指令清單還沒有（cli.app 在背景執行緒匯入）：每個按鍵都會要補全，補全器第一次建要匯入 input_layer，
        # 事件迴圈執行緒會卡在匯入鎖等背景執行緒。所以先不補全，set_commands 到了才開始
        self._completion_deferred = defer_completion
        search = SearchToolbar(text_if_not_searching="")
        self.input_area = TextArea(
            multiline=True, wrap_lines=True, prompt=self._prompt_fragments, history=history, search_field=search,
            completer=DynamicCompleter(self._completer),
            complete_while_typing=Condition(lambda: self.question is None),
            height=Dimension(min=1, max=10), dont_extend_height=True,
        )   # 選單中不設唯讀：唯讀緩衝區上 emacs 的 n／N／／／? 綁定會蓋過選項熱鍵（[n] 拒絕會失效）
        # 面板與表單的文字欄位真正的焦點在隱藏視窗上；這兩個可見視窗把游標標記的位置交給它（中文輸入法的組字窗才跟得上）
        self._output_window = caret_window(OutputControl(self), self._caret_target)
        self._panel_field: tuple[Window, Any] | None = None
        self.form: QuestionForm | None = None           # 全螢幕的 AskUser 表單，畫在輸出區
        self._form_fields: list[tuple[Window, Any]] = []
        self._form_done: asyncio.Future | None = None
        self._form_quiet = 0.0
        self.show_shortcuts = False
        self._pastes: dict[str, str] = {}       # 收合的標記 → 原文
        self._paste_count = 0
        self._completion_control = CompletionMenuControl(self)
        showing_completion = Condition(lambda: self.question is None and menu_open(self.input_area.buffer))
        body = HSplit([
            self._output_window,
            DynamicContainer(lambda: self._panel_field[1] if self._panel_field is not None else _NO_FIELD),
            ConditionalContainer(Window(FormattedTextControl(self._activity_fragments), height=1),
                                 filter=Condition(self._activity_visible)),
            ConditionalContainer(Window(FormattedTextControl(self._task_fragments), dont_extend_height=True),
                                 filter=Condition(lambda: bool(self._task_fragments()))),
            Window(FormattedTextControl(self._rule_fragments), height=1, char="─", style=lambda: f"fg:{current_theme().rule}",
                   align=WindowAlign.RIGHT),
            ConditionalContainer(Window(FormattedTextControl(self._choice_fragments), dont_extend_height=True,
                                        wrap_lines=True),
                                 filter=Condition(lambda: self.question is not None and bool(self.question.choices))),
            ConditionalContainer(caret_window(FormattedTextControl(self._form_fragments), self._caret_target,
                                              dont_extend_height=True, wrap_lines=True),
                                 filter=Condition(lambda: self.form is not None)),
            Window(WaitingControl(self), dont_extend_height=True),
            self.input_area,
            search,
            Window(height=1, char="─", style=lambda: f"fg:{current_theme().rule}"),
            ConditionalContainer(Window(self._completion_control, dont_extend_height=True),
                                 filter=showing_completion),
            ConditionalContainer(Window(FormattedTextControl(self._hint_fragments), height=1),
                                 filter=~showing_completion),
            ConditionalContainer(Window(FormattedTextControl(self._shortcut_fragments), dont_extend_height=True),
                                 filter=Condition(lambda: self.show_shortcuts)),
            Window(FormattedTextControl(self._status_fragments), height=1),
            ConditionalContainer(Window(FormattedTextControl(self._footer_fragments), dont_extend_height=True),
                                 filter=Condition(lambda: bool(self._footer_fragments()))),
        ])
        self.app = Application(layout=Layout(body, focused_element=self.input_area), key_bindings=self._bindings(),
                               full_screen=True, mouse_support=Condition(lambda: self._mouse_enabled), input=input,
                               output=self.sync if self.sync is not None else output,
                               **({"color_depth": ColorDepth.DEPTH_1_BIT} if no_color_enabled() else {}))
        renderer_reset = self.app.renderer.reset
        renderer_render = self.app.renderer.render

        def render_if_live(*args: Any, **kwargs: Any) -> None:
            if self._terminal_restored:
                return
            try:
                renderer_render(*args, **kwargs)
            except Exception:  # noqa: BLE001
                if self.sync is not None:
                    self.sync.flush()
                raise

        def reset_then_leave(*args: Any, **kwargs: Any) -> None:
            """renderer.reset() 會離開另一個螢幕（結束時，以及 Ctrl+L 的 clear()）。kitty 協定是在另一個螢幕上開的，
            要在離開之前關掉：兩個螢幕的旗標堆疊各自獨立，離開之後才 pop 會 pop 到主螢幕的堆疊。
            沒有要結束時（Ctrl+L），下一個畫面回到另一個螢幕後再開一次。"""
            if self._terminal_restored and kwargs.get("leave_alternate_screen", True):
                return
            leaving = kwargs.get("leave_alternate_screen", True) and self.app.renderer._in_alternate_screen
            if self._kitty_on and leaving:
                self._kitty_on = False
                self.output.write_raw(KITTY_KEYS_OFF)
                self._kitty_pending = not self._exiting()
            renderer_reset(*args, **kwargs)

        setattr(self.app.renderer, "render", render_if_live)
        setattr(self.app.renderer, "reset", reset_then_leave)
        self.app.timeoutlen = self.app.ttimeoutlen = ESC_TIMEOUT_S
        self._armed: tuple[str, float] | None = None
        self.app.before_render += self._on_render_start
        if self.sync is not None:
            self.app.before_render += self.sync.begin
        self.app.after_render += self._on_frame
        self.input_area.buffer.on_text_changed += self._drop_notice   # 提示（已中斷、模式）一打字就過時了
        self.input_area.buffer.on_text_changed += self._on_draft_changed

    @property
    def console(self) -> Console:
        if self._console is None:
            from rich.console import Console
            no_color = no_color_enabled()
            self._console = Console(file=self.sink, force_terminal=True,
                                    color_system=None if no_color else "truecolor",
                                    no_color=no_color, legacy_windows=False, highlight=False,
                                    width=self.transcript.width, height=self.output.get_size().rows)
        return self._console

    @property
    def _status_console(self) -> Console:
        if self._status_con is None:
            from rich.console import Console
            no_color = no_color_enabled()
            self._status_con = Console(file=io.StringIO(), force_terminal=True,
                                       color_system=None if no_color else "truecolor",
                                       no_color=no_color, legacy_windows=False, highlight=False,
                                       width=self.transcript.width)
        return self._status_con

    def set_spinner_spec(self, spec: SpinnerSpec) -> None:
        self.spinner_spec = spec
        if spec.reduced_motion or spec.visual == "minimal":
            self._spin = 0
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._commands = list(commands)
        self._completer_obj = None
        if self._completion_deferred:
            self._completion_deferred = False
            self._complete_draft()

    def _complete_draft(self) -> None:
        buf = self.input_area.buffer
        if buf.text and self.question is None and not self._completion_deferred and self.app.is_running:
            with set_app(self.app):   # start_completion 用 get_app()；啟動協程不在應用程式的 context 裡
                buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))

    def _completer(self) -> Any:
        if self.question is not None or self._completion_deferred:
            return None
        if self._completer_obj is None:
            from pathlib import Path

            from ..completion import make_completer
            self._completer_obj = make_completer(self._commands, Path(self._workdir),
                                                 lambda: self.read_denied() if self.read_denied else None)
        return self._completer_obj

    def set_history(self, history: Any) -> None:
        buf = self.input_area.buffer
        buf.history = history
        record = getattr(history, "record", None)
        if record is not None:
            for line in self._pending:
                if line is not None:
                    record(line)
        buf.reset(document=buf.document)
        if self.app.is_running:
            buf.load_history_if_not_yet_loaded()
            self.app.invalidate()
            self._complete_draft()

    def has_draft(self) -> bool:
        return bool(self.input_area.buffer.text.strip())

    def take_pending(self) -> list[str | None]:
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
        if self._loop is not None and self._thread_id is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.mark_dirty, *regions)
            except RuntimeError:
                pass
            return
        targets = regions or _DIRTY_REGIONS
        for region in targets:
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
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.write, text)
            except RuntimeError:
                pass
            return
        self.transcript.write(text)
        if not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    def put_card(self, key: str, text: Text) -> None:
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.put_card, key, text)
            except RuntimeError:
                pass
            return
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        if self.transcript.put_block(key, cap.get() + "\n") and not self.transcript.at_bottom():
            self.ui.store.update(unseen(True))
        self._writes += 1
        self._last_write = time.monotonic()
        self._request_frame()

    def clear_transcript(self) -> None:
        """/clear：畫面上的舊內容也清掉。卡片一併忘掉，不然 Ctrl+O 會把舊卡片重新畫出來。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.clear_transcript)
            except RuntimeError:
                pass
            return
        self.transcript.clear()
        self.ui.store.update(lambda state: replace(state, cards=(), unseen_output=False))
        was_in_footer = self._footer_sel is not None
        self._footer_sel = None
        self._footer_order = []
        self._footer_visible_rows = 0
        self.mark_dirty("footer", "tasks", "status", "transcript")
        if self.on_reset_footer is not None:
            self.on_reset_footer()
        if was_in_footer:
            self._wake_deferred_approvals()
        if self.on_clear_transcript is not None:
            self.on_clear_transcript()
        self._writes += 1
        self._last_write = time.monotonic()
        self.flush_now()

    def prefill_draft(self, text: str) -> None:
        """回溯後把該回合原始使用者輸入填回輸入框供編輯重送（不觸發自動送出）。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.prefill_draft, text)
            except RuntimeError:
                pass
            return
        if not text:
            return
        buf = self.input_area.buffer
        shown = self.collapse_known_pastes(text)
        self._swapping_draft = True
        try:
            buf.set_document(Document(shown, cursor_position=len(shown)), bypass_readonly=True)
        finally:
            self._swapping_draft = False
        self._on_draft_changed(buf)
        self.app.invalidate()

    def restore_draft_or_notice(self, drained: list[str]) -> None:
        """中斷退隊後：輸入框空白則回填最後一筆（保留貼上收合標記）；已有草稿則不動草稿並顯示退隊筆數提示。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.restore_draft_or_notice, list(drained))
            except RuntimeError:
                pass
            return
        if not drained:
            return
        buf = self.input_area.buffer
        if not buf.text.strip():
            shown = self.collapse_known_pastes(drained[-1])
            self._swapping_draft = True
            try:
                buf.set_document(Document(shown, cursor_position=len(shown)), bypass_readonly=True)
            finally:
                self._swapping_draft = False
            self._on_draft_changed(buf)
            if len(drained) > 1:
                self.notice = f"已退隊 {len(drained)} 筆待處理項目（最後一筆已回填）"
            self.app.invalidate()
        else:
            self.notice = f"已退隊 {len(drained)} 筆待處理項目"
            self.app.invalidate()

    @property
    def _request_running(self) -> bool:
        return not self.is_idle()

    @contextmanager
    def suspend_frames(self):
        """Pause intermediate frame scheduling so batch writes render in one coalesced frame."""
        self._render_paused += 1
        try:
            yield
        finally:
            self._render_paused = max(0, self._render_paused - 1)

    def flush_now(self) -> None:
        """立即取消節流計時器並要求立刻重繪下一幀（供 /clear 樂觀清屏使用）。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.flush_now)
            except RuntimeError:
                pass
            return
        if self._render_paused > 0:
            return
        timer, self._frame_timer = self._frame_timer, None
        if timer is not None:
            timer.cancel()
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()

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
        except RuntimeError:     # 事件迴圈已經關了
            pass

    def _fire_frame(self) -> None:
        self._frame_timer = None
        self.app.invalidate()

    def _on_render_start(self, _app: Application) -> None:
        self._rendered_writes = self._writes

    def _on_frame(self, _app: Application) -> None:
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

    def _busy(self) -> bool:
        return self._status_fn is not None and (
            self._request_running or time.monotonic() - self._last_write < BUSY_LINGER_S)

    def _activity_visible(self) -> bool:
        return self.ui.store.get().activity is not None

    def _activity_fragments(self) -> Fragments:
        state = self.ui.store.get()
        activity = state.activity
        if activity is None:
            return []
        width = max(1, self.transcript.width)
        spec = self.spinner_spec
        encoding = output_encoding(self.output, self._console)
        head = f"{frame_at(spec, self._spin, encoding=encoding)} "
        label = activity.label if activity.label.endswith("…") else f"{activity.label}…"
        now = self.clock()
        # 有工具在跑時算這個工具跑了多久，不是整個請求：卡在一個慢工具上時才看得出來
        tools = state.tools
        started = tools[-1].started if tools and tools[-1].started is not None else state.request_started
        elapsed = fmt_elapsed(now - (started if started is not None else now))
        tail = ""
        if activity.retry_until is not None:
            rem = max(0, math.ceil(activity.retry_until - now))
            countdown = f"倒數 {rem}s"
            if self.focus() in _INTERRUPTIBLE:
                tiers: tuple[str, ...] = (f" ({countdown} · {INTERRUPT_HINT})",)
            else:
                tiers = (f" ({countdown})",)
        else:
            is_retry = "重試連線" in activity.label
            cancel_hint = "按 Esc 取消" if is_retry else INTERRUPT_HINT
            if self.focus() in _INTERRUPTIBLE:
                tiers = (f" ({elapsed} · {cancel_hint})",) if is_retry else (f" ({elapsed} · {cancel_hint})", f" ({elapsed})")
            else:
                tiers = (f" ({elapsed})",)
        for tail in tiers:
            if get_cwidth(head) + get_cwidth(label) + get_cwidth(tail) <= width:
                break
        else:
            room = width - get_cwidth(head) - get_cwidth(tail)
            if room >= 4:
                label = cut_cells(label, room)
            else:
                label, tail = cut_cells(label, width - get_cwidth(head)), ""
        t = current_theme()
        shimmer_on = spec.shimmer and not spec.reduced_motion and spec.visual != "minimal"
        label_frags = shimmer_fragments(
            label,
            self._spin,
            base_style="",
            peak_style=f"bold fg:{t.accent_soft}",
            enabled=shimmer_on,
            reduced_motion=spec.reduced_motion,
        )
        return [(f"bold fg:{t.accent}", head), *label_frags, (f"fg:{t.fg_secondary}", tail)]

    def _task_fragments(self) -> Fragments:
        """任務清單（◼ ☐ ☒，最多 5 項）：spinner 下方、輸入框上方。Ctrl+T 收合；沒有任務就是空的。"""
        if self.task_fn is None or not self.show_tasks:
            return []
        width = max(1, self.transcript.width)
        epoch = self._dirty_epoch.get("tasks", 0)
        cached = self._task_cache
        if cached is not None and cached[0] == width and cached[1] == epoch:
            self._dirty.discard("tasks")
            return cached[2]
        try:
            lines = self.task_fn(width)
        except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
            return []
        if not lines:
            self._task_cache = (width, epoch, [])
            self._dirty.discard("tasks")
            return []
        frags: Fragments = []
        for i, line in enumerate(lines):
            if i:
                frags.append(("", "\n"))
            frags.extend(self._rich_fragments(line))
        self._task_cache = (width, epoch, frags)
        self._dirty.discard("tasks")
        return frags

    @property
    def in_footer(self) -> bool:
        return self._footer_sel is not None

    def _footer_pause_fade(self) -> bool:
        return self._footer_sel is not None or self.panel is not None

    def _footer_selectable(self) -> list[Any]:
        if self.footer_selectable_fn is None:
            return []
        try:
            return list(self.footer_selectable_fn(self._footer_sel, self._footer_pause_fade()))
        except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
            return []

    def _resolve_footer_sel(self) -> str | None:
        if self._footer_sel is None:
            return None
        rows = self._footer_selectable()
        ids = [str(getattr(r, "name", r)) for r in rows]
        if not ids:
            self._select_footer(None)
            return None
        if self._footer_sel in ids:
            self._footer_order = ids
            return self._footer_sel
        id_set = set(ids)
        if self._footer_sel in self._footer_order:
            idx = self._footer_order.index(self._footer_sel)
            for nxt in self._footer_order[idx + 1:]:
                if nxt in id_set:
                    self._footer_sel = nxt
                    self._footer_order = ids
                    return nxt
            for prev in reversed(self._footer_order[:idx]):
                if prev in id_set:
                    self._footer_sel = prev
                    self._footer_order = ids
                    return prev
        self._footer_sel = ids[0]
        self._footer_order = ids
        return self._footer_sel

    def _select_footer(self, sel: str | None) -> None:
        was_in = self._footer_sel is not None
        self._footer_sel = sel
        if sel is None:
            self._footer_order = []
            if was_in:
                self._wake_deferred_approvals()
        self.mark_dirty("footer")
        self.app.invalidate()

    def _footer_fragments(self) -> Fragments:
        """狀態列下方的長任務即時面板（Background Subagent / Background Shell Job）。"""
        if self.footer_fn is None:
            self._footer_visible_rows = 0
            return []
        width = max(1, self.transcript.width)
        pause_fade = self._footer_pause_fade()
        epoch = self._dirty_epoch.get("footer", 0)
        cached = self._footer_cache
        if (
            cached is not None
            and cached[0] == width
            and cached[1] == self._footer_sel
            and cached[2] == pause_fade
            and cached[3] == epoch
        ):
            self._dirty.discard("footer")
            return cached[4]
        sel = self._resolve_footer_sel()
        if (
            cached is not None
            and cached[0] == width
            and cached[1] == sel
            and cached[2] == pause_fade
            and cached[3] == epoch
        ):
            self._dirty.discard("footer")
            return cached[4]
        try:
            lines = self.footer_fn(width, sel, pause_fade)
        except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
            self._footer_visible_rows = 0
            return []
        if not lines:
            self._footer_visible_rows = 0
            self._footer_cache = (width, sel, pause_fade, epoch, [])
            self._dirty.discard("footer")
            return []
        self._footer_visible_rows = len(lines)
        frags: Fragments = []
        for i, line in enumerate(lines):
            if i:
                frags.append(("", "\n"))
            line_frags = self._rich_fragments(line)
            frags.extend(line_frags if line_frags else [("", "")])
        self._footer_cache = (width, sel, pause_fade, epoch, frags)
        self._dirty.discard("footer")
        return frags

    def open_activity_viewer(
        self,
        *,
        initial_id: str | None = None,
        initial_subview: str = "list",
    ) -> bool:
        """Alt+J（或底部面板 Enter/→）：開啟背景活動檢視器（單一模態，內建清單／詳情子檢視，不巢狀開面板）。"""
        if self.panel is not None or self.on_open_activity_viewer is None:
            return False
        cb = self.on_open_activity_viewer
        if initial_id is not None or initial_subview != "list":
            try:
                panel = cb(initial_id=initial_id, initial_subview=initial_subview)
            except TypeError:
                panel = cb()
        else:
            panel = cb()
        if panel is None:
            return False
        if self._footer_sel is not None:
            self._footer_sel = None
            self._footer_order = []
            self.mark_dirty("footer")
        self.app.create_background_task(self.open_panel(panel))
        return True

    async def _tick(self) -> None:
        busy = False
        last_footer_sec = int(self.clock())
        last_spin_at = self.clock()
        while True:
            spec = self.spinner_spec
            animate_spinner = (
                self._activity_visible()
                and not spec.reduced_motion
                and spec.visual != "minimal"
            )
            live_panel = self.panel is not None and getattr(self.panel, "live", False)
            dock_active = self.footer_fn is not None and self._footer_visible_rows > 0
            if animate_spinner:
                spin_s = max(0.06, min(0.5, spec.interval_ms / 1000.0))
                sleep_s = min(COALESCED_TICK_S, spin_s) if (busy or live_panel or dock_active) else spin_s
            elif busy or live_panel or dock_active:
                sleep_s = COALESCED_TICK_S
            else:
                sleep_s = IDLE_POLL_S
            await asyncio.sleep(sleep_s)
            try:
                now = self.clock()
                sec = int(now)
                was, busy = busy, self._busy()
                if busy or was:
                    self._refresh_status(force=busy != was)
                if self.panel is not None and getattr(self.panel, "live", False):
                    self._request_frame()
                spec = self.spinner_spec
                animate_now = (
                    self._activity_visible()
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

                digest_changed = False
                if self.activity_digest_fn is not None:
                    digest = self.activity_digest_fn()
                    if digest != self._last_activity_digest:
                        self._last_activity_digest = digest
                        digest_changed = True

                dock_now = self.footer_fn is not None and self._footer_visible_rows > 0
                if digest_changed:
                    self.mark_dirty("footer", "status")
                    last_footer_sec = sec
                elif dock_now:
                    exp = self.footer_next_expiry_fn() if self.footer_next_expiry_fn is not None else None
                    if exp is not None and now >= exp:
                        self.mark_dirty("footer", "status")
                        last_footer_sec = sec
                    elif sec != last_footer_sec:
                        last_footer_sec = sec
                        self.mark_dirty("footer")
                else:
                    last_footer_sec = sec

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
            except Exception:
                pass

    def _refresh_status(self, force: bool = False) -> None:
        if self._status_fn is None:
            return
        _, prefix_cells = self._status_prefix()
        at, _, cached_reserved, frags = self._status_cache
        if force or cached_reserved != prefix_cells or time.monotonic() - at >= STATUS_TTL_S:
            frags = self._compute_status(prefix_cells)
        if frags != self._status_drawn:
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

    def _rich_fragments(self, text: Text) -> Fragments:
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        return ansi_fragments(cap.get())

    def _drop_notice(self, _buf: Any) -> None:
        self._armed = None
        self._notice = ""
        self._notice_until: float | None = None
        self.show_shortcuts = False

    def _has_composer_draft(self) -> bool:
        if self._saved_draft_nonempty:
            return True
        if self.question is not None:
            return False
        return bool(self.input_area.text.strip())

    def _on_draft_changed(self, _buf: Any) -> None:
        if self._swapping_draft:
            return
        if self._deferred_approvals > 0 and not self._has_composer_draft():
            self._wake_deferred_approvals()

    def _wake_deferred_approvals(self) -> None:
        if self._approval_ready is not None:
            self._approval_ready.set()

    def _should_defer_approval(self, *, defer_when_drafting: bool) -> bool:
        if self.panel is not None or self._footer_sel is not None:
            return True
        return bool(defer_when_drafting and self._has_composer_draft())

    async def wait_for_approval_slot(self, *, defer_when_drafting: bool = False) -> None:
        """模態面板開啟中、底部面板選取中或輸入框有草稿時暫緩權限請求，避免搶佔焦點或與 _ask_lock 死結；
        面板關閉、退出底部選取、草稿清空、按 Alt+A 或畫面關閉時放行。"""
        if self.closed or self._exit_requested or not self._should_defer_approval(defer_when_drafting=defer_when_drafting):
            return
        if self._approval_ready is None:
            self._approval_ready = asyncio.Event()
        self._deferred_approvals += 1
        self.ui.store.update(set_pending_approvals(self._deferred_approvals))
        self.invalidate_status()
        self.app.invalidate()
        try:
            while True:
                if self.closed or self._exit_requested:
                    break
                if self.panel is None and self._footer_sel is None and self._approval_grants > 0:
                    self._approval_grants -= 1
                    if self._approval_grants == 0 and self._should_defer_approval(defer_when_drafting=defer_when_drafting):
                        self._approval_ready.clear()
                    break
                if not self._should_defer_approval(defer_when_drafting=defer_when_drafting):
                    break
                self._approval_ready.clear()
                await self._approval_ready.wait()
        finally:
            self._deferred_approvals = max(0, self._deferred_approvals - 1)
            self._approval_grants = min(self._approval_grants, self._deferred_approvals)
            self.ui.store.update(set_pending_approvals(self._deferred_approvals))
            self.invalidate_status()
            self.app.invalidate()

    def open_deferred_approval(self) -> bool:
        """Alt+A / /approve：主動放行一筆暫緩中的背景權限確認（保留目前輸入框草稿）。"""
        if self._deferred_approvals <= 0:
            return False
        self._approval_grants += 1
        self._wake_deferred_approvals()
        self.invalidate_status()
        self.app.invalidate()
        return True

    def _collapse_paste(self, text: str) -> str:
        """長的貼上換成一行標記並記住原文；短的照原樣。"""
        lines = text.count("\n") + (not text.endswith("\n"))      # 結尾的換行不多算一行
        if lines <= int_constant("PASTE_COLLAPSE_LINES") and len(text) <= int_constant("PASTE_COLLAPSE_CHARS"):
            return text
        self._paste_count += 1
        size = f"共 {lines:,} 行" if lines > 1 else f"共 {len(text):,} 字"
        mark = f"[貼上的文字 #{self._paste_count}，{size}]"
        self._pastes[mark] = text
        while len(self._pastes) > int_constant("PASTE_KEEP"):
            del self._pastes[next(iter(self._pastes))]
        return mark

    def expand_pastes(self, text: str) -> str:
        for mark, body in self._pastes.items():
            if mark in text:
                text = text.replace(mark, body)
        return text

    def collapse_known_pastes(self, text: str) -> str:
        """反過來：原文換回標記，回顯與 ↑ 取回時不會把整段貼上攤開。"""
        for mark, body in self._pastes.items():
            if body in text:
                text = text.replace(body, mark)
        return text

    def _shortcut_fragments(self) -> Fragments:
        t = current_theme()
        key_w = max(get_cwidth(k) for k, _ in SHORTCUTS) + 2
        col_w = key_w + max(get_cwidth(d) for _, d in SHORTCUTS) + 2
        cols = 2 if self.transcript.width >= 2 * col_w + 2 else 1
        out: Fragments = []
        for i, (key, desc) in enumerate(SHORTCUTS):
            last_col = (i % cols) == cols - 1 or i == len(SHORTCUTS) - 1
            out.append(("", "  " if i % cols == 0 else ""))
            out.append((f"fg:{t.highlight_fg}", key + " " * (key_w - get_cwidth(key))))
            out.append(("dim", desc if last_col else desc + " " * (col_w - key_w - get_cwidth(desc))))
            if last_col and i < len(SHORTCUTS) - 1:
                out.append(("", "\n"))
        return out

    def focus(self) -> Focus:
        return focus_of(panel=self.panel is not None, searching=self.app.layout.is_searching,
                        asking=self.question is not None or self.form is not None,
                        completing=menu_open(self.input_area.buffer),
                        running=self._request_running)

    def _picking(self) -> bool:
        q = self.question
        return q is not None and bool(q.choices) and not q.free_mode

    def _prompt_fragments(self) -> Fragments:
        q = self.question
        t = current_theme()
        if q is None:           # 模式只顯示在底部狀態列，輸入框旁一律是乾淨的 ❯；行首 ! 切為本機 Shell 提示
            if self.starting_up and not self.input_area.text and self.form is None:
                return [(f"fg:{t.muted}", "· 啟動中… ")]
            prompt_prefix = composer_prompt_prefix(output_encoding(self.output, self._console))
            if self.input_area.text.lstrip().startswith("!"):
                return [(f"bold fg:{t.status_warn}", "! Shell "), (f"bold fg:{t.status_warn}", prompt_prefix)]
            return [(f"bold fg:{t.accent}", prompt_prefix)]
        if q.choices:
            return [(f"fg:{t.secondary}", "選擇 › ")] if not q.free_mode else [(f"bold fg:{t.highlight_fg}", "輸入：")]
        frags = [(f"bold fg:{t.info}", q.prompt.strip() + " ")]
        if q.default:
            frags.append((f"fg:{t.muted}", f"[{q.default}] "))
        return frags

    def _rule_fragments(self) -> Fragments:
        t = current_theme()
        tally = self._history_tally()
        if not self.transcript.at_bottom():
            i, n = self.transcript.position()
            return [(f"bold fg:{t.status_warn}", f" {self._scrolled_rule(i, n, tally)} ")]
        pending = self.ui.store.get().pending_approvals
        if pending > 0:
            badge = f" ⚠ 待核准 {pending} 件（清空輸入或按 Alt+A 處理） "
            if get_cwidth(badge) > self.transcript.width - 2:
                badge = f" ⚠ 待核准 {pending} (Alt+A) "
            return [(f"bold fg:{t.status_error}", badge)]
        if tally and get_cwidth(tally) <= self.transcript.width - 2:
            return [(f"fg:{t.fg_secondary}", f" {tally} ")]
        return []

    def _history_tally(self) -> str:
        """分隔線右端：平常在草稿列顯示「N/N history」（無歷史時為「0/0 history」），
        用 ↑／↓ 瀏覽時顯示「↑ pos/N history」（最新為 N、最舊為 1）；
        歷史沒有 count／limit（例如 InMemoryHistory）就不顯示。"""
        buf = self.input_area.buffer
        count, limit = getattr(buf.history, "count", None), getattr(buf.history, "limit", None)
        if not isinstance(count, int) or not isinstance(limit, int):
            return ""
        entries = len(buf._working_lines) - 1          # 最後一格是目前的草稿
        back = entries - buf.working_index
        if back > 0:
            pos = entries - back + 1
            return f"↑ {pos:,}/{entries:,} history"
        return f"{count:,}/{count:,} history"

    def _hint_fragments(self) -> Fragments:
        """輸入框下方那一行：有通知時顯示通知，否則顯示目前焦點能用的按鍵。"""
        t = current_theme()
        if self.notice:
            return [(f"bold fg:{t.highlight_fg}", f"  {self.notice}")]
        if self.starting_up and self._status_fn is None and self._footer_sel is None:
            return [(f"fg:{t.muted}", "  啟動中…")]
        frags: Fragments = [("", "  ")]
        if self._footer_sel is not None:
            hints: tuple[tuple[str, str], ...] = (("↑/↓/j/k", " 選擇"), ("Enter/→", " 詳情"), ("Esc/q", " 返回"))
        else:
            focus = self.focus()
            hints = HINTS[focus]
            if focus == Focus.COMPOSER and not self.input_area.text and self._footer_visible_rows > 0:
                hints = (*hints, ("↓", " 任務列"))
        for idx, (key, desc) in enumerate(hints):
            if idx:
                frags.append(("dim", " · "))
            frags.append((f"fg:{t.highlight_fg}", key))
            frags.append(("dim", desc))
        return frags

    def _scrolled_rule(self, i: int, n: int, tally: str = "") -> str:
        where = f"↑ 第 {i:,} / {n:,} 行"
        if self.ui.store.get().unseen_output:
            tiers = (f"{where} · ↓ 有新輸出 · Ctrl+End 回到底部", f"{where} · ↓ 有新輸出")
        else:
            tiers = (f"{where} · PgDn 往下 · Ctrl+End 回到底部", f"{where} · PgDn 往下")
        # 放不下時依序丟掉：歷史計數 → 按鍵提示 → 「有新輸出」；行號最後才丟
        tiers = (*(f"{t} · {tally}" for t in tiers if tally), *tiers, *((f"{where} · {tally}",) if tally else ()))
        room = max(1, self.transcript.width - 2)
        for text in (*tiers, where):
            if get_cwidth(text) <= room:
                return text
        out, used = "", 0
        for ch in where:
            used += get_cwidth(ch)
            if used > room:
                break
            out += ch
        return out

    def _choice_fragments(self) -> Fragments:
        from ..input_layer import format_choice_prefix

        q = self.question
        if q is None:
            return []
        t = current_theme()
        out: Fragments = [(f"bold fg:{t.highlight_fg}", q.prompt.strip() + "\n")]
        total = len(q.choices)
        max_visible = max(3, self.output.get_size().rows - 9)
        if total > max_visible:
            top = min(max(q.scroll_top, q.index - max_visible + 1), q.index)
            q.scroll_top = top = max(0, min(top, total - max_visible))
            end = min(total, top + max_visible)
            if top > 0:
                out.append(("dim", f"  ↑ 還有 {top} 項\n"))
        else:
            q.scroll_top = 0
            top, end = 0, total

        for i in range(top, end):
            ch = q.choices[i]
            on = i == q.index and not q.free_mode
            desc = f" — {ch.description}" if ch.description else ""
            prefix = format_choice_prefix(i + 1, ch.key)
            if on:
                out.append(("bold reverse", "❯ "))
                out.append(("bold reverse", prefix))
                out.append(("bold reverse", f" {ch.label}"))
                if desc:
                    out.append(("reverse dim", desc))
                out.append(("", "\n"))
            else:
                out.append(("", "  "))
                out.append((f"fg:{t.secondary}", prefix))
                out.append(("", f" {ch.label}"))
                if desc:
                    out.append(("dim", desc))
                out.append(("", "\n"))
        if end < total:
            out.append(("dim", f"  ↓ 還有 {total - end} 項\n"))
        hint = "↑↓ 選擇或直接輸入 · Enter 確認 · Esc 取消" if q.allow_free_text else "↑↓ 選擇 · Enter 確認 · Esc 取消"
        out.append(("dim", hint))
        return out

    def _form_fragments(self) -> Fragments:
        form = self.form
        return form.render() if form is not None else []

    def _caret_target(self) -> Any:
        return self._panel_field[0] if self._panel_field is not None else None

    def _editing_field(self) -> bool:
        """正在編輯單行文字欄位（設定面板的值、表單的文字列、文字提問或自由輸入）：Ctrl+Home／End 交給欄位移到開頭／結尾，
        不捲動對話。主輸入框不算：那裡的 Ctrl+End 照提示回到底部。"""
        if self.panel is not None:
            return bool(self.panel.editing)
        if self.form is not None:
            return bool(self.form.on_text_row)
        q = self.question
        return q is not None and (not q.choices or q.free_mode)

    def _status_prefix(self) -> tuple[Fragments, int]:
        t = current_theme()
        prefix: Fragments = []
        if not self._mouse_enabled:
            prefix.extend([(f"bold fg:{t.status_warn}", " [選取模式 F2] "), ("", " ")])
        prefix_cells = sum(get_cwidth(txt) for _, txt in prefix)
        return prefix, prefix_cells

    def invalidate_status(self) -> None:
        """狀態列的數字變了（例如上下文壓縮完成）：丟掉快取，馬上重算。"""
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
        except Exception:  # noqa: BLE001
            text = None
            failed = True
        frags = self._rich_fragments(text) if text is not None else []
        cache_at = (now + STATUS_IDLE_S) if failed else now
        self._status_cache = (cache_at, self._writes, reserved_cells, frags)
        return frags

    @property
    def select_mode(self) -> bool:
        return not self._mouse_enabled

    def toggle_select_mode(self) -> bool:
        """F2：切換終端機原生選取模式（關閉/重新開啟滑鼠擷取）。回傳目前是否處於選取模式。"""
        self._mouse_enabled = not self._mouse_enabled
        mouse_filter = Condition(lambda: self._mouse_enabled)
        self.app.mouse_support = mouse_filter
        self.app.renderer.mouse_support = mouse_filter
        if self._mouse_enabled:
            self.app.output.enable_mouse_support()
            self.app.renderer._mouse_support_enabled = True
            self.notice = "已恢復滑鼠捲動模式（按 F2 切換原生選取）"
        else:
            self.app.output.disable_mouse_support()
            self.app.renderer._mouse_support_enabled = False
            self.notice = "已切換為原生選取模式：可用滑鼠拖曳複製文字（再按 F2 恢復滾輪捲動）"
        self.app.output.flush()
        self.invalidate_status()
        self.app.invalidate()
        return not self._mouse_enabled

    def copy_last_response(self) -> bool:
        """F3：複製目前對話最後一則助理回覆到系統剪貼簿（失敗時退回 OSC 52）。"""
        from ..clipboard import copy_text

        text = self.get_last_assistant_text() if self.get_last_assistant_text is not None else None
        if not text:
            self.notice = "目前對話還沒有可複製的助理回覆"
            self.app.invalidate()
            return False
        ok, info = copy_text(text, stream=self.app.output)
        if ok:
            self.notice = f"已複製最後一則助理回覆（{len(text):,} 字，{info}）"
        else:
            self.notice = f"複製失敗：{info}"
        self.app.invalidate()
        return ok

    def _background_foreground_agents(self) -> list[str]:
        """F4 / Ctrl+B（空白輸入框）：將目前前景執行中的子代理轉入背景執行。"""
        if self.on_background_agent is None:
            self.notice = "目前沒有執行中的前景子代理"
            self.app.invalidate()
            return []
        promoted = list(self.on_background_agent() or ())
        if promoted:
            from rich.text import Text

            ids = "、".join(promoted)
            self.notice = f"已將前景子代理轉為背景：{ids}（{ACTIVITY_VIEWER_LABEL} 開啟背景活動檢視）"
            self.console.print(Text(f"· 已將前景子代理轉為背景：{ids}", style="cyan"), soft_wrap=True)
        else:
            self.notice = "目前沒有執行中的前景子代理"
        self.invalidate_status()
        self.app.invalidate()
        return promoted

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

    def _bindings(self) -> KeyBindings:
        return build_key_bindings(self)

    def _ensure_form_bindings(self) -> None:
        ensure_form_bindings(self)

    def _form_held(self, _data: str) -> bool:
        """和選單一樣：打字打到一半跳出的表單，要停手滿 guard_s 才收鍵。"""
        now = self.clock()
        if now - self._form_quiet < self.guard_s:
            self._form_quiet = now
            return True
        return False

    def _after_form_key(self, _event: Any, form: QuestionForm) -> None:
        if form.done:
            if self._form_done is not None and not self._form_done.done():
                self._form_done.set_result(None)
        else:
            self._focus_form()

    def _focus_form(self) -> None:
        form = self.form
        if form is not None and form.on_text_row and not form.done:
            self._panel_field = self._form_fields[form.tab]
            focus_window(self.app, self._panel_field[0])
        else:
            focus_window(self.app, self._output_window)

    def _ensure_panel_bindings(self) -> None:
        ensure_panel_bindings(self)

    def _focus_panel(self, editing: bool) -> None:
        if self._panel_field is not None:
            focus_window(self.app, self._panel_field[0] if editing else self._output_window)

    def _settled(self) -> bool:
        q = self.question
        if q is None:
            return True
        now = self.clock()
        if now - q.quiet_since < self.guard_s:
            q.quiet_since = now
            return False
        return True

    def _commit_completion(self, chosen: Any, *, submit_if_command: bool) -> None:
        buf = self.input_area.buffer
        had_space = " " in buf.text.strip()
        buf.apply_completion(chosen)
        if not submit_if_command:
            if chosen.text.endswith("/") and self.app.is_running:
                buf.start_completion(select_first=False, complete_event=CompleteEvent(text_inserted=True))
            return
        if not chosen.text.startswith("/") or chosen.text.endswith(" ") or had_space:
            return
        self._submit()

    @staticmethod
    def _unambiguous(buf: Any, completions: list[Any]) -> Any:
        """沒有用方向鍵選的時候，Enter 只在不會改掉使用者打的字時才補全：@ 路徑照舊補第一個；
        斜線指令要是唯一的候選、而且是打的字往後補，不然照打的送出（/<skill> 不會被換成相近的內建指令）。"""
        typed = buf.document.text_before_cursor
        first = completions[0]
        if not typed.lstrip().startswith("/"):
            return first
        if " " in typed.strip():
            return None
        candidate = typed[:len(typed) + first.start_position] + first.text
        return first if len(completions) == 1 and candidate.startswith(typed) else None

    def _submit(self) -> None:
        buf = self.input_area.buffer
        text = buf.text
        if self.question is not None:
            if self._settled():
                self._answer(text.strip() if self.question.choices else text, text.strip())
            return
        continued = strip_continuation(text)
        if continued is not None:
            buf.document = Document(continued + "\n")
            return
        text = self.expand_pastes(text)
        blank = not text.strip()
        record = getattr(buf.history, "record", None)
        if record is not None and not blank and self.is_idle():
            record(text)
        buf.reset(append_to_history=not blank)
        self._on_draft_changed(buf)
        # reset 會清空可搜尋的歷史，prompt_toolkit 要等下次重繪才重新載入；
        # 送出後馬上按 Ctrl-R（或貼上一串按鍵）時會搜不到剛剛那一行，所以現在就開始載入
        buf.load_history_if_not_yet_loaded()
        if blank:
            return
        self._notice = ""
        self._notice_until: float | None = None
        self.reset_cancel_state()
        self.scroll_to_bottom()
        if self._request_running or any(self.waiting()):
            from ..input_layer import DeferredEchoLine
            self._deliver(DeferredEchoLine(text))        # 單一佇列：執行中排入下個回合邊界注入
            return
        self.echo_prompt(text)
        self._deliver(text)

    async def open_external_editor(
        self,
        *,
        editor: str | Sequence[str] | None = None,
        runner: Callable[[list[str]], Any] | None = None,
    ) -> bool:
        """Ctrl+G：用 $VISUAL / $EDITOR 開啟暫存 .md 檔編輯目前輸入草稿，結束後載回輸入框。"""
        buf = self.input_area.buffer
        draft = self.expand_pastes(buf.text)
        cmd = editor if editor is not None else self.editor_command
        run_fn = runner if runner is not None else self.editor_runner
        try:
            updated = await run_in_terminal(
                lambda: edit_text_in_temp_file(draft, editor=cmd, runner=run_fn),
                in_executor=True,
            )
        except (OSError, ValueError) as exc:
            self.notice = f"無法開啟外部編輯器：{exc}"
            self.app.invalidate()
            return False
        self._swapping_draft = True
        try:
            buf.set_document(Document(updated, cursor_position=len(updated)), bypass_readonly=True)
        finally:
            self._swapping_draft = False
        self._on_draft_changed(buf)
        self.app.invalidate()
        return True

    def echo_prompt(self, text: str) -> None:
        from rich.text import Text
        t = current_theme()
        prefix = composer_prompt_prefix(self.console.encoding)
        echo = Text("\n")
        echo.append(prefix, style=f"bold {t.accent}")
        shown = self.collapse_known_pastes(text)
        if shown.lstrip().startswith("!"):
            from ...utils.redact import redact
            shown = redact(shown)
        else:
            shown = mask_command_secrets(shown)
        echo.append(shown, style="bold")    # --api-key 與 ! 指令密鑰只顯示遮罩
        self.console.print(echo, soft_wrap=True)

    def _deliver(self, line: str | None) -> None:
        if self.on_submit is not None:
            self.on_submit(line)
        else:
            self._pending.append(line)

    def _pick(self, index: int) -> None:
        ch = self.question.choices[index]
        self._answer(ch.resolved_value(), f"[{ch.key}] {ch.label}")

    def _answer(self, value: str, shown: str) -> None:
        from rich.text import Text
        q, self.question = self.question, None
        self.console.print(Text(f"  {q.prompt.strip()} {shown}", style="dim"), soft_wrap=True)
        if q.future is not None and not q.future.done():
            q.future.set_result(value)

    def _fail_question(self) -> None:
        q, self.question = self.question, None
        if q is not None and q.future is not None and not q.future.done():
            q.future.set_exception(EOFError())

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        return await self._ask(Question(prompt=prompt, default=default))

    async def ask_choice(self, prompt: str, choices: list[Choice], *, default: str | None = None,
                         allow_free_text: bool = False,
                         on_highlight: Callable[[Choice], None] | None = None) -> str:
        index = 0
        if default is not None:
            low = default.lower()
            index = next((i for i, ch in enumerate(choices)
                          if ch.key.lower() == low or (ch.value is not None and ch.value.lower() == low)), 0)
        return await self._ask(Question(prompt=prompt, choices=list(choices), index=index,
                                         allow_free_text=allow_free_text, on_highlight=on_highlight))

    async def _ask(self, q: Question) -> str:
        async with self._ask_lock:
            if self.closed:
                raise EOFError
            buf = self.input_area.buffer
            draft = buf.document
            notice = self.notice                     # 換掉草稿不是使用者打字，通知留著
            self._saved_draft_nonempty = bool(draft.text.strip())
            self._swapping_draft = True
            try:
                buf.set_document(Document(), bypass_readonly=True)
            finally:
                self._swapping_draft = False
            self.notice = notice
            q.future = asyncio.get_running_loop().create_future()
            q.quiet_since = self.clock()
            self.question = q
            self.app.invalidate()
            try:
                return await q.future
            finally:
                if self.question is q:
                    self.question = None
                notice = self.notice
                self._swapping_draft = True
                try:
                    buf.set_document(draft, bypass_readonly=True)
                finally:
                    self._swapping_draft = False
                    self._saved_draft_nonempty = False
                self.notice = notice
                self.app.invalidate()

    async def open_panel(self, panel: Any) -> bool:
        async with self._ask_lock:
            if self.closed:
                return False
            self._ensure_panel_bindings()
            self._panel_done = asyncio.get_running_loop().create_future()
            self.panel = panel
            self._panel_field = hidden_field(panel.field)
            self._focus_panel(False)
            if hasattr(panel, "redraw"):            # 面板在背景更新（例如探測結果回來）時用它重繪
                panel.redraw = self.app.invalidate
            self.app.invalidate()
            try:
                await self._panel_done
            finally:
                if hasattr(panel, "redraw"):
                    panel.redraw = lambda: None
                self.panel = None
                self._panel_done = None
                self._footer_sel = None
                self._footer_order = []
                self.mark_dirty("footer")
                focus_window(self.app, self.input_area.window)
                self._panel_field = None
                self._wake_deferred_approvals()
                self.app.invalidate()
        return True

    async def ask_form(self, form: QuestionForm) -> list[ev.QuestionAnswer]:
        """AskUser：選項表單畫在輸出區，答完（或 Esc / Ctrl-C 取消）才回到輸入框。"""
        async with self._ask_lock:
            if self.closed:
                form.handle("c-c")
                return form.answers()
            self._ensure_form_bindings()
            self._form_done = asyncio.get_running_loop().create_future()
            self._form_fields = [hidden_field(field) for field in form.fields]
            self._form_quiet = self.clock()
            self.form = form
            self._focus_form()
            self.app.invalidate()
            try:
                await self._form_done
            finally:
                self.form = None
                self._form_done = None
                self._form_fields = []
                self._panel_field = None
                focus_window(self.app, self.input_area.window)
                self.app.invalidate()
            return form.answers()

    def _close_form(self) -> None:
        if self.form is not None:
            self.form.handle("c-c")
        if self._form_done is not None and not self._form_done.done():
            self._form_done.set_result(None)

    def _close_panel(self) -> None:
        if self._panel_done is not None and not self._panel_done.done():
            self._panel_done.set_result(None)

    def reset_cancel_state(self) -> None:
        self._cancel_started_at = None
        self._cancel_escalated = False

    def begin_shutdown(self, notice: str = SHUTDOWN_NOTICE) -> None:
        """進入正常收尾階段：顯示提示，期間再按 Ctrl+C 立即升級為強制退出。"""
        self._shutting_down = True
        self._confirm_exit_count = None
        self._confirm_exit_forced = False
        self._armed = None
        self.notice = notice
        self.app.invalidate()

    def _trigger_forced_exit(self) -> None:
        self._confirm_exit_count = None
        self._confirm_exit_forced = False
        self.reset_cancel_state()
        self._armed = None
        self.forced_exit_requested = True
        self._notice = ""
        self._notice_until: float | None = None
        cb = self.on_force_exit
        if cb is not None:
            cb()
        self._deliver(None)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread_id = threading.get_ident()
        self.ui.store.bind(self._loop)
        saved = sys.stdout, sys.stderr
        self._saved_streams = saved
        sys.stdout = sys.stderr = self.sink
        self._prev_key_hook = _keymap._unhandled_hook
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
                timer, self._frame_timer = self._frame_timer, None
                if timer is not None:
                    timer.cancel()
                ticker, self._ticker = self._ticker, None
                if ticker is not None:
                    ticker.cancel()
                self._fail_question()
                self._close_panel()
                self._close_form()
                self._deliver(None)
                self.replay()

    def close(self) -> None:
        self._exit_requested = True
        self._wake_deferred_approvals()
        if self.app.is_running and not self.app.future.done():
            self.app.exit()

    def restore_terminal_now(self, *, replay: bool = True) -> None:
        """冪等還原終端狀態並選擇性重印對話（供強制退出於 os._exit 前呼叫）。"""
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
        """結束後才送出的查詢，回覆會晚於 run() 結束，落到 shell 的輸入裡。"""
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
        """第一幀就畫失敗時 prompt_toolkit 不會呼叫 renderer.reset()，已經排進緩衝區、還沒寫出的「進入另一個螢幕、開滑鼠」
        會被稍後 replay 的 flush 一起寫出。重新啟用自動換行是最後一幀做的（第一幀關掉了它），最後一幀畫失敗時就不會發生。"""
        if self._terminal_restored:
            return
        try:
            if self._kitty_on:
                self._kitty_on = False
                self.output.write_raw(KITTY_KEYS_OFF)      # 退路：正常結束時 reset_then_leave 已經關掉了
            self.app.renderer.reset()
            self.output.show_cursor()
            self.output.enable_autowrap()
            if self.sync is not None:
                self.sync.disable()                         # replay 不包在同步輸出裡：一大段文字等到 ESU 才畫，終端機會逾時
            self.output.flush()
        except (OSError, ValueError):
            pass
        finally:
            self._terminal_restored = True

    def _truecolor_terminal(self) -> bool:
        """終端機認得 24 位元色嗎：prompt_toolkit 的色彩深度是 24 位元（Windows 10 以後的主控台預設如此），
        或沒有用 PROMPT_TOOLKIT_COLOR_DEPTH 指定深度、顏色沒關掉、而 COLORTERM 說是 truecolor／24bit
        （Linux 與 macOS 的終端機用它聲明；prompt_toolkit 不讀它，所以那裡的深度預設是 256 色）。"""
        depth = self.app.color_depth
        if depth == ColorDepth.DEPTH_24_BIT:
            return True
        return (depth != ColorDepth.DEPTH_1_BIT and not env_present("PROMPT_TOOLKIT_COLOR_DEPTH")
                and env_raw("COLORTERM", "").strip().lower() in ("truecolor", "24bit"))

    def replay(self) -> None:
        """Rich 一律產生 24 位元色，原樣寫給只認 256 色的終端機會顯示錯，而 prompt_toolkit 會依輸出的色彩深度轉換。"""
        if self._replayed:
            return
        self._replayed = True
        if self._vt and self._truecolor_terminal():
            text = self.transcript.replay_text()
            if text:
                self.output.write_raw(text)
                self.output.flush()
            return
        frags: Fragments = []
        for line in self.transcript.logical_lines():
            frags.extend(line)
            frags.append(("", "\n"))
        if frags:
            print_formatted_text(FormattedText(frags), end="", output=self.output)
