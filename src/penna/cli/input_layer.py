from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import logging
import sys
import threading
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

if TYPE_CHECKING:
    from typing import TextIO

    from prompt_toolkit import PromptSession
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.formatted_text import AnyFormattedText
    from prompt_toolkit.history import History
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.output import Output

    from penna.cli.history import PennaHistory
    from penna.cli.screen.fullscreen import FullScreen

_T = TypeVar("_T")


class _PanelProto(Protocol):
    editing: bool
    field: Buffer
    redraw: Callable[[], None]

    def render(self, width: int, height: int) -> AnyFormattedText: ...

from rich.console import Console
from rich.text import Text

logger = logging.getLogger(__name__)

from penna.cli.ask_form import (
    QuestionForm,
    add_form_bindings,
    parse_reply,
    print_question,
    skipped_answer,
)
from penna.cli.history import make_history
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
from penna.cli.steering import InputGuard, SteerInput
from penna.cli.tui_state import Choice
from penna.utils import events as ev
from penna.utils.attachments import PromptInput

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


from penna.cli.screen.controls import DeferredEchoLine, DeferredEchoPrompt

QueueItem = str | PromptInput | DeferredEchoPrompt


def _item_has_attachments(item: QueueItem) -> bool:
    if isinstance(item, DeferredEchoPrompt):
        return bool(item.attachments)
    if isinstance(item, str):
        return False
    return bool(item.attachments)


def _item_text(item: QueueItem) -> str:
    if isinstance(item, str):
        return str(item)
    return item.text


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
class _DrainedMeta:
    seq: int
    key: str
    raw: QueueItem
    deferred: bool


class WaitingLines(asyncio.Queue):
    def __init__(
        self,
        on_change: Callable[[], None] | None = None,
        alloc_seq: Callable[[], int] | None = None,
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
        if raw_seq is _UNSET:
            seq: int | None = None if item is None else self._alloc_seq()
        elif raw_seq is None or isinstance(raw_seq, int):
            seq = raw_seq
        else:
            seq = None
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
        return [
            (seq if seq is not None else 0, line)
            for line, seq in zip(self._queue, self._seqs)
            if line is not None
        ]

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
                    best_i = i
                    best_seq = s
        return None if best_i is None else (best_seq, best_i)

    def pop_at(self, index: int) -> QueueItem:
        line = self._queue[index]
        del self._queue[index]
        del self._seqs[index]
        self._changed()
        return line

    def pop_last(self, accept: Callable[[QueueItem], bool] = lambda line: True) -> QueueItem | None:
        found = self.peek_highest(accept)
        if found is None:
            return None
        return self.pop_at(found[1])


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
        self.prompts = WaitingLines(self._waiting_changed, alloc_seq=self._next_seq)  # 單一佇列：執行中 Enter 排入，於下個回合邊界溫和注入
        self._waiters: list[asyncio.Future[str]] = []
        self._held: list[_HeldItem] = []
        self._drained_meta: list[_DrainedMeta] = []   # drain_steer 交出項目的原序號與回顯屬性，交還時還原 FIFO 順序與 DeferredEchoLine
        self._loop: asyncio.AbstractEventLoop | None = None
        self.eof = False
        self.on_interrupt: Callable[[], Any] | None = None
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

    def mark_interrupted(self) -> None:
        self._steer.mark_interrupted()

    def restore_draft_or_notice(self, drained: list[str]) -> None:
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

    @property
    def steer_draft(self) -> str:
        return self._steer.draft_text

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

        def _cycle_mode(event):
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
            except Exception as exc:  # noqa: BLE001
                done.set_result(f"切換失敗：{exc}")

        try:
            loop.call_soon_threadsafe(_run)
            return done.result(timeout)
        except (RuntimeError, concurrent.futures.TimeoutError):
            return None

    def _build_prompt_session(self) -> PromptSession[str]:
        from prompt_toolkit import PromptSession

        from penna.cli.completion import make_completer

        install_vt_parser_guard()
        self._history = make_history()
        return PromptSession(
            history=self._history,
            completer=make_completer(lambda: self._commands, self.workdir, self.read_denied, is_remote=self.is_remote),
            complete_while_typing=True,
            key_bindings=self._make_key_bindings(),
            bottom_toolbar=lambda: self._toolbar_text or None,
        )

    def _reader(self) -> None:
        while True:
            try:
                line: str | None = input()
            except (EOFError, KeyboardInterrupt):
                line = None
            try:
                self._loop.call_soon_threadsafe(self._deliver, line)
            except RuntimeError:
                return
            if line is None:
                return

    def _emit_btw_usage(self) -> None:
        msg = "用法：/btw <問題>"
        if self.screen is not None:
            self.screen.notice = msg
            self.screen.app.invalidate()
        elif self.on_notice is not None:
            self.on_notice(msg)
        elif self.console is not None:
            self.console.print(Text(msg, style="yellow"))

    def _try_handle_btw(self, line: str) -> bool:
        is_btw, question = parse_btw_command(line)
        if not is_btw or self.on_btw is None or self._waiters:
            return False
        running = (
            self._steering_depth > 0
            or self._steer.live
            or (self.screen is not None and not self.screen.is_idle())
        )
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
        self.prompts.put_nowait(line)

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
        kwargs: dict[str, Any] = {"default": default}
        if not use_completer:
            kwargs["completer"] = None
        lines: list[str] = []
        current_prompt = prompt_text
        while True:
            part = session.prompt(current_prompt, **kwargs)
            self._toolbar_text = ""
            kwargs["default"] = ""
            kwargs["completer"] = None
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
        fut = asyncio.get_running_loop().create_future()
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

        state: dict[str, Any] = {"idx": idx, "free_mode": False, "result": None, "cancelled": False}
        free = Buffer(multiline=False)
        free_mode = Condition(lambda: state["free_mode"])

        def render_text():
            frags: list[tuple[str, str]] = [("bold", f"{prompt}\n")]
            for i, ch in enumerate(choices):
                pointer = "❯ " if i == state["idx"] and not state["free_mode"] else "  "
                style = "reverse" if i == state["idx"] and not state["free_mode"] else ""
                desc = f" — {ch.description}" if ch.description else ""
                prefix = format_choice_prefix(i + 1, ch.key)
                frags.append((style, f"{pointer}{prefix} {ch.label}{desc}\n"))
            if allow_free_text:
                if state["free_mode"]:
                    frags += [("bold", "❯ "), *field_fragments(free, CHOICE_PLACEHOLDER, caret=True)]
                else:
                    frags.append(("fg:#888888" if not free.text else "", f"  {free.text or CHOICE_PLACEHOLDER}"))
                frags.append(("", "\n"))
            frags.append(("fg:#888888", CHOICE_HINT_FREE if allow_free_text else CHOICE_HINT))
            return frags

        free_window, free_row = hidden_field(free)
        options = caret_window(FormattedTextControl(render_text), lambda: free_window if state["free_mode"] else None)

        def enter_free(event, text: str = "") -> None:
            state["free_mode"] = True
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
                self._call_on_loop(on_highlight, choices[state["idx"]])

        @kb.add("up")
        def _up(event):
            if state["free_mode"]:
                state["free_mode"] = False
                state["idx"] = len(choices) - 1
                focus_window(event.app, options)
            else:
                state["idx"] = (state["idx"] - 1) % len(choices)
            highlight()

        @kb.add("down")
        def _down(event):
            if state["free_mode"]:
                return
            if allow_free_text and state["idx"] == len(choices) - 1:
                enter_free(event)
            else:
                state["idx"] = (state["idx"] + 1) % len(choices)
                highlight()

        @kb.add("enter")
        def _enter(event):
            if held("\r"):
                return
            if state["free_mode"]:
                state["result"] = free.text.strip()
            else:
                state["result"] = choices[state["idx"]].resolved_value()
            event.app.exit()

        @kb.add("c-c")
        @kb.add("c-d")
        def _cancel(event):
            state["cancelled"] = True
            event.app.exit()

        @kb.add("c-i", filter=~free_mode & Condition(lambda: allow_free_text))
        def _free_text(event):
            if not held("\t"):
                enter_free(event)

        @kb.add("escape")
        def _esc(event):
            if state["free_mode"]:
                state["free_mode"] = False
                free.reset()
                focus_window(event.app, options)
            else:
                state["cancelled"] = True
                event.app.exit()

        @kb.add("<any>")
        def _any(event):
            data = event.data
            if state["free_mode"]:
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
                state["result"] = matched
                event.app.exit()
            elif allow_free_text and data.isprintable():
                enter_free(event, data)       # 不是選項鍵：直接跳到 (type something) 那一列開始打字

        add_edit_bindings(kb, filter=free_mode)
        add_single_line_paste(kb, filter=free_mode)
        add_ignore_alt_chords(kb)
        app = Application(
            layout=Layout(HSplit([options, free_row]), focused_element=options),
            key_bindings=kb,
            full_screen=False,
            input=self._pt_input, output=self._pt_output,
        )
        app.timeoutlen = app.ttimeoutlen = ESC_TIMEOUT_S
        app.run()
        if state["cancelled"]:
            raise EOFError
        return str(state["result"] if state["result"] is not None else "")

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
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        install_vt_parser_guard()
        kb = KeyBindings()
        guard = self._active_guard
        hidden = [hidden_field(field) for field in form.fields]
        page = caret_window(FormattedTextControl(form.render, show_cursor=False),
                            lambda: hidden[form.tab][0] if form.tab < len(hidden) else None, wrap_lines=True)

        def sync(event) -> None:
            target = hidden[form.tab][0] if form.on_text_row and not form.done else page
            focus_window(event.app, target)

        def held(data: str) -> bool:
            return guard is not None and not guard.accept(data)

        def after(event, _form) -> None:
            if form.done:
                event.app.exit()
            else:
                sync(event)

        add_form_bindings(kb, lambda: form, after, held=held)
        app = Application(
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

    async def open_panel(self, panel: _PanelProto) -> bool:
        if self.eof:
            return False
        if self.screen is not None:
            return await self.screen.open_panel(panel)
        if not (self.is_interactive_tty and self._started):
            return False
        wrapped: list[tuple[object, str, object]] = []

        def _marshal(obj: object, attr: str) -> None:
            fn = getattr(obj, attr, None)
            if callable(fn):
                wrapped.append((obj, attr, fn))
                setattr(obj, attr, lambda *args, _fn=fn: self._call_on_loop(_fn, *args))

        _marshal(panel, "on_set")
        _marshal(panel, "on_constant")
        models_cb = getattr(panel, "_models", None)
        if models_cb is not None:
            for attr in ("snapshot", "on_save_node", "on_delete_node", "on_set_route", "inspect_delete"):
                _marshal(models_cb, attr)
        try:
            await self._run_tty(lambda: self._tty_panel_sync(panel))
        finally:
            for obj, attr, orig in wrapped:
                setattr(obj, attr, orig)
        return True

    def _call_on_loop(self, fn: Callable[..., Any], *args: Any, timeout: float = 30.0) -> object:
        loop = self._loop
        if loop is None or not loop.is_running():
            return fn(*args)
        done: concurrent.futures.Future[object] = concurrent.futures.Future()

        def _run() -> None:
            try:
                done.set_result(fn(*args))
            except Exception as exc:  # noqa: BLE001
                done.set_exception(exc)

        loop.call_soon_threadsafe(_run)
        return done.result(timeout)

    def _tty_panel_sync(self, panel: _PanelProto) -> None:
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        from penna.cli.panels.panel import add_panel_bindings

        install_vt_parser_guard()

        def render():
            size = app.output.get_size()
            return panel.render(size.columns - 1, min(PANEL_MAX_ROWS, max(8, size.rows - 2)))

        field_window, field_container = hidden_field(panel.field)
        page = caret_window(FormattedTextControl(render, show_cursor=False), lambda: field_window)
        kb = KeyBindings()
        add_panel_bindings(kb, lambda: panel, lambda event: event.app.exit(),
                           on_edit_change=lambda event, editing: focus_window(event.app, field_window if editing else page))
        app = Application(layout=Layout(HSplit([page, field_container]), focused_element=page),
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
            line = self.prompts.get_nowait()
            if line is None:
                raise EOFError
            return self.show_consumed(line)
        if self.screen is None and self.is_interactive_tty and self._started:
            if self.eof:
                raise EOFError
            try:
                return await self._run_tty(self._read_repl_line)
            except EOFError:
                self.eof = True
                raise
        line = await self.prompts.get()
        if line is None:
            raise EOFError
        return self.show_consumed(line)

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

    def return_steers(self, lines: list[str]) -> None:
        """請求停了但沒注入的待送訊息依原提交序號放回單一佇列，並將其後暫留指令併回保持 FIFO。"""
        existing, eof_count = self._drain_prompts_raw()
        meta, self._drained_meta = self._drained_meta, []
        matched: list[tuple[int | None, QueueItem]] = [(None, "") for _ in lines]
        for idx in range(len(lines) - 1, -1, -1):
            line = lines[idx]
            key = line.strip()
            hit = next((m_i for m_i in range(len(meta) - 1, -1, -1) if meta[m_i].key == key), None)
            if hit is not None:
                m = meta.pop(hit)
                if isinstance(m.raw, str):
                    restored: QueueItem = DeferredEchoLine(m.raw) if m.deferred else m.raw
                else:
                    restored = m.raw
                matched[idx] = (m.seq, restored)
            else:
                matched[idx] = (None, line)
        min_existing = min((s for s, _ in existing), default=1)
        unmatched_count = sum(1 for seq, _ in matched if seq is None)
        next_synth = min_existing - unmatched_count
        returned: list[tuple[int, QueueItem]] = []
        for seq, item in matched:
            if seq is None:
                returned.append((next_synth, item))
                next_synth += 1
            else:
                returned.append((seq, item))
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
        """從單一佇列取出待注入的一般訊息；斜線與 ! 本機指令及含附件訊息移至 _held，EOF 記號（None）留在佇列。"""
        out: list[str] = []
        eof_count = 0
        while True:
            try:
                line, seq = self.prompts.get_nowait_with_seq()
            except asyncio.QueueEmpty:
                break
            if line is None:
                eof_count += 1
                continue
            if _item_is_blank(line):
                continue
            item_seq = seq if seq is not None else self._next_seq()
            if _item_has_attachments(line):
                self._held.append(_HeldItem(item_seq, line))
                continue
            quiet = isinstance(line, DeferredEchoLine)
            stripped = _item_text(line).strip()
            if _is_command(stripped):
                cmd: str = DeferredEchoLine(stripped) if quiet else stripped
                self._held.append(_HeldItem(item_seq, cmd))
                continue
            self._drained_meta.append(_DrainedMeta(item_seq, str(stripped), _item_text(line), quiet))
            out.append(str(stripped))
        for _ in range(eof_count):
            self.prompts.put_with_seq(None, None)
        if self._held:
            self._held.sort(key=lambda h: h.seq)
            self._waiting_changed()
        return out

    def take_held(self) -> list[QueueItem]:
        self._requeue_later_held()
        self._held.sort(key=lambda h: h.seq)
        out = [h.line for h in self._held]
        self._held = []
        self._waiting_changed()
        return out

    def take_next_held(self) -> QueueItem | None:
        self._requeue_later_held()
        if not self._held:
            return None
        self._held.sort(key=lambda h: h.seq)
        item = self._held.pop(0)
        self._waiting_changed()
        return item.line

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
            return self._restore_taken_item(self.prompts.pop_at(p[1]))
        if h_idx is None:
            raise RuntimeError("expected held prompt index")
        item = self._held.pop(h_idx)
        self._waiting_changed()
        return self._restore_taken_item(item.line)

    def drain_pending_on_interrupt(self) -> list[str]:
        """中斷時原子退隊所有待送訊息、待執行指令與暫留指令（依原提交序回傳），保留 EOF 記號。"""
        raw_prompts, eof_count = self._drain_prompts_raw()
        collected: list[tuple[int, str]] = [
            (seq, _item_display(line)) for seq, line in raw_prompts if not _item_is_blank(line)
        ]
        for item in self._held:
            if not _item_is_blank(item.line):
                collected.append((item.seq, _item_display(item.line)))
        self._held.clear()
        self._drained_meta.clear()
        for _ in range(eof_count):
            self.prompts.put_with_seq(None, None)
        collected.sort(key=lambda pair: pair[0])
        self._waiting_changed()
        return [text for _, text in collected]

    def _waiting_changed(self) -> None:
        if self.screen is not None:
            self.screen.app.invalidate()
