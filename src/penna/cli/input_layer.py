"""Interactive input router, queued line buffer, and prompt choice helpers."""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import logging
import sys
import threading
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar, runtime_checkable

from rich.console import Console
from rich.text import Text

from penna.cli.ask_form import (
    QuestionForm,
    add_form_bindings,
    parse_reply,
    print_question,
    skipped_answer,
)
from penna.cli.completion import make_completer
from penna.cli.history import PennaHistory, make_history
from penna.cli.inbox_wiring import hydrate_inbox_item
from penna.cli.keymap import (
    ESC_TIMEOUT_S,
    add_edit_bindings,
    add_ignore_alt_chords,
    add_prompt_bindings,
    add_single_line_paste,
    caret_window,
    delete_selection,
    field_fragments,
    focus_window,
    hidden_field,
    install_vt_parser_guard,
    strip_continuation,
)
from penna.cli.panels.panel import ModelsCallbacks, SettingsPanel, add_panel_bindings
from penna.cli.screen.controls import DeferredEchoLine, DeferredEchoPrompt, PanelLike
from penna.cli.steering import InputGuard, SteerInput
from penna.cli.tui_state import Choice
from penna.context.session import SessionControllerError
from penna.context.session_inbox import InboxBackpressureError
from penna.utils import events as ev
from penna.utils.attachments import PromptInput

if TYPE_CHECKING:
    from typing import TextIO

    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import History
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.output import Output

    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.session import Session

_T = TypeVar("_T")
logger = logging.getLogger(__name__)


@runtime_checkable
class _MarshalPanel(Protocol):
    on_set: Callable[[str, object, str], object]
    on_constant: Callable[[str, str | None, str], object] | None

    def get_models(self) -> object: ...


@dataclass
class _ChoiceState:
    idx: int
    free_mode: bool = False
    result: str | None = None
    cancelled: bool = False


def _as_pt_history(history: PennaHistory) -> History:
    from prompt_toolkit.history import History

    class _PromptHistoryAdapter(History):
        def __init__(self, inner: PennaHistory) -> None:
            super().__init__()
            self._inner = inner

        async def load(self) -> AsyncGenerator[str, None]:
            async for item in self._inner.load():
                yield item

        def get_strings(self) -> list[str]: return self._inner.get_strings()
        def load_history_strings(self) -> Iterable[str]: return self._inner.load_history_strings()
        def append_string(self, string: str) -> None: self._inner.append_string(string)
        def store_string(self, string: str) -> None: self._inner.store_string(string)
        def record(self, text: str) -> None: self._inner.record(text)

        @property
        def count(self) -> int: return self._inner.count

        @property
        def limit(self) -> int: return self._inner.limit

    return _PromptHistoryAdapter(history)

CHOICE_PLACEHOLDER = "(type something)"
CHOICE_HINT = "↑↓ 選擇 · Enter 確認 · Esc 取消"
CHOICE_HINT_FREE = "↑↓ 選擇或直接輸入 · Enter 確認 · Esc 取消"
FALLBACK_NOTICE = "互動選單未啟用（未安裝 prompt_toolkit）"
PANEL_MAX_ROWS = 32


def _has_prompt_toolkit() -> bool:
    return importlib.util.find_spec("prompt_toolkit") is not None


def format_choice_prefix(index_1based: int, key: str) -> str:
    """Avoid duplicate `1. [1]` when a choice's key already matches its 1-based ordinal."""
    return f"{index_1based}." if key == str(index_1based) else f"{index_1based}. [{key}]"


def _match_choice(raw: str, choices: list[Choice], *, default: str | None, allow_free_text: bool) -> str | None:
    ans = raw.strip()
    if not ans:
        if default is not None:
            low_def = default.lower()
            for ch in choices:
                if ch.key.lower() == low_def or (ch.value is not None and ch.value.lower() == low_def):
                    return ch.resolved_value()
            return default
        return "" if allow_free_text else None

    low = ans.lower()
    for ch in choices:
        if ch.key.lower() == low:
            return ch.resolved_value()
    for ch in choices:
        if ch.value is not None and ch.value.lower() == low:
            return ch.resolved_value()
    if ans.isdigit():
        idx = int(ans)
        if 1 <= idx <= len(choices):
            return choices[idx - 1].resolved_value()
    if allow_free_text:
        return ans
    return None


def _is_command(line: str) -> bool:
    return line.strip().startswith(("/", "!"))


def parse_btw_command(line: str) -> tuple[bool, str]:
    """Return ``(True, question)`` when ``line`` invokes ``/btw``, else ``(False, "")``."""
    stripped = str(line).strip()
    if not stripped.startswith("/"):
        return False, ""
    parts = stripped.split(None, 1)
    if parts[0].lower() != "/btw":
        return False, ""
    return True, parts[1].strip() if len(parts) > 1 else ""


QueueItem = str | PromptInput | DeferredEchoPrompt


def _item_has_attachments(item: QueueItem) -> bool:
    return False if isinstance(item, str) else bool(item.attachments)

def _item_text(item: QueueItem) -> str:
    return str(item) if isinstance(item, str) else item.text

def _item_display(item: QueueItem) -> str:
    if isinstance(item, DeferredEchoPrompt):
        return item.echo_text or item.text or f"[{len(item.attachments)} 個附件]"
    if isinstance(item, str):
        return str(item)
    if item.attachments:
        chips = " ".join(
            f"[圖片: {a.display_name()}]" if hasattr(a, "display_name") else f"[檔案: {a.name}]"
            for a in item.attachments
        )
        return f"{chips} {item.text}".strip() if item.text else chips
    return item.text

def _item_is_blank(item: QueueItem) -> bool:
    return not _item_has_attachments(item) and not _item_text(item).strip()

def _item_is_command(item: QueueItem) -> bool:
    return not _item_has_attachments(item) and _is_command(_item_text(item))

_UNSET = object()

@dataclass(frozen=True)
class _HeldItem:
    seq: int
    line: QueueItem

@dataclass(frozen=True)
class _ClaimedHeld:
    queue_seq: int
    inbox_seq: int
    line: QueueItem

@dataclass(frozen=True)
class _DrainedMeta:
    seq: int
    key: str
    raw: QueueItem
    deferred: bool
    inbox_seq: int | None = None

class WaitingLines(asyncio.Queue["QueueItem | None"]):
    def _init(self, maxsize: int) -> None:
        self._queue: deque[QueueItem | None] = deque()

    def __init__(
        self, on_change: Callable[[], None] | None = None, alloc_seq: Callable[[], int] | None = None,
    ) -> None:
        super().__init__()
        self._on_change = on_change
        self._local_seq = 0
        self._alloc_seq = alloc_seq or self._next_local_seq
        self._seqs: deque[int | None] = deque()
        self._pending_seq: int | None | object = _UNSET
        self._last_get_seq: int | None = None

    def _next_local_seq(self) -> int:
        self._local_seq += 1
        return self._local_seq

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    def _put(self, item: QueueItem | None) -> None:
        raw_seq = self._pending_seq
        seq = (None if item is None else self._alloc_seq()) if raw_seq is _UNSET else (raw_seq if isinstance(raw_seq, int) else None)
        super()._put(item)
        self._seqs.append(seq)
        self._changed()

    def _get(self) -> QueueItem | None:
        item = super()._get()
        self._last_get_seq = self._seqs.popleft() if self._seqs else None
        self._changed()
        return item

    def put_with_seq(self, item: QueueItem | None, seq: int | None) -> None:
        self._pending_seq = seq
        try:
            self.put_nowait(item)
        finally:
            self._pending_seq = _UNSET

    def get_nowait_with_seq(self) -> tuple[QueueItem | None, int | None]:
        item = self.get_nowait()
        return item, self._last_get_seq

    def snapshot(self) -> list[QueueItem]:
        return [line for line in self._queue if line is not None]

    def snapshot_with_seq(self) -> list[tuple[int, QueueItem]]:
        return [(seq if seq is not None else 0, line) for line, seq in zip(self._queue, self._seqs) if line is not None]

    def earliest_seq(self) -> int | None:
        seqs = [seq for line, seq in zip(self._queue, self._seqs) if line is not None and seq is not None]
        return min(seqs) if seqs else None

    def peek_highest(self, accept: Callable[[QueueItem], bool] = lambda line: True) -> tuple[int, int] | None:
        best_i: int | None = None
        best_seq = -1
        for i, (line, seq) in enumerate(zip(self._queue, self._seqs)):
            if line is not None and accept(line):
                s = seq if seq is not None else -1
                if best_i is None or s >= best_seq:
                    best_i, best_seq = i, s
        return None if best_i is None else (best_seq, best_i)

    def pop_at(self, index: int) -> QueueItem:
        line = self._queue[index]
        del self._queue[index]
        del self._seqs[index]
        self._changed()
        if line is None:
            raise ValueError("Cannot pop EOF sentinel from WaitingLines")
        return line


class InputRouter:
    def __init__(
        self,
        console: Console | None,
        *,
        commands: list[tuple[str, str]] | None = None,
        force_fallback: bool = False,
        stdin: TextIO | None = None,
        workdir: Path | None = None,
        pt_input: Input | None = None,
        pt_output: Output | None = None,
        read_denied: Callable[[], Callable[[Path], bool] | None] | None = None,
        is_remote: bool = False,
        session: Session | None = None,
    ) -> None:
        self.console = console
        self.read_denied = read_denied      # @ 補全不列出讀取被拒絕的檔案
        self.is_remote = is_remote
        self._pt_input = pt_input
        self._pt_output = pt_output
        self.workdir = Path(workdir) if workdir is not None else Path.cwd()
        self.on_cycle_mode: Callable[[], str] | None = None
        self._toolbar_text = ""
        self._seq = 0
        self._session: Session | None = session
        self._inbox_seq_by_queue_seq: dict[int, int] = {}
        self._claimed_held: dict[int, _ClaimedHeld] = {}
        self.prompts = WaitingLines(self._waiting_changed, alloc_seq=self._next_seq)  # 單一佇列：執行中 Enter 排入，於下個回合邊界溫和注入
        self._waiters: list[asyncio.Future[str]] = []
        self._held: list[_HeldItem] = []
        self._drained_meta: list[_DrainedMeta] = []   # drain_steer 交出項目的原序號與回顯屬性，交還時還原 FIFO 順序與 DeferredEchoLine
        self._loop: asyncio.AbstractEventLoop | None = None
        self.eof = False
        self.on_interrupt: Callable[[], object] | None = None
        self.on_btw: Callable[[str], object] | None = None
        self._commands: list[tuple[str, str]] = list(commands or [])
        self._force_fallback = force_fallback
        self._stdin = stdin
        self._started = False
        self._tty_session: PromptSession[str] | None = None
        self._history: History | PennaHistory | None = None
        self._ask_session: PromptSession[str] | None = None
        self._tty_executor: ThreadPoolExecutor | None = None
        self._tty_lock: asyncio.Lock | None = None
        self.screen: FullScreen | None = None
        self.prompt_lock: asyncio.Lock | None = None
        self.on_notice: Callable[[str], None] | None = None
        self.on_status_flush: Callable[[], None] | None = None
        self._active_guard: InputGuard | None = None
        self._steering_depth = 0
        self._steer = SteerInput(self, on_take_back=self.take_back)

    @property
    def has_waiters(self) -> bool:
        """Return True when an approval or question prompt is awaiting user input."""
        return bool(self._waiters)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def set_session(self, session: Session | None) -> None:
        """Bind or switch the Lead Session backing conversational inbox durability."""
        if session is not self._session:
            self._inbox_seq_by_queue_seq.clear()
            self._claimed_held.clear()
        self._session = session

    def mark_interrupted(self) -> None:
        self._steer.mark_interrupted()

    def restore_draft_or_notice(self, drained: Sequence[QueueItem]) -> None:
        self._steer.restore_draft_or_notice(drained)

    @asynccontextmanager
    async def steering(self) -> AsyncIterator[None]:
        self._steering_depth += 1
        try:
            async with self._steer.scope():
                yield
        finally:
            self._steering_depth = max(0, self._steering_depth - 1)

    def take_status(self, bar: Text) -> bool:
        return self._steer.take_status(bar)

    @property
    def steer_live(self) -> bool:
        return self._steer.live

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._commands = list(commands)

    def attach_screen(self, screen: FullScreen) -> None:
        self.screen = screen
        screen.on_submit = self._deliver
        screen.on_interrupt = lambda: bool(self.on_interrupt is not None and self.on_interrupt())
        screen.on_cycle_mode = lambda: str(self.on_cycle_mode() or "") if self.on_cycle_mode is not None else ""
        screen.waiting = self.waiting
        screen._default_waiting = self.waiting
        screen.waiting_ordered = self.waiting_ordered
        screen.take_back = self.take_back
        screen.read_denied = self.read_denied
        screen.is_remote = self.is_remote
        for line in screen.take_pending():
            self._deliver(line)

    def _stdin_is_tty(self) -> bool:
        stream = sys.stdin if self._stdin is None else self._stdin
        isatty = getattr(stream, "isatty", None)
        if not callable(isatty):
            return False
        try:
            return bool(isatty())
        except (OSError, ValueError):
            return False

    @property
    def is_interactive_tty(self) -> bool:
        if self.screen is not None:
            return True
        if self._force_fallback:
            return False
        return self._stdin_is_tty() and _has_prompt_toolkit()

    @property
    def fallback_notice(self) -> str | None:
        if not self._force_fallback and self._stdin_is_tty() and not _has_prompt_toolkit():
            return FALLBACK_NOTICE
        return None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._started:
            return
        self._started = True
        if self.screen is not None:
            return
        if self.is_interactive_tty:
            self._tty_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="penna-tty-input")
            self._tty_lock = asyncio.Lock()
            self._tty_session = self._build_prompt_session()
            return
        threading.Thread(target=self._reader, daemon=True).start()

    def _make_key_bindings(self) -> KeyBindings | None:
        try:
            from prompt_toolkit.key_binding import KeyBindings
        except ImportError:
            return None
        kb = KeyBindings()

        def _cycle_mode(event: KeyPressEvent) -> None:
            text = self._cycle_mode_from_prompt_thread()
            if text is not None:
                self._toolbar_text = text
                event.app.invalidate()

        add_prompt_bindings(kb, on_cycle_mode=_cycle_mode)
        return kb

    def _cycle_mode_from_prompt_thread(self, timeout: float = 2.0) -> str | None:
        loop, hook = self._loop, self.on_cycle_mode
        if loop is None or hook is None:
            return None
        done: concurrent.futures.Future[str] = concurrent.futures.Future()

        def _run() -> None:
            try:
                done.set_result(str(hook() or ""))
            except Exception as exc:  # noqa: BLE001 - report mode cycle failure back to prompt thread
                done.set_result(f"切換失敗：{exc}")

        try:
            loop.call_soon_threadsafe(_run)
            return done.result(timeout)
        except (RuntimeError, concurrent.futures.TimeoutError):
            return None

    def _build_prompt_session(self) -> PromptSession[str]:
        from prompt_toolkit import PromptSession

        install_vt_parser_guard()
        hist = make_history()
        self._history = hist
        return PromptSession(
            history=_as_pt_history(hist),
            completer=make_completer(lambda: self._commands, self.workdir, self.read_denied, is_remote=self.is_remote),
            complete_while_typing=True,
            key_bindings=self._make_key_bindings(),
            bottom_toolbar=lambda: self._toolbar_text or None,
        )

    def _reader(self) -> None:
        loop = self._loop
        if loop is None:
            return
        while True:
            try:
                line: str | None = input()
            except (EOFError, KeyboardInterrupt):
                line = None
            try:
                loop.call_soon_threadsafe(self._deliver, line)
            except RuntimeError:
                return
            if line is None:
                return

    def _emit_notice_msg(self, msg: str) -> None:
        if self.screen is not None:
            self.screen.notice = msg
            self.screen.app.invalidate()
        elif self.on_notice is not None:
            self.on_notice(msg)
        elif self.console is not None:
            self.console.print(Text(msg, style="yellow"))

    def _emit_btw_usage(self) -> None:
        self._emit_notice_msg("用法：/btw <問題>")

    def _session_writable(self) -> Session | None:
        sess = self._session
        if sess is None or getattr(sess, "controller_read_only", False):
            return None
        return sess

    def _enqueue_to_inbox(self, line: QueueItem, queue_seq: int) -> bool:
        if _item_is_blank(line) or _item_is_command(line) or (sess := self._session_writable()) is None:
            return True
        atts = () if isinstance(line, str) else line.attachments
        try:
            item = sess.enqueue_inbox(_item_text(line), attachments=atts, source="user", sender="user")
        except InboxBackpressureError as err:
            self._emit_notice_msg(f"待處理佇列已滿（{err.pending}/{err.limit}），請先等待或中斷後再送出")
            return False
        except (SessionControllerError, RuntimeError) as err:
            self._emit_notice_msg(f"無法寫入待處理佇列：{err}")
            return False
        self._inbox_seq_by_queue_seq[queue_seq] = item.seq
        return True

    def _try_handle_btw(self, line: str) -> bool:
        is_btw, question = parse_btw_command(line)
        if not is_btw or self.on_btw is None or self._waiters:
            return False
        running = self._steering_depth > 0 or self._steer.live or (self.screen is not None and not self.screen.is_idle())
        if not running:
            return False
        if not question:
            self._emit_btw_usage()
            return True
        self.on_btw(question)
        return True

    def _deliver(self, line: QueueItem | None) -> None:
        if line is None:
            self.eof = True
            for fut in self._waiters:
                if not fut.done():
                    fut.set_exception(EOFError())
            self._waiters.clear()
            self.prompts.put_nowait(None)
            return
        if isinstance(line, str) and self._try_handle_btw(line):
            return
        while self._waiters:
            fut = self._waiters.pop(0)
            if not fut.done():
                fut.set_result(_item_text(line))
                return
        queue_seq = self._next_seq()
        if not self._enqueue_to_inbox(line, queue_seq):
            return
        self.prompts.put_with_seq(line, queue_seq)

    def close(self) -> None:
        executor, self._tty_executor = self._tty_executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    async def _run_tty(self, fn: Callable[[], _T]) -> _T:
        if self._tty_executor is None:
            self._tty_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="penna-tty-input")
        if self._tty_lock is None:
            self._tty_lock = asyncio.Lock()
        if self._tty_session is None:
            self._tty_session = self._build_prompt_session()
        loop = asyncio.get_running_loop()
        async with self._steer.suspended() as guard:
            async with self._tty_lock:
                if guard is not None:
                    guard.arm()
                self._active_guard = guard
                try:
                    return await loop.run_in_executor(self._tty_executor, fn)
                finally:
                    self._active_guard = None

    def _ask_prompt_session(self) -> PromptSession[str]:
        if self._ask_session is None:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.history import InMemoryHistory

            install_vt_parser_guard()
            self._ask_session = PromptSession(
                history=InMemoryHistory(),
                key_bindings=self._make_key_bindings(),
                bottom_toolbar=lambda: self._toolbar_text or None,
            )
        return self._ask_session

    def _record_history(self, text: str) -> None:
        record = getattr(self._history, "record", None)
        if record is not None:
            record(text)

    def _prompt_line_sync(self, prompt_text: str, *, default: str = "", use_completer: bool = False) -> str:
        session = self._tty_session if use_completer else self._ask_prompt_session()
        if session is None:
            raise RuntimeError("TTY prompt session not started")
        cur_default = default
        cur_use_completer = use_completer
        lines: list[str] = []
        current_prompt = prompt_text
        while True:
            if cur_use_completer:
                part = session.prompt(current_prompt, default=cur_default)
            else:
                part = session.prompt(current_prompt, default=cur_default, completer=None)
            self._toolbar_text = ""
            cur_default = ""
            cur_use_completer = False
            continued = strip_continuation(part) if use_completer else None
            if continued is not None:
                lines.append(continued)
                current_prompt = "... "
                continue
            lines.append(part)
            break
        entry = "\n".join(lines)
        if use_completer:
            self._record_history(entry)
        return entry

    async def ask(self, prompt: str, *, eof_ends_input: bool = True) -> str:
        if self.eof:
            raise EOFError
        if self.screen is not None:
            return await self.screen.ask_text(prompt)
        if self.is_interactive_tty and self._started:
            try:
                return await self._run_tty(lambda: self._prompt_line_sync(prompt, use_completer=False))
            except KeyboardInterrupt as exc:
                raise EOFError from exc
            except EOFError:
                if eof_ends_input:
                    self.eof = True
                raise
        if self.console is not None:
            self.console.print(prompt, end="")
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        return await fut

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        if self.eof:
            raise EOFError
        if self.screen is not None:
            return (await self.screen.ask_text(prompt, default=default)).strip() or default
        if self.is_interactive_tty and self._started:
            try:
                ans = await self._run_tty(lambda: self._prompt_line_sync(prompt, default=default, use_completer=False))
            except KeyboardInterrupt as exc:
                raise EOFError from exc
            except EOFError:
                self.eof = True
                raise
            stripped = ans.strip()
            return stripped if stripped else default

        shown = f"{prompt} [{default}]: " if default and not prompt.rstrip().endswith(":") else prompt
        if not shown.endswith(" "):
            shown += " "
        ans = (await self.ask(shown)).strip()
        return ans if ans else default

    def _tty_choice_sync(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None,
        allow_free_text: bool,
        on_highlight: Callable[[Choice], None] | None = None,
    ) -> str:
        from prompt_toolkit.application import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        install_vt_parser_guard()
        idx = 0
        if default is not None:
            low_def = default.lower()
            for i, ch in enumerate(choices):
                if ch.key.lower() == low_def or (ch.value is not None and ch.value.lower() == low_def):
                    idx = i
                    break

        state = _ChoiceState(idx=idx)
        free = Buffer(multiline=False)
        free_mode = Condition(lambda: state.free_mode)

        def render_text() -> FormattedText:
            frags: list[tuple[str, str]] = [("bold", f"{prompt}\n")]
            for i, ch in enumerate(choices):
                pointer = "❯ " if i == state.idx and not state.free_mode else "  "
                style = "reverse" if i == state.idx and not state.free_mode else ""
                desc = f" — {ch.description}" if ch.description else ""
                prefix = format_choice_prefix(i + 1, ch.key)
                frags.append((style, f"{pointer}{prefix} {ch.label}{desc}\n"))
            if allow_free_text:
                if state.free_mode:
                    frags += [("bold", "❯ "), *field_fragments(free, CHOICE_PLACEHOLDER, caret=True)]
                else:
                    frags.append(("fg:#888888" if not free.text else "", f"  {free.text or CHOICE_PLACEHOLDER}"))
                frags.append(("", "\n"))
            frags.append(("fg:#888888", CHOICE_HINT_FREE if allow_free_text else CHOICE_HINT))
            return FormattedText(frags)

        free_window, free_row = hidden_field(free)
        options = caret_window(FormattedTextControl(render_text), lambda: free_window if state.free_mode else None)

        def enter_free(event: KeyPressEvent, text: str = "") -> None:
            state.free_mode = True
            focus_window(event.app, free_window)
            if text:
                free.save_to_undo_stack()
                delete_selection(free)
                free.insert_text(text)

        kb = KeyBindings()
        guard = self._active_guard

        def held(data: str) -> bool:
            return guard is not None and not guard.accept(data)

        def highlight() -> None:
            if on_highlight is not None:
                self._call_on_loop(on_highlight, choices[state.idx])

        @kb.add("up")
        def _up(event: KeyPressEvent) -> None:
            if state.free_mode:
                state.free_mode = False
                state.idx = len(choices) - 1
                focus_window(event.app, options)
            else:
                state.idx = (state.idx - 1) % len(choices)
            highlight()

        @kb.add("down")
        def _down(event: KeyPressEvent) -> None:
            if state.free_mode:
                return
            if allow_free_text and state.idx == len(choices) - 1:
                enter_free(event)
            else:
                state.idx = (state.idx + 1) % len(choices)
                highlight()

        @kb.add("enter")
        def _enter(event: KeyPressEvent) -> None:
            if held("\r"):
                return
            if state.free_mode:
                state.result = free.text.strip()
            else:
                state.result = choices[state.idx].resolved_value()
            event.app.exit()

        @kb.add("c-c")
        @kb.add("c-d")
        def _cancel(event: KeyPressEvent) -> None:
            state.cancelled = True
            event.app.exit()

        @kb.add("c-i", filter=~free_mode & Condition(lambda: allow_free_text))
        def _free_text(event: KeyPressEvent) -> None:
            if not held("\t"):
                enter_free(event)

        @kb.add("escape")
        def _esc(event: KeyPressEvent) -> None:
            if state.free_mode:
                state.free_mode = False
                free.reset()
                focus_window(event.app, options)
            else:
                state.cancelled = True
                event.app.exit()

        @kb.add("<any>")
        def _any(event: KeyPressEvent) -> None:
            data = event.data
            if state.free_mode:
                if data and data.isprintable() and not held(data):
                    enter_free(event, data)
                return
            if not data or len(data) != 1 or ord(data) < 32 or held(data):
                return
            if allow_free_text and data == ":":
                enter_free(event)                 # 和 Tab 一樣只是跳過去，: 不算進文字
                return
            if data.isdigit() and len(choices) > 9:
                if allow_free_text:
                    enter_free(event, data)
                return
            matched = _match_choice(data, choices, default=None, allow_free_text=False)
            if matched is not None:
                state.result = matched
                event.app.exit()
            elif allow_free_text and data.isprintable():
                enter_free(event, data)       # 不是選項鍵：直接跳到 (type something) 那一列開始打字

        add_edit_bindings(kb, filter=free_mode)
        add_single_line_paste(kb, filter=free_mode)
        add_ignore_alt_chords(kb)
        app: Application[None] = Application(
            layout=Layout(HSplit([options, free_row]), focused_element=options),
            key_bindings=kb,
            full_screen=False,
            input=self._pt_input, output=self._pt_output,
        )
        app.timeoutlen = app.ttimeoutlen = ESC_TIMEOUT_S
        app.run()
        if state.cancelled:
            raise EOFError
        return str(state.result if state.result is not None else "")

    async def wait_for_approval_slot(self, *, defer_when_drafting: bool = False) -> None:
        if self.screen is not None:
            await self.screen.wait_for_approval_slot(defer_when_drafting=defer_when_drafting)

    async def ask_choice(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None = None,
        allow_free_text: bool = False,
        on_highlight: Callable[[Choice], None] | None = None,
    ) -> str:
        """on_highlight：上下移動到另一個選項時呼叫（在事件迴圈上），用來即時預覽；選定或取消之後由呼叫端自己收尾。"""
        if not choices:
            raise ValueError("choices 不可為空")
        if self.eof:
            raise EOFError
        if self.screen is not None:
            return await self.screen.ask_choice(prompt, choices, default=default, allow_free_text=allow_free_text,
                                                on_highlight=on_highlight)

        if self.is_interactive_tty and self._started:
            try:
                return await self._run_tty(
                    lambda: self._tty_choice_sync(prompt, choices, default=default, allow_free_text=allow_free_text,
                                                  on_highlight=on_highlight)
                )
            except EOFError:
                raise
            except Exception:  # noqa: BLE001 - fall back to console prompt
                logger.debug("TTY prompt failed; falling back to console", exc_info=True)

        if self.console is not None:
            if prompt:
                self.console.print(Text(prompt))
            for i, ch in enumerate(choices, 1):
                prefix = format_choice_prefix(i, ch.key)
                line = Text(f"  {prefix} {ch.label}")
                if ch.description:
                    line.append(f" — {ch.description}", style="dim")
                if default is not None and (
                    ch.key.lower() == default.lower()
                    or (ch.value is not None and ch.value.lower() == default.lower())
                ):
                    line.append("（預設）", style="dim")
                self.console.print(line, soft_wrap=True)

        keys_hint = "/".join(ch.key for ch in choices)
        prompt_str = f"  選擇 [{keys_hint}]" + (f" (預設 {default})" if default else "") + ": "
        while True:
            raw = await self.ask(prompt_str)
            matched = _match_choice(raw, choices, default=default, allow_free_text=allow_free_text)
            if matched is not None:
                return matched
            if self.console is not None:
                self.console.print(Text(f"  請輸入有效選項（1-{len(choices)} 或 {keys_hint}）", style="yellow"))

    def _tty_form_sync(self, form: QuestionForm) -> list[ev.QuestionAnswer]:
        from prompt_toolkit.application import Application
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        install_vt_parser_guard()
        kb = KeyBindings()
        guard = self._active_guard
        hidden = [hidden_field(field) for field in form.fields]
        page = caret_window(FormattedTextControl(lambda: FormattedText(form.render()), show_cursor=False),
                            lambda: hidden[form.tab][0] if form.tab < len(hidden) else None, wrap_lines=True)

        def sync(event: KeyPressEvent) -> None:
            target = hidden[form.tab][0] if form.on_text_row and not form.done else page
            focus_window(event.app, target)

        def held(data: str) -> bool:
            return guard is not None and not guard.accept(data)

        def after(event: KeyPressEvent, _form: QuestionForm) -> None:
            if form.done:
                event.app.exit()
            else:
                sync(event)

        add_form_bindings(kb, lambda: form, after, held=held)
        app: Application[None] = Application(
            layout=Layout(HSplit([page, *(container for _, container in hidden)]),
                          focused_element=hidden[form.tab][0] if form.on_text_row else page),
            key_bindings=kb, full_screen=False, erase_when_done=True,
            input=self._pt_input, output=self._pt_output,
        )
        app.timeoutlen = app.ttimeoutlen = ESC_TIMEOUT_S
        try:
            app.run()
        except KeyboardInterrupt:
            form.handle("c-c")
        return form.answers()

    async def ask_questions(self, questions: list[ev.Question], *, who: str = "penna") -> list[ev.QuestionAnswer]:
        if self.eof:
            return [skipped_answer(q) for q in questions]
        if self.screen is not None:
            return await self.screen.ask_form(QuestionForm(questions, who=who))
        if self.is_interactive_tty and self._started:
            form = QuestionForm(questions, who=who)
            try:
                return await self._run_tty(lambda: self._tty_form_sync(form))
            except Exception:  # noqa: BLE001 - fall back to console form
                logger.debug("TTY form failed; falling back to console", exc_info=True)
        answers: list[ev.QuestionAnswer] = []
        for index, q in enumerate(questions, 1):
            if self.eof:
                answers.append(skipped_answer(q))
                continue
            print_question(self.console, who, index, len(questions), q)
            try:
                raw = await self.ask("  你的回答：", eof_ends_input=False)
            except EOFError:
                answers.append(skipped_answer(q))
                continue
            answers.append(parse_reply(raw, q))
        return answers

    def _marshal_models_callbacks(self, models_cb: ModelsCallbacks) -> Callable[[], None]:
        orig_snapshot, orig_save = models_cb.snapshot, models_cb.on_save_node
        orig_delete, orig_route, orig_inspect = models_cb.on_delete_node, models_cb.on_set_route, models_cb.inspect_delete
        models_cb.snapshot = lambda: self._call_on_loop(orig_snapshot)
        models_cb.on_save_node = lambda cfg, scope, orig_name: self._call_on_loop(orig_save, cfg, scope, orig_name)
        models_cb.on_delete_node = lambda name: self._call_on_loop(orig_delete, name)
        models_cb.on_set_route = lambda role, node_name, scope: self._call_on_loop(orig_route, role, node_name, scope)
        if orig_inspect is not None:
            models_cb.inspect_delete = lambda name: self._call_on_loop(orig_inspect, name)

        def _restore() -> None:
            models_cb.snapshot, models_cb.on_save_node = orig_snapshot, orig_save
            models_cb.on_delete_node, models_cb.on_set_route, models_cb.inspect_delete = orig_delete, orig_route, orig_inspect

        return _restore

    def _marshal_panel_callbacks(self, panel: PanelLike) -> list[Callable[[], None]]:
        if not isinstance(panel, _MarshalPanel):
            return []
        orig_on_set, orig_on_const = panel.on_set, panel.on_constant
        panel.on_set = lambda key, val, scope: self._call_on_loop(orig_on_set, key, val, scope)
        if orig_on_const is not None:
            panel.on_constant = lambda name, raw, scope: self._call_on_loop(orig_on_const, name, raw, scope)

        def _restore_panel() -> None:
            panel.on_set = orig_on_set
            if orig_on_const is not None:
                panel.on_constant = orig_on_const

        restorers: list[Callable[[], None]] = [_restore_panel]
        models_cb = panel._models if isinstance(panel, SettingsPanel) else panel.get_models()
        if isinstance(models_cb, ModelsCallbacks):
            restorers.append(self._marshal_models_callbacks(models_cb))
        return restorers

    async def open_panel(self, panel: PanelLike) -> bool:
        if self.eof:
            return False
        if self.screen is not None:
            return await self.screen.open_panel(panel)
        if not (self.is_interactive_tty and self._started):
            return False
        restorers = self._marshal_panel_callbacks(panel)
        try:
            await self._run_tty(lambda: self._tty_panel_sync(panel))
        finally:
            for restore in restorers:
                restore()
        return True

    def _call_on_loop(self, fn: Callable[..., _T], *args: object, timeout: float = 30.0) -> _T:
        loop = self._loop
        if loop is None or not loop.is_running():
            return fn(*args)
        done: concurrent.futures.Future[_T] = concurrent.futures.Future()

        def _run() -> None:
            try:
                done.set_result(fn(*args))
            except Exception as exc:  # noqa: BLE001 - marshal exception back to calling thread
                done.set_exception(exc)

        loop.call_soon_threadsafe(_run)
        return done.result(timeout)

    def _tty_panel_sync(self, panel: PanelLike) -> None:
        from prompt_toolkit.application import Application
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        install_vt_parser_guard()

        def render() -> FormattedText:
            size = app.output.get_size()
            return FormattedText(panel.render(size.columns - 1, min(PANEL_MAX_ROWS, max(8, size.rows - 2))))

        field_window, field_container = hidden_field(panel.field)
        page = caret_window(FormattedTextControl(render, show_cursor=False), lambda: field_window)
        kb = KeyBindings()
        add_panel_bindings(kb, lambda: panel, lambda event: event.app.exit(),
                           on_edit_change=lambda event, editing: focus_window(event.app, field_window if editing else page))
        app: Application[None] = Application(layout=Layout(HSplit([page, field_container]), focused_element=page),
                                             key_bindings=kb, full_screen=False, erase_when_done=True,
                                             input=self._pt_input, output=self._pt_output)
        app.timeoutlen = app.ttimeoutlen = ESC_TIMEOUT_S
        if hasattr(panel, "redraw"):                # 背景更新（探測結果）從事件迴圈那條執行緒呼叫；invalidate 可以跨執行緒
            panel.redraw = app.invalidate
        try:
            app.run()
        finally:
            if hasattr(panel, "redraw"):
                panel.redraw = lambda: None

    def _read_repl_line(self) -> str:
        try:
            return self._prompt_line_sync("\n> ", use_completer=True, default=self._steer.take_carry())
        except KeyboardInterrupt:
            loop, hook = self._loop, self.on_interrupt
            if loop is not None and hook is not None:
                try:
                    loop.call_soon_threadsafe(hook)
                except RuntimeError:   # 迴圈已關閉
                    pass
            return ""

    async def next_prompt(self) -> str | PromptInput:
        self._drained_meta.clear()
        if not self.prompts.empty():
            line, q_seq = self.prompts.get_nowait_with_seq()
            if line is None:
                raise EOFError
            self._ack_queue_seq(q_seq)
            return self.show_consumed(line)
        if self.screen is None and self.is_interactive_tty and self._started:
            if self.eof:
                raise EOFError
            try:
                return await self._run_tty(self._read_repl_line)
            except EOFError:
                self.eof = True
                raise
        line, q_seq = await self._get_prompt_with_seq()
        if line is None:
            raise EOFError
        self._ack_queue_seq(q_seq)
        return self.show_consumed(line)

    async def _get_prompt_with_seq(self) -> tuple[QueueItem | None, int | None]:
        line = await self.prompts.get()
        return line, self.prompts._last_get_seq

    def _ack_queue_seq(self, q_seq: int | None) -> None:
        if q_seq is None or (inbox_seq := self._inbox_seq_by_queue_seq.pop(q_seq, None)) is None:
            return
        if (sess := self._session_writable()) is None:
            return
        try:
            sess.ack_inbox([inbox_seq])
        except (SessionControllerError, RuntimeError):
            logger.debug("ack_inbox failed for seq=%s", inbox_seq, exc_info=True)

    def _cancel_queue_seq(self, q_seq: int | None, *, reason: str) -> None:
        if q_seq is None or (inbox_seq := self._inbox_seq_by_queue_seq.pop(q_seq, None)) is None:
            return
        if (sess := self._session_writable()) is None:
            return
        try:
            sess.cancel_inbox([inbox_seq], reason=reason)
        except (SessionControllerError, RuntimeError):
            logger.debug("cancel_inbox failed for seq=%s", inbox_seq, exc_info=True)

    def show_consumed(self, line: QueueItem) -> str | PromptInput:
        if isinstance(line, DeferredEchoPrompt):
            if self.screen is not None:
                self.screen.echo_prompt(line.echo_text or _item_display(line))
            return PromptInput(text=line.text, attachments=line.attachments)
        if isinstance(line, DeferredEchoLine) and self.screen is not None:
            self.screen.echo_prompt(line)
        if isinstance(line, str):
            return str(line)
        return line

    def _drain_prompts_raw(self) -> tuple[list[tuple[int, QueueItem]], int]:
        items: list[tuple[int, QueueItem]] = []
        eof_count = 0
        while not self.prompts.empty():
            line, seq = self.prompts.get_nowait_with_seq()
            if line is None:
                eof_count += 1
            else:
                items.append((seq if seq is not None else self._next_seq(), line))
        return items, eof_count

    def _rebuild_prompts(self, items: list[tuple[int, QueueItem]], eof_count: int) -> None:
        items.sort(key=lambda pair: pair[0])
        for seq, line in items:
            self.prompts.put_with_seq(line, seq)
        for _ in range(eof_count):
            self.prompts.put_with_seq(None, None)

    def _requeue_later_held(self) -> None:
        """若有更早提交的一般訊息仍在 prompts，將其後的暫留指令歸回 prompts 保持嚴格 FIFO。"""
        earliest = self.prompts.earliest_seq()
        if earliest is None or not self._held:
            return
        earlier = [h for h in self._held if h.seq < earliest]
        later = [h for h in self._held if h.seq >= earliest]
        if not later:
            return
        self._held = earlier
        existing, eof_count = self._drain_prompts_raw()
        existing.extend((h.seq, h.line) for h in later)
        self._rebuild_prompts(existing, eof_count)

    def ack_steers(self, lines: list[str]) -> None:
        """Mark delivered mid-turn steered items as acked in the Lead Session Inbox."""
        if not lines:
            return
        meta = self._drained_meta
        inbox_seqs: list[int] = []
        matched_indices: set[int] = set()
        for line in lines:
            key = line.strip()
            for idx, entry in enumerate(meta):
                if idx not in matched_indices and entry.key == key:
                    matched_indices.add(idx)
                    if entry.inbox_seq is not None:
                        inbox_seqs.append(entry.inbox_seq)
                        self._inbox_seq_by_queue_seq.pop(entry.seq, None)
                    break
        if matched_indices:
            self._drained_meta = [entry for idx, entry in enumerate(meta) if idx not in matched_indices]
        if inbox_seqs and (sess := self._session_writable()) is not None:
            try:
                sess.ack_inbox(inbox_seqs)
            except (SessionControllerError, RuntimeError):
                logger.debug("ack_inbox failed for steered seqs=%s", inbox_seqs, exc_info=True)

    def return_steers(self, lines: list[str]) -> None:
        """請求停了但沒注入的待送訊息依原提交序號放回單一佇列，並將其後暫留指令併回保持 FIFO。"""
        existing, eof_count = self._drain_prompts_raw()
        remaining_meta = list(self._drained_meta)
        matched: list[tuple[int | None, QueueItem, int | None]] = [(None, "", None) for _ in lines]
        for idx in range(len(lines) - 1, -1, -1):
            line = lines[idx]
            key = line.strip()
            hit = next((m_i for m_i in range(len(remaining_meta) - 1, -1, -1) if remaining_meta[m_i].key == key), None)
            if hit is not None:
                m = remaining_meta.pop(hit)
                if isinstance(m.raw, str):
                    restored: QueueItem = DeferredEchoLine(m.raw) if m.deferred else m.raw
                else:
                    restored = m.raw
                matched[idx] = (m.seq, restored, m.inbox_seq)
            else:
                matched[idx] = (None, line, None)
        self._drained_meta = remaining_meta
        released_inbox_seqs = [iseq for _qseq, _item, iseq in matched if iseq is not None]
        if released_inbox_seqs and (sess := self._session_writable()) is not None:
            try:
                sess.release_inbox(released_inbox_seqs)
            except (SessionControllerError, RuntimeError):
                logger.debug("release_inbox failed for seqs=%s", released_inbox_seqs, exc_info=True)
        min_existing = min((s for s, _ in existing), default=1)
        unmatched_count = sum(1 for seq, _, _ in matched if seq is None)
        next_synth = min_existing - unmatched_count
        returned: list[tuple[int, QueueItem]] = []
        for seq, item, iseq in matched:
            if seq is None:
                target_seq = next_synth
                next_synth += 1
            else:
                target_seq = seq
            returned.append((target_seq, item))
            if iseq is not None:
                self._inbox_seq_by_queue_seq[target_seq] = iseq
        combined = [*returned, *existing]
        earliest = min((s for s, _ in combined), default=None)
        if earliest is not None and self._held:
            earlier = [h for h in self._held if h.seq < earliest]
            later = [h for h in self._held if h.seq >= earliest]
            if later:
                self._held = earlier
                combined.extend((h.seq, h.line) for h in later)
        self._rebuild_prompts(combined, eof_count)
        self._waiting_changed()

    def drain_steer(self) -> list[str]:
        """Strictly contiguous head-of-line FIFO steer drain; stops immediately at first command or attachment."""
        raw_items, eof_count = self._drain_prompts_raw()
        raw_items.sort(key=lambda pair: pair[0])
        earliest_held = min((h.seq for h in self._held), default=None)
        if earliest_held is not None:
            if not raw_items or earliest_held < raw_items[0][0]:
                self._rebuild_prompts(raw_items, eof_count)
                return []

        contiguous: list[tuple[int, QueueItem, str, bool]] = []
        remaining: list[tuple[int, QueueItem]] = []
        blocked = False
        for item_seq, line in raw_items:
            if _item_is_blank(line):
                continue
            if blocked:
                remaining.append((item_seq, line))
                continue
            if _item_has_attachments(line):
                self._held.append(_HeldItem(item_seq, line))
                blocked = True
                continue
            quiet = isinstance(line, DeferredEchoLine)
            stripped = _item_text(line).strip()
            if _is_command(stripped):
                cmd: str = DeferredEchoLine(stripped) if quiet else stripped
                self._held.append(_HeldItem(item_seq, cmd))
                blocked = True
                continue
            contiguous.append((item_seq, line, str(stripped), quiet))

        if not contiguous:
            self._rebuild_prompts(remaining, eof_count)
            if self._held:
                self._held.sort(key=lambda h: h.seq)
                self._waiting_changed()
            return []

        sess = self._session_writable()
        mapped = [(qseq, self._inbox_seq_by_queue_seq.get(qseq)) for qseq, _l, _s, _q in contiguous]
        claimed_map: dict[int, int] = {}
        has_mapped = any(iseq is not None for _qseq, iseq in mapped)
        if sess is not None and has_mapped:
            rem_iseqs = [
                self._inbox_seq_by_queue_seq[qseq]
                for qseq, _item in remaining
                if qseq in self._inbox_seq_by_queue_seq
            ]
            stop_before: int | None = min(rem_iseqs) if rem_iseqs else None
            try:
                claimed = sess.claim_inbox_head_steer(max_items=len(contiguous), stop_before_seq=stop_before)
            except (SessionControllerError, RuntimeError):
                self._rebuild_prompts(raw_items, eof_count)
                return []
            claimed_by_seq = {c.seq: c.seq for c in claimed}
            kept: list[tuple[int, QueueItem, str, bool]] = []
            for entry in contiguous:
                qseq = entry[0]
                iseq = self._inbox_seq_by_queue_seq.get(qseq)
                if iseq is not None and iseq not in claimed_by_seq:
                    remaining.append((qseq, entry[1]))
                    continue
                if iseq is not None:
                    claimed_map[qseq] = iseq
                kept.append(entry)
            contiguous = kept

        out: list[str] = []
        for item_seq, line, stripped, quiet in contiguous:
            self._drained_meta.append(_DrainedMeta(item_seq, stripped, _item_text(line), quiet, inbox_seq=claimed_map.get(item_seq)))
            out.append(stripped)
        self._rebuild_prompts(remaining, eof_count)
        if self._held:
            self._held.sort(key=lambda h: h.seq)
            self._waiting_changed()
        return out

    def _claim_queue_seq(self, q_seq: int, line: QueueItem) -> int | None:
        if (inbox_seq := self._inbox_seq_by_queue_seq.get(q_seq)) is None or (sess := self._session_writable()) is None:
            return None
        pending = sess.pending_inbox()
        if pending and pending[0].seq == inbox_seq:
            try:
                sess.claim_inbox_next_followup()
            except (SessionControllerError, RuntimeError):
                logger.debug("claim_inbox_next_followup failed for seq=%s", inbox_seq, exc_info=True)
                return None
        self._claimed_held[q_seq] = _ClaimedHeld(q_seq, inbox_seq, line)
        return q_seq

    def ack_held(self, queue_seqs: Sequence[int] | None = None) -> int:
        """Idempotently acknowledge claimed held inbox items once their prompt turn commits."""
        targets = list(self._claimed_held) if queue_seqs is None else [s for s in queue_seqs if s in self._claimed_held]
        inbox_seqs: list[int] = []
        for q_seq in targets:
            if (claimed := self._claimed_held.pop(q_seq, None)) is not None:
                inbox_seqs.append(claimed.inbox_seq)
                self._inbox_seq_by_queue_seq.pop(q_seq, None)
        if not inbox_seqs or (sess := self._session_writable()) is None:
            return 0
        try:
            return sess.ack_inbox(inbox_seqs)
        except (SessionControllerError, RuntimeError):
            logger.debug("ack_inbox failed for held seqs=%s", inbox_seqs, exc_info=True)
            return 0

    def release_held(self, queue_seqs: Sequence[int] | None = None, *, requeue: bool = False) -> int:
        """Idempotently release claimed held inbox items back to pending on pre-commit abort."""
        targets = list(self._claimed_held) if queue_seqs is None else [s for s in queue_seqs if s in self._claimed_held]
        inbox_seqs: list[int] = []
        requeued = False
        for q_seq in targets:
            if (claimed := self._claimed_held.pop(q_seq, None)) is None:
                continue
            inbox_seqs.append(claimed.inbox_seq)
            self._inbox_seq_by_queue_seq[q_seq] = claimed.inbox_seq
            if requeue:
                self._held.append(_HeldItem(claimed.queue_seq, claimed.line))
                requeued = True
        if requeued:
            self._held.sort(key=lambda h: h.seq)
            self._waiting_changed()
        if not inbox_seqs or (sess := self._session_writable()) is None:
            return 0
        try:
            return len(sess.release_inbox(inbox_seqs))
        except (SessionControllerError, RuntimeError):
            logger.debug("release_inbox failed for held seqs=%s", inbox_seqs, exc_info=True)
            return 0

    def take_held(self) -> list[QueueItem]:
        self._requeue_later_held()
        self._held.sort(key=lambda h: h.seq)
        for h in self._held:
            self._claim_queue_seq(h.seq, h.line)
        out = [h.line for h in self._held]
        self._held = []
        self._waiting_changed()
        return out

    def take_next_held_with_seq(self) -> tuple[QueueItem, int | None] | None:
        self._requeue_later_held()
        if not self._held:
            return None
        self._held.sort(key=lambda h: h.seq)
        item = self._held.pop(0)
        held_seq = self._claim_queue_seq(item.seq, item.line)
        self._waiting_changed()
        return item.line, held_seq

    def take_next_held(self) -> QueueItem | None:
        pair = self.take_next_held_with_seq()
        return None if pair is None else pair[0]

    pop_held = take_held

    def has_draft(self) -> bool:
        """The user has typed text in the input box that is not sent yet."""
        return self.screen is not None and self.screen.has_draft()

    def waiting_ordered(self) -> list[tuple[str, str]]:
        combined: list[tuple[int, QueueItem]] = [
            (h.seq, h.line) for h in self._held if not _item_is_blank(h.line)
        ]
        for seq, line in self.prompts.snapshot_with_seq():
            if not _item_is_blank(line):
                combined.append((seq, line))
        combined.sort(key=lambda pair: pair[0])
        return [("待執行" if _item_is_command(item) else "待送", _item_display(item).strip()) for _, item in combined]

    def waiting(self) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        commands: list[str] = []
        for label, text in self.waiting_ordered():
            if label == "待執行":
                commands.append(text)
            else:
                lines.append(text)
        return lines, commands

    def _restore_taken_item(self, item: QueueItem) -> str:
        if isinstance(item, str):
            return str(item)
        if item.attachments and self.screen is not None:
            markers = self.screen.attach_items(item.attachments, insert_markers=False)
            prefix = " ".join(markers)
            return f"{prefix} {item.text}".strip() if (prefix and item.text) else (prefix or item.text)
        return item.text

    def take_back(self) -> str | None:
        p = self.prompts.peek_highest(lambda line: not _item_is_blank(line))
        h_idx: int | None = None
        h_seq = -1
        for i, item in enumerate(self._held):
            if not _item_is_blank(item.line) and (h_idx is None or item.seq >= h_seq):
                h_idx = i
                h_seq = item.seq
        if p is None and h_idx is None:
            return None
        if p is not None and (h_idx is None or p[0] >= h_seq):
            self._cancel_queue_seq(p[0], reason="taken_back")
            return self._restore_taken_item(self.prompts.pop_at(p[1]))
        if h_idx is None:
            raise RuntimeError("expected held prompt index")
        item = self._held.pop(h_idx)
        self._cancel_queue_seq(item.seq, reason="taken_back")
        self._waiting_changed()
        return self._restore_taken_item(item.line)

    def drain_pending_items_on_interrupt(self, *, reason: str = "interrupted") -> list[QueueItem]:
        """Atomically dequeue all pending/held items on interrupt, cancelling Session Inbox and preserving attachments."""
        raw_prompts, eof_count = self._drain_prompts_raw()
        collected: list[tuple[int, QueueItem]] = [
            (seq, line) for seq, line in raw_prompts if not _item_is_blank(line)
        ]
        seen_inbox_seqs: set[int] = {
            self._inbox_seq_by_queue_seq[seq]
            for seq, _ in collected
            if seq in self._inbox_seq_by_queue_seq
        }
        for claimed in self._claimed_held.values():
            if not _item_is_blank(claimed.line):
                collected.append((claimed.queue_seq, claimed.line))
                seen_inbox_seqs.add(claimed.inbox_seq)
        self._claimed_held.clear()
        for item in self._held:
            if not _item_is_blank(item.line):
                collected.append((item.seq, item.line))
                if item.seq in self._inbox_seq_by_queue_seq:
                    seen_inbox_seqs.add(self._inbox_seq_by_queue_seq[item.seq])
        self._held.clear()
        self._drained_meta.clear()
        for _ in range(eof_count):
            self.prompts.put_with_seq(None, None)
        collected.sort(key=lambda pair: pair[0])
        out: list[QueueItem] = [item for _, item in collected]
        sess = self._session_writable()
        if sess is not None:
            try:
                cancelled = sess.cancel_inbox(reason=reason)
            except (SessionControllerError, RuntimeError):
                cancelled = []
            for c_item in cancelled:
                if c_item.seq not in seen_inbox_seqs:
                    out.append(hydrate_inbox_item(sess, c_item))
        self._inbox_seq_by_queue_seq.clear()
        self._waiting_changed()
        return out

    def drain_pending_on_interrupt(self) -> list[str]:
        """中斷時原子退隊所有待送訊息、待執行指令與暫留指令（依原提交序回傳），保留 EOF 記號。"""
        return [_item_display(item) for item in self.drain_pending_items_on_interrupt()]

    def _waiting_changed(self) -> None:
        if self.screen is not None:
            self.screen.app.invalidate()
