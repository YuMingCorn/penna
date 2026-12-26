"""FullScreen prompt_toolkit application controller for Penna CLI."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.completion import CompleteEvent, DynamicCompleter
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
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.widgets import SearchToolbar, TextArea

import penna.cli.keymap as _keymap
from penna.cli.keymap import (
    ESC_TIMEOUT_S,
    KITTY_KEYS_OFF,
    KITTY_KEYS_ON,
    SCREEN_ACTION_SHORTCUTS,
    caret_window,
    delete_selection,
    focus_window,
    hidden_field,
    install_vt_parser_guard,
    menu_open,
    set_unhandled_key_hook,
    strip_continuation,
)
from penna.cli.screen.bindings import (
    build_key_bindings,
    ensure_form_bindings,
    ensure_panel_bindings,
)
from penna.cli.screen.controls import (
    COALESCED_TICK_S,
    CompletionMenuControl,
    DeferredEchoLine,
    DeferredEchoPrompt,
    OutputControl,
    Question,
    UiContext,
    WaitingControl,
)
from penna.cli.screen.overlays import (
    activity_fragments,
    choice_fragments,
    collapse_known_pastes,
    collapse_paste,
    copy_response_with_notice,
    expand_pastes,
    extract_attachments_from_text,
    format_attachment_marker,
    format_echo_prompt,
    hint_fragments,
    history_tally,
    is_truecolor_terminal,
    prompt_fragments,
    resolve_footer_selection,
    rich_fragments,
    rule_fragments,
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
from penna.cli.theme import current_theme, no_color_enabled
from penna.cli.tui_state import (
    AppStateStore,
    Focus,
    focus_of,
    set_pending_approvals,
    unseen,
)
from penna.config.primitives import env_raw

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Protocol

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.history import History
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyPressEvent
    from prompt_toolkit.output import Output
    from rich.console import Console
    from rich.text import Text

    from penna.cli.ask_form import QuestionForm
    from penna.cli.bootstrap import BootstrapState
    from penna.cli.history import PennaHistory
    from penna.cli.panels.btw import BtwOverlayState
    from penna.cli.tui_state import Choice
    from penna.utils import events as ev
    from penna.utils.attachments import AttachmentError, PromptInput, UserAttachment

    class _AttachmentsApi(Protocol):
        MAX_ATTACHMENTS_PER_MESSAGE: int
        AttachmentError: type[AttachmentError]
        PromptInput: type[PromptInput]

        def detect_dropped_paths(self, text: str) -> list[Path] | None: ...
        def load_file_attachment(self, path: Path) -> UserAttachment: ...

    class _PanelLike(Protocol):
        editing: bool
        field: Buffer
        redraw: Callable[[], None]

        def render(self, width: int, height: int) -> Fragments: ...

_NO_FIELD = ConditionalContainer(Window(), filter=Never())

CHOICE_GUARD_S = 0.5
STATUS_TTL_S = 0.4
STATUS_IDLE_S = 5.0
NOTICE_TTL_S = 4.0
FRAME_S = 1 / 30
TICK_S = COALESCED_TICK_S
IDLE_POLL_S = 0.5
DIGEST_POLL_S = 0.25
BUSY_LINGER_S = 1.0
_DIRTY_REGIONS = ("status", "footer", "tasks", "activity", "panel", "transcript")
SPINNER = "·◇◈◆❖"
INTERRUPT_HINT = "Esc 中斷"
# ? 打開的快捷鍵說明（輸入框空白時）：兩欄排，再按 ? 或 Esc 關閉，打字也會關掉
SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("Enter", "送出（執行中：排入下個回合邊界）"), ("Alt+Enter / Ctrl+J", "換行（支援的終端機也可用 Shift+Enter）"),
    ("Esc", "關補全 · 中斷 · 清空輸入 · 空白連按兩下回溯"), ("Ctrl+C", "清空輸入 · 中斷 · 按兩次離開"),
    ("↑ / ↓", "歷史 · 取回排隊的訊息"), ("Ctrl+R", "搜尋歷史"),
    ("Shift+Tab", "切換模式"), ("Ctrl+O", "展開/收合全部工具輸出"), ("Ctrl+T", "顯示/隱藏任務清單"),
    ("Ctrl+V / Alt+V", "貼上剪貼簿圖片或檔案（支援拖曳）"),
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
                 history: History | PennaHistory | None = None, input: Input | None = None, output: Output | None = None, mouse: bool = True,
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
        self.on_submit: Callable[[str | PromptInput | DeferredEchoPrompt | None], None] | None = None
        self._pending: list[str | PromptInput | DeferredEchoPrompt | None] = []
        self.on_interrupt: Callable[[], bool] | None = None
        self.on_cycle_mode: Callable[[], str] | None = None
        self.on_toggle_expand: Callable[[], Any] | None = None
        self.get_last_assistant_text: Callable[[], str | None] | None = None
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
        self._default_waiting: Callable[[], tuple[list[str], list[str]]] | None = None
        self.waiting_ordered: Callable[[], list[tuple[str, str]]] | None = None
        self.take_back: Callable[[], str | None] = lambda: None
        self.is_idle: Callable[[], bool] = lambda: True
        self.mode_fn: Callable[[], str] | None = None
        self.guard_s = guard_s
        self.clock = clock
        self.question: Question | None = None
        self.panel: _PanelLike | None = None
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
        self.activity_digest_fn: Callable[[], Any] | None = None    # 閒置時檢查背景活動是否變動（更新狀態列與底部面板）
        self._last_activity_digest: object = None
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
        self._ticker: asyncio.Task[None] | None = None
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
        self.is_remote: bool = False
        self._completer_obj: Completer | None = None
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
        self._output_window = caret_window(
            OutputControl(self),
            lambda: self._panel_field[0] if self._panel_field is not None else None,
        )
        self._panel_field: tuple[Window, Any] | None = None
        self.form: QuestionForm | None = None           # 全螢幕的 AskUser 表單，畫在輸出區
        self._form_fields: list[tuple[Window, Any]] = []
        self._form_done: asyncio.Future[object] | None = None
        self._form_quiet = 0.0
        self.show_shortcuts = False
        self._pastes: dict[str, str] = {}       # 收合的標記 → 原文
        self._paste_count = 0
        self._attachments: dict[str, UserAttachment] = {}
        self._attachment_count = 0
        self._completion_control = CompletionMenuControl(self)
        showing_completion = Condition(lambda: self.question is None and menu_open(self.input_area.buffer))

        def _render_activity() -> Fragments:
            state = self.ui.store.get()
            if state.activity is None:
                return []
            return activity_fragments(
                max(1, self.transcript.width),
                activity=state.activity,
                tools=state.tools,
                request_started=state.request_started,
                spin=self._spin,
                spec=self.spinner_spec,
                encoding=output_encoding(self.output, self._console),
                now=self.clock(),
                interruptible=self.focus() in _INTERRUPTIBLE,
                interrupt_hint=INTERRUPT_HINT,
            )

        self.memory_activity_fn: Callable[[], list[tuple[str, str]]] | None = None

        def _render_memory_activity() -> FormattedText:
            return FormattedText(self.memory_activity_fn() if self.memory_activity_fn is not None else [])

        no_panel = Condition(lambda: self.panel is None)
        body = HSplit([
            self._output_window,
            DynamicContainer(lambda: self._panel_field[1] if self._panel_field is not None else _NO_FIELD),
            ConditionalContainer(Window(FormattedTextControl(_render_activity), height=1),
                                 filter=no_panel & Condition(lambda: self.ui.store.get().activity is not None)),
            ConditionalContainer(Window(FormattedTextControl(_render_memory_activity), dont_extend_height=True),
                                 filter=no_panel & Condition(lambda: bool(_render_memory_activity()))),
            ConditionalContainer(Window(FormattedTextControl(self._task_fragments), dont_extend_height=True),
                                 filter=no_panel & Condition(lambda: bool(self._task_fragments()))),
            ConditionalContainer(
                HSplit([
                    Window(FormattedTextControl(self._rule_fragments), height=1, char="─", style=lambda: f"fg:{current_theme().rule}",
                           align=WindowAlign.RIGHT),
                    ConditionalContainer(Window(FormattedTextControl(self._choice_fragments), dont_extend_height=True,
                                                wrap_lines=True),
                                         filter=Condition(lambda: self.question is not None and bool(self.question.choices))),
                    ConditionalContainer(
                        caret_window(
                            FormattedTextControl(lambda: self.form.render() if self.form is not None else []),
                            lambda: self._panel_field[0] if self._panel_field is not None else None,
                            dont_extend_height=True,
                            wrap_lines=True,
                        ),
                        filter=Condition(lambda: self.form is not None),
                    ),
                    ConditionalContainer(
                        Window(FormattedTextControl(self._btw_fragments), dont_extend_height=True),
                        filter=Condition(lambda: self.btw is not None),
                    ),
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
                ]),
                filter=no_panel,
            ),
        ])
        self.app = Application(layout=Layout(body, focused_element=self.input_area), key_bindings=build_key_bindings(self),
                               full_screen=True, mouse_support=Condition(lambda: self._mouse_enabled), input=input,
                               output=self.sync if self.sync is not None else output,
                               **({"color_depth": ColorDepth.DEPTH_1_BIT} if no_color_enabled() else {}))
        install_safe_win32_handles(self.app.input)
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
        self.input_area.buffer.on_text_changed += self._prune_stale_attachments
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
        buf.history = history
        record = getattr(history, "record", None)
        if record is not None:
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
        return bool(self.input_area.buffer.text.strip()) or bool(self._attachments)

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

    def _on_render_start(self, _app: Application[object]) -> None:
        self._rendered_writes = self._writes

    def _on_frame(self, _app: Application[object]) -> None:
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
            frags.extend(rich_fragments(self._status_console, line))
        self._task_cache = (width, epoch, frags)
        self._dirty.discard("tasks")
        return frags

    @property
    def in_footer(self) -> bool:
        return self._footer_sel is not None

    def _footer_pause_fade(self) -> bool:
        return self.panel is not None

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
        resolved = resolve_footer_selection(self._footer_sel, self._footer_order, ids)
        if resolved is None:
            self._select_footer(None)
            return None
        self._footer_sel = resolved
        self._footer_order = ids
        return resolved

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
            line_frags = rich_fragments(self._status_console, line)
            frags.extend(line_frags if line_frags else [("", "")])
        self._footer_cache = (width, sel, pause_fade, epoch, frags)
        self._dirty.discard("footer")
        return frags

    def open_activity_viewer(
        self,
        *,
        initial_id: str | None = None,
        initial_subview: str = "list",
        single_item: bool = False,
    ) -> bool:
        """開啟背景活動檢視器（/jobs）或單項 Subagent 逐字稿檢視（Live Task Dock Enter）。"""
        if self.panel is not None or self.on_open_activity_viewer is None:
            return False
        cb = self.on_open_activity_viewer
        panel = cb(initial_id=initial_id, initial_subview=initial_subview, single_item=single_item)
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
            if animate_spinner:
                spin_s = max(0.06, min(0.5, spec.interval_ms / 1000.0))
                sleep_s = min(COALESCED_TICK_S, spin_s) if (busy or dock_active) else spin_s
            elif live_panel or (not panel_open and (busy or dock_active)):
                sleep_s = COALESCED_TICK_S
            else:
                sleep_s = IDLE_POLL_S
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

                last_footer_sec, last_digest_at = self._poll_activity_and_dock(
                    now, sec, last_footer_sec, last_digest_at
                )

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
                logger.debug("status tick failed", exc_info=True)

    def _poll_activity_and_dock(
        self, now: float, sec: int, last_footer_sec: int, last_digest_at: float
    ) -> tuple[int, float]:
        digest_changed = False
        if self.activity_digest_fn is not None and (
            now < last_digest_at or now - last_digest_at >= DIGEST_POLL_S
        ):
            last_digest_at = now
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
        self._notice_until: float | None = None
        self.show_shortcuts = False

    def _prune_stale_attachments(self, buf: Buffer) -> None:
        if self._swapping_draft or self.question is not None or not self._attachments:
            return
        strip_stale_attachments(buf.text, self._attachments)

    @staticmethod
    def _attachments_api() -> _AttachmentsApi:
        import penna.utils.attachments as attachments_mod

        return attachments_mod

    def try_attach_dropped_paths(self, text: str) -> bool:
        """Convert pasted terminal drag-and-drop file paths into composer attachment chips."""
        api = self._attachments_api()
        paths = api.detect_dropped_paths(text)
        if not paths:
            return False
        loaded: list[UserAttachment] = []
        errors: list[str] = []
        for path in paths[:api.MAX_ATTACHMENTS_PER_MESSAGE]:
            try:
                loaded.append(api.load_file_attachment(path))
            except api.AttachmentError as err:
                msg = f"[附加失敗] {path.name}: {err}"
                errors.append(str(err))
                self.write(msg + "\n")
        if loaded:
            self.attach_items(loaded)
        elif errors:
            self.notice = f"附加失敗：{errors[0]}"
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()
        return True

    def attach_items(
        self,
        items: Sequence[UserAttachment],
        *,
        insert_markers: bool = True,
    ) -> list[str]:
        """Register validated attachments as composer chips and optionally insert markers into the buffer."""
        if not items:
            return []
        max_items = self._attachments_api().MAX_ATTACHMENTS_PER_MESSAGE
        buf = self.input_area.buffer
        if self.question is None and self._attachments and insert_markers:
            strip_stale_attachments(buf.text, self._attachments)
        room = max_items - len(self._attachments)
        if room <= 0:
            self.notice = f"每則訊息最多附加 {max_items} 個圖片或檔案"
            if self._loop is not None and not self.closed and self.app.is_running:
                self.app.invalidate()
            return []
        accepted = list(items)[:room]
        dropped = len(items) - len(accepted)
        markers: list[str] = []
        for att in accepted:
            self._attachment_count += 1
            marker = format_attachment_marker(att, self._attachment_count)
            self._attachments[marker] = att
            markers.append(marker)
        if insert_markers and markers:
            delete_selection(buf)
            before = buf.document.text_before_cursor
            after = buf.document.text_after_cursor
            sep = " " if (before and not before[-1].isspace()) else ""
            chunk = sep + " ".join(markers) + " "
            buf.set_document(
                Document(before + chunk + after, cursor_position=len(before) + len(chunk)),
                bypass_readonly=True,
            )
            self._on_draft_changed(buf)
        if dropped > 0:
            self.notice = f"已附加 {len(markers)} 項（超過上限 {max_items}，略過 {dropped} 項）"
        else:
            self.notice = f"已附加 {len(markers)} 項（刪除標記可移除，按 Enter 送出）"
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()
        return markers

    def clear_attachments(self) -> int:
        """Remove all pending attachment markers from the composer buffer and internal map."""
        if not self._attachments:
            return 0
        count = len(self._attachments)
        buf = self.input_area.buffer
        cleaned, _ = extract_attachments_from_text(buf.text, self._attachments)
        self._attachments.clear()
        self._swapping_draft = True
        try:
            buf.set_document(Document(cleaned, cursor_position=len(cleaned)), bypass_readonly=True)
        finally:
            self._swapping_draft = False
        self._on_draft_changed(buf)
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()
        return count

    def _has_attachments_only(self) -> bool:
        if not self._attachments:
            return False
        buf = self.input_area.buffer
        if not buf.text:
            return True
        clean, _ = extract_attachments_from_text(buf.text, self._attachments)
        return not clean.strip()

    def _has_composer_draft(self) -> bool:
        if self._saved_draft_nonempty:
            return True
        if self.question is not None:
            return False
        return bool(self.input_area.text.strip()) or bool(self._attachments)

    def _on_draft_changed(self, _buf: Buffer) -> None:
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
        mark, self._paste_count = collapse_paste(text, self._pastes, self._paste_count)
        return mark

    def expand_pastes(self, text: str) -> str:
        return expand_pastes(text, self._pastes)

    def collapse_known_pastes(self, text: str) -> str:
        """反過來：原文換回標記，回顯與 ↑ 取回時不會把整段貼上攤開。"""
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
        at_bottom = self.transcript.at_bottom()
        state = self.ui.store.get()
        return rule_fragments(
            width=self.transcript.width,
            at_bottom=at_bottom,
            position=(0, 0) if at_bottom else self.transcript.position(),
            pending_approvals=state.pending_approvals,
            unseen_output=state.unseen_output,
            tally=history_tally(self.input_area.buffer),
        )

    def _hint_fragments(self) -> Fragments:
        """輸入框下方那一行：有通知時顯示通知，否則顯示目前焦點能用的按鍵。"""
        focus = self.focus()
        empty_input = not self.input_area.text
        in_footer = self._footer_sel is not None
        has_status = self._status_fn is not None
        selectable_count: int | None = None
        if (
            self.footer_selectable_fn is not None
            and not self.notice
            and not (self.starting_up and not has_status and not in_footer)
            and not in_footer
            and focus == Focus.COMPOSER
            and empty_input
        ):
            selectable_count = len(self._footer_selectable())
        return hint_fragments(
            notice=self.notice,
            starting_up=self.starting_up,
            has_status=has_status,
            in_footer=in_footer,
            focus=focus,
            empty_input=empty_input,
            footer_visible_rows=self._footer_visible_rows,
            footer_selectable_rows=selectable_count,
        )

    def _choice_fragments(self) -> Fragments:
        return choice_fragments(self.question, max(3, self.output.get_size().rows - 9))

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
        return status_prefix(self._mouse_enabled)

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
        frags = rich_fragments(self._status_console, text) if text is not None else []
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
        """和選單一樣：打字打到一半跳出的表單，要停手滿 guard_s 才收鍵。"""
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
        form = self.form
        if form is not None and form.on_text_row and not form.done:
            self._panel_field = self._form_fields[form.tab]
            focus_window(self.app, self._panel_field[0])
        else:
            focus_window(self.app, self._output_window)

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

    def _commit_completion(self, chosen: Completion, *, submit_if_command: bool) -> None:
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
    def _unambiguous(buf: Buffer, completions: list[Completion]) -> Completion | None:
        """沒有用方向鍵選的時候，Enter 只在不會改掉使用者打的字時才補全：@ 路徑照舊補第一個；
        斜線指令要是唯一的候選、而且是打的字往後補，不然照打的送出（/<skill> 不會被換成相近的內建指令）。"""
        return unambiguous_completion(buf, completions)

    def _submit(self) -> None:
        buf = self.input_area.buffer
        raw_text = buf.text
        if self.question is not None:
            if self._settled():
                self._answer(raw_text.strip() if self.question.choices else raw_text, raw_text.strip())
            return
        continued = strip_continuation(raw_text)
        if continued is not None:
            buf.document = Document(continued + "\n")
            return
        clean_raw, attachments = extract_attachments_from_text(raw_text, self._attachments)
        clean_text = self.expand_pastes(clean_raw)
        has_text = bool(clean_text.strip())
        blank = not has_text and not attachments
        record = getattr(buf.history, "record", None)
        if record is not None and has_text and self.is_idle():
            record(clean_text)
        self._attachments.clear()
        buf.reset(append_to_history=has_text)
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
        echo_text = self.collapse_known_pastes(raw_text) if raw_text.strip() else ""
        if self._request_running or any(self.waiting()):
            if attachments:
                self._deliver(DeferredEchoPrompt(text=clean_text, attachments=attachments, echo_text=echo_text))
            else:
                self._deliver(DeferredEchoLine(clean_text))        # 單一佇列：執行中排入下個回合邊界注入
            return
        parts = clean_text.strip().split(None, 1)
        is_ephemeral_btw = (
            not attachments
            and bool(parts)
            and parts[0].lower() == "/btw"
            and len(parts) > 1
            and bool(parts[1].strip())
        )
        if not is_ephemeral_btw:
            self.echo_prompt(echo_text if attachments else clean_text)
        if attachments:
            prompt_cls = self._attachments_api().PromptInput
            self._deliver(prompt_cls(text=clean_text, attachments=attachments))
        else:
            self._deliver(clean_text)

    def echo_prompt(self, text: str) -> None:
        shown = self.collapse_known_pastes(text)
        self.console.print(format_echo_prompt(shown, self.console.encoding), soft_wrap=True)

    def _deliver(self, line: str | PromptInput | DeferredEchoPrompt | None) -> None:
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

    async def open_panel(self, panel: _PanelLike) -> bool:
        async with self._ask_lock:
            if self.closed:
                return False
            ensure_panel_bindings(self)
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
                self.mark_dirty("status", "footer")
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
            ensure_form_bindings(self)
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

    def set_btw_overlay(self, overlay: BtwOverlayState | None) -> None:
        """Show, replace, or clear the ephemeral /btw overlay without touching _ask_lock."""
        if self._loop is not None and self._thread_id is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.set_btw_overlay, overlay)
            except RuntimeError:
                pass
            return
        prev = self.btw
        if prev is not None and prev is not overlay and prev.is_active:
            prev.cancel()
        self.btw = overlay
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()

    def refresh_btw_overlay(self) -> None:
        """Schedule a coalesced redraw for live /btw streaming deltas."""
        if self._loop is not None and self._thread_id is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.refresh_btw_overlay)
            except RuntimeError:
                pass
            return
        self._request_frame()

    def dismiss_btw(self) -> bool:
        """Dismiss a finished /btw overlay cleanly without leaving clutter in the transcript."""
        overlay = self.btw
        if overlay is None or overlay.is_active:
            return False
        self.btw = None
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()
        return True

    def handle_btw_escape(self) -> bool:
        """Cancel an active /btw (leaving the main turn untouched) or dismiss a finished overlay."""
        overlay = self.btw
        if overlay is None:
            return False
        if overlay.is_active:
            overlay.cancel()
            self.btw = None
            self.notice = "已取消側問（/btw）"
        else:
            self.btw = None
        if self._loop is not None and not self.closed and self.app.is_running:
            self.app.invalidate()
        return True

    def _btw_fragments(self) -> FormattedText:
        overlay = self.btw
        if overlay is None:
            return FormattedText([])
        return FormattedText(overlay.render_fragments(max(24, self.transcript.width)))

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
                if self.form is not None:
                    self.form.handle("c-c")
                if self._form_done is not None and not self._form_done.done():
                    self._form_done.set_result(None)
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
            detach_win32_input_handle(self.app.input)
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

    def replay(self) -> None:
        """Rich 一律產生 24 位元色，原樣寫給只認 256 色的終端機會顯示錯，而 prompt_toolkit 會依輸出的色彩深度轉換。"""
        if self._replayed:
            return
        self._replayed = True
        if self._vt and is_truecolor_terminal(self.app.color_depth):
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
            from prompt_toolkit.shortcuts import print_formatted_text

            print_formatted_text(FormattedText(frags), end="", output=self.output)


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
