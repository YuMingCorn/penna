"""Concurrent input steering, paste guard, and terminal output writer during runs."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from rich.text import Text

from penna.cli.completion import make_completer
from penna.cli.keymap import (
    ESC_TIMEOUT_S,
    KITTY_KEYS_OFF,
    KITTY_KEYS_ON,
    add_ignore_alt_chords,
    add_prompt_bindings,
    install_vt_parser_guard,
    menu_open,
)
from penna.cli.render import can_print, safe
from penna.cli.term import is_vt_output
from penna.config.primitives import env_raw

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import Application
    from prompt_toolkit.formatted_text import StyleAndTextTuples
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.output import Output
    from rich.console import Console


class _WritableStream(Protocol):
    def write(self, data: str, /) -> int: ...


@runtime_checkable
class _BinaryBuffer(Protocol):
    def write(self, data: bytes, /) -> int: ...
    def flush(self) -> None: ...


class _SizedQueue(Protocol):
    def qsize(self) -> int: ...


class _SteerRouterProto(Protocol):
    @property
    def console(self) -> Console | None: ...
    @property
    def workdir(self) -> Path: ...
    @property
    def read_denied(self) -> Callable[[], Callable[[Path], bool] | None] | None: ...
    @property
    def is_interactive_tty(self) -> bool: ...
    @property
    def screen(self) -> object | None: ...
    @property
    def eof(self) -> bool: ...
    @property
    def prompts(self) -> _SizedQueue: ...
    @property
    def prompt_lock(self) -> asyncio.Lock | None: ...
    @property
    def on_interrupt(self) -> Callable[[], object] | None: ...
    @property
    def on_cycle_mode(self) -> Callable[[], str] | None: ...
    @property
    def on_notice(self) -> Callable[[str], None] | None: ...
    @property
    def on_status_flush(self) -> Callable[[], None] | None: ...
    @property
    def _started(self) -> bool: ...
    @property
    def _loop(self) -> asyncio.AbstractEventLoop | None: ...
    @property
    def _pt_input(self) -> Input | None: ...
    @property
    def _pt_output(self) -> Output | None: ...
    @property
    def _commands(self) -> Sequence[tuple[str, str]]: ...
    def _deliver(self, line: str | None) -> None: ...


_ReadResult = (
    tuple[Literal["line"], str]
    | tuple[Literal["interrupt"], None]
    | tuple[Literal["eof"], None]
    | tuple[Literal["yield"], None]
    | tuple[Literal["error"], Exception]
)

_ColorSystem = Literal["auto", "standard", "256", "truecolor", "windows"]
_COLOR_SYSTEMS: dict[str, _ColorSystem] = {
    "auto": "auto",
    "standard": "standard",
    "256": "256",
    "truecolor": "truecolor",
    "windows": "windows",
}


def _win32_console_errors() -> tuple[type[Exception], ...]:
    if sys.platform == "win32":
        try:
            from prompt_toolkit.output.win32 import NoConsoleScreenBufferError
        except ImportError:
            return ()
        return (NoConsoleScreenBufferError,)
    return ()

GUARD_S = 0.5
EMIT_GAP_S = 0.05
POLL_S = 0.05
PREVIEW_CHARS = 80
HINT = "請求執行中 · Enter 排隊於下個回合邊界注入 · Esc 中斷"
CTRL_D_HINT = "請求還在執行，Ctrl-D 不會結束 penna（Esc 或 Ctrl-C 可中斷這次請求）"

_YIELD_KEEP_DRAFT = "\x00yield"
_INTERRUPT = "\x00interrupt"


class InputGuard:
    def __init__(self, guard_s: float = GUARD_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.guard_s = guard_s
        self.clock = clock
        self.quiet_since = clock()
        self.swallowed: list[str] = []

    def arm(self) -> None:
        self.quiet_since = self.clock()

    def accept(self, data: str = "") -> bool:
        now = self.clock()
        if now - self.quiet_since >= self.guard_s:
            return True
        self.quiet_since = now
        if data and data.isprintable():
            self.swallowed.append(data)
        return False


class AboveInputWriter:
    def __init__(self, loop: asyncio.AbstractEventLoop, emit: Callable[[str], None], real: _WritableStream,
                 *, gap_s: float = EMIT_GAP_S) -> None:
        self._loop = loop
        self._emit_text = emit
        self._real = real
        self._gap = gap_s
        self._lock = threading.Lock()
        self._partial_chunks: list[str] = []
        self._ready: list[str] = []
        self._pump: asyncio.Task[None] | None = None
        self._flushing = False
        self._hurry = asyncio.Event()
        self._closed = False

    def write(self, data: str) -> int:
        if self._closed:
            return self._real.write(data)
        if not data:
            return 0
        has_newline = False
        with self._lock:
            if "\n" not in data:
                self._partial_chunks.append(data)
            else:
                has_newline = True
                head, _, tail = data.rpartition("\n")
                if self._partial_chunks:
                    self._partial_chunks.append(head)
                    self._partial_chunks.append("\n")
                    self._ready.append("".join(self._partial_chunks))
                    self._partial_chunks.clear()
                else:
                    self._ready.append(head + "\n")
                if tail:
                    self._partial_chunks.append(tail)
        if has_newline:
            try:
                self._loop.call_soon_threadsafe(self._kick)
            except RuntimeError:     # 迴圈已關閉
                self._emit_text(self._take())
        return len(data)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """不寫半行：Rich 每次 print 之後都會 flush，照做的話串流的半行文字就會夾在輸入框旁邊。"""

    @property
    def encoding(self) -> str:
        enc: object = getattr(self._real, "encoding", None)
        return enc if isinstance(enc, str) and enc else "utf-8"

    @property
    def errors(self) -> str | None:
        err: object = getattr(self._real, "errors", None)
        return err if isinstance(err, str) else None

    @property
    def closed(self) -> bool:
        return self._closed or bool(getattr(self._real, "closed", False))

    @property
    def name(self) -> str:
        stream_name: object = getattr(self._real, "name", None)
        if stream_name is None:
            return ""
        return stream_name if isinstance(stream_name, str) else str(stream_name)

    @property
    def buffer(self) -> _BinaryBuffer:
        buf: object = getattr(self._real, "buffer", None)
        if isinstance(buf, _BinaryBuffer):
            return buf
        raise AttributeError("underlying stream has no buffer")

    def isatty(self) -> bool:
        isatty = getattr(self._real, "isatty", None)
        return bool(isatty()) if callable(isatty) else False

    def fileno(self) -> int:
        fileno = getattr(self._real, "fileno", None)
        if callable(fileno):
            fd = fileno()
            if isinstance(fd, int):
                return fd
        raise io.UnsupportedOperation("fileno")

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def _take(self) -> str:
        with self._lock:
            text, self._ready = "".join(self._ready), []
        return text

    def _has_ready(self) -> bool:
        with self._lock:
            return bool(self._ready)

    def _kick(self) -> None:
        if self._pump is None or self._pump.done():
            self._pump = self._loop.create_task(self._run())

    async def _run(self) -> None:
        while True:
            text = self._take()
            if not text:
                return
            await self._emit(text)
            if self._gap and not self._flushing:
                try:
                    await asyncio.wait_for(self._hurry.wait(), self._gap)
                except TimeoutError:
                    pass

    async def _emit(self, text: str) -> None:
        from prompt_toolkit.application import get_app_or_none, run_in_terminal

        wrote: list[bool] = []

        def write_it() -> None:
            wrote.append(True)
            self._emit_text(text)

        try:
            app = get_app_or_none()
            if app is not None and app.is_running and app.loop is self._loop:
                await run_in_terminal(write_it, in_executor=False)
            else:
                write_it()
        except (OSError, RuntimeError):
            if not wrote:
                write_it()

    async def drain(self) -> None:
        self._flushing = True
        self._hurry.set()
        try:
            await asyncio.sleep(0)
            while True:
                pump = self._pump
                if pump is not None and not pump.done():
                    await asyncio.wait({pump})
                    continue
                if self._has_ready():
                    self._kick()
                    continue
                return
        finally:
            self._flushing = False
            self._hurry.clear()

    async def close(self) -> None:
        try:
            await self.drain()
        finally:
            self._closed = True
            with self._lock:
                tail = "".join(self._partial_chunks)
                self._partial_chunks.clear()
            if tail:
                self._emit_text(tail)


class SteerInput:
    def __init__(self, router: _SteerRouterProto, *, guard_s: float = GUARD_S,
                 clock: Callable[[], float] = time.monotonic, gap_s: float = EMIT_GAP_S,
                 on_take_back: Callable[[], str | None] | None = None) -> None:
        self.router = router
        self.guard_s = guard_s
        self.clock = clock
        self.gap_s = gap_s
        self.on_take_back = on_take_back
        self.direct: Callable[[str], None] = self._write_terminal
        self.hint = ""
        self.active = False
        self._draft_text = ""
        self._draft_cursor = 0
        self._owners = 0
        self._app: Application[str] | None = None
        self._session: PromptSession[str] | None = None
        self._idle: asyncio.Event | None = None
        self._yield_flag = False
        self._suppress_leftover = False
        self._task: asyncio.Task[None] | None = None
        self._writer: AboveInputWriter | None = None
        self._out: Output | None = None
        self._status: Text | None = None
        self._status_console: Console | None = None

    def take_status(self, bar: Text) -> bool:
        if not self.active:
            return False
        self._status = bar
        app = self._app
        if app is not None:
            app.invalidate()
        return True

    @property
    def live(self) -> bool:
        return self._app is not None

    @property
    def draft_text(self) -> str:
        if self._app is not None and self._session is not None:
            return str(self._session.default_buffer.text)
        return self._draft_text

    def take_carry(self) -> str:
        text, self._draft_text, self._draft_cursor = self._draft_text, "", 0
        return text

    def set_carry(self, text: str) -> None:
        self._draft_text = text
        self._draft_cursor = len(text)

    def mark_interrupted(self) -> None:
        self._suppress_leftover = True

    def restore_draft_or_notice(self, drained: Sequence[object]) -> None:
        """中斷退隊後：草稿空白則回填最後一筆到 carry；已有草稿則保留原草稿並提示退隊筆數。"""
        if not drained:
            return
        if not self.draft_text.strip():
            last = drained[-1]
            if isinstance(last, str):
                self.set_carry(last)
            else:
                text = str(getattr(last, "text", "") or "")
                atts = getattr(last, "attachments", ()) or ()
                if atts:
                    chips = " ".join(
                        f"[圖片: {a.display_name()}]" if hasattr(a, "display_name") else f"[檔案: {getattr(a, 'name', 'attachment')}]"
                        for a in atts
                    )
                    text = f"{chips} {text}".strip() if text else chips
                self.set_carry(text)
            if len(drained) > 1:
                self._say(f"· 已退隊 {len(drained)} 筆待處理項目（最後一筆已回填）")
        else:
            self._say(f"· 已退隊 {len(drained)} 筆待處理項目")

    def _usable(self) -> bool:
        r = self.router
        if r.screen is not None or not (r.is_interactive_tty and r._started) or r._loop is None:
            return False
        if r._pt_output is not None:
            return True
        if not sys.stdout.isatty():
            return False
        from prompt_toolkit.utils import is_dumb_terminal
        return not is_dumb_terminal()

    @asynccontextmanager
    async def scope(self) -> AsyncIterator[None]:
        if self.active or not self._usable():
            yield
            return
        r = self.router
        scope_errors: tuple[type[Exception], ...] = (
            OSError,
            RuntimeError,
            ValueError,
            LookupError,
            *_win32_console_errors(),
        )
        try:
            self._session = self._session or self._build_session()
            from prompt_toolkit.application import get_app_session
            self._out = r._pt_output or get_app_session().output
        except scope_errors as exc:
            self._say(f"· 請求執行中無法保留輸入框：{exc}")
            yield
            return
        # 和全螢幕一樣開 kitty 鍵盤協定，Shift+Enter 才和 Enter 分得開；PENNA_KITTY_KEYS=0 不開
        kitty = is_vt_output(self._out) and env_raw("PENNA_KITTY_KEYS", "1") != "0"
        if kitty:
            self._write_terminal(KITTY_KEYS_ON)
        loop = asyncio.get_running_loop()
        self._idle = asyncio.Event()
        self._idle.set()
        self.hint = ""
        saved_out, saved_err = sys.stdout, sys.stderr
        console = r.console
        saved_legacy = bool(console.legacy_windows) if console is not None else False
        writer = self._writer = AboveInputWriter(loop, lambda text: self.direct(text), saved_out, gap_s=self.gap_s)
        sys.stdout = sys.stderr = writer
        if saved_legacy and console is not None:  # 舊版 Windows 主控台 Rich 會繞過 stdout 直接呼叫 API，攔不到
            console.legacy_windows = False
        self.active = True
        self._task = loop.create_task(self._run())
        try:
            yield
        finally:
            self.active = False
            try:
                self._leave()
                await asyncio.gather(self._task, return_exceptions=True)
            finally:
                try:
                    await writer.close()
                finally:
                    sys.stdout, sys.stderr = saved_out, saved_err
                    if saved_legacy and console is not None:
                        console.legacy_windows = saved_legacy
                    self._writer = None
                    if kitty:
                        self._write_terminal(KITTY_KEYS_OFF)
                    suppress, self._suppress_leftover = self._suppress_leftover, False
                    left = 0 if r.eof or suppress else r.prompts.qsize()
                    if left:
                        self._say(f"· 有 {left} 則排入的輸入沒趕上這次請求，接著依序處理")
                    if self._status is not None and r.on_status_flush is not None:
                        r.on_status_flush()
                    self._status = None

    @asynccontextmanager
    async def suspended(self) -> AsyncIterator[InputGuard | None]:
        if not self.active:
            yield None
            return
        self._owners += 1
        guard = InputGuard(self.guard_s, self.clock)
        had_draft = False
        try:
            if self.live:
                if self._writer is not None:
                    await self._writer.drain()
                self._leave()
            if self._idle is None:
                raise RuntimeError("steering idle event is not initialized")
            await self._idle.wait()
            had_draft = bool(self._draft_text)
            yield guard
        finally:
            if guard.swallowed and had_draft:
                self._append("".join(guard.swallowed))
            self._owners -= 1

    def _prompt_locked(self) -> bool:
        lock = self.router.prompt_lock
        return lock is not None and lock.locked()

    async def _run(self) -> None:
        r = self.router
        try:
            while self.active:
                if self._owners or self._prompt_locked():
                    await asyncio.sleep(POLL_S)
                    continue
                res = await self._read_one()
                if res[0] == "line":
                    self._submit(res[1])
                elif res[0] == "interrupt":
                    self._interrupt()
                elif res[0] == "eof":
                    r._deliver(None)
                    return
                elif res[0] == "error":
                    self._say(f"· 請求執行中的輸入框已關閉：{res[1]}")
                    return
        except (OSError, RuntimeError, ValueError) as exc:
            self._say(f"· 請求執行中的輸入框已關閉：{exc}")

    async def _read_one(self) -> _ReadResult:
        from prompt_toolkit.document import Document

        session = self._session
        if session is None:
            raise RuntimeError("steering session is not initialized")
        if self._idle is None:
            raise RuntimeError("steering idle event is not initialized")
        self._idle.clear()
        self._yield_flag = False
        self._app = session.app
        try:
            result = await session.prompt_async(
                self._message(), default=Document(self._draft_text, self._draft_cursor),
                pre_run=self._pre_run, handle_sigint=False, set_exception_handler=False)
        except EOFError:
            return "eof", None
        except (OSError, RuntimeError, ValueError) as exc:
            return "error", exc
        finally:
            self._app = None
            doc = session.default_buffer.document
            self._draft_text, self._draft_cursor = doc.text, doc.cursor_position
            self._idle.set()
        if result == _YIELD_KEEP_DRAFT:
            self._fold_typeahead(session)
            return "yield", None
        if result == _INTERRUPT:
            return "interrupt", None
        self._draft_text, self._draft_cursor = "", 0
        return "line", result

    def _pre_run(self) -> None:
        if self._yield_flag and self._app is not None:
            self._app.exit(result=_YIELD_KEEP_DRAFT)

    def _leave(self) -> None:
        self._yield_flag = True
        app = self._app
        if app is not None and app.future is not None and not app.future.done():
            app.exit(result=_YIELD_KEEP_DRAFT)

    def _append(self, text: str) -> None:
        self._draft_text += text
        self._draft_cursor = len(self._draft_text)

    def _fold_typeahead(self, session: PromptSession[str]) -> None:
        """輸入框收起時，prompt_toolkit 會把還沒處理的鍵存成 typeahead，下一個應用程式一開就先吃掉。"""
        from prompt_toolkit.input.typeahead import get_typeahead

        try:
            pending = get_typeahead(session.app.input)
        except (AttributeError, OSError, RuntimeError):
            return
        extra = "".join(kp.data for kp in pending if len(kp.data) == 1 and kp.data.isprintable())
        if extra:
            self._append(extra)

    def _submit(self, line: str) -> None:
        r = self.router
        self.hint = ""
        stripped = line.strip()
        if not stripped:
            return
        r._deliver(line)
        preview = " ".join(stripped.split())
        if len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS - 1] + "…"
        mark = "↳" if can_print(r.console, "↳") else "->"
        if stripped.startswith(("/", "!")):
            what = "已排入指令（請求結束後執行）"
        else:
            what = "已排隊（將於下個回合邊界注入）"
        self._say(f"{mark} {what}：{preview}")

    def _say(self, text: str) -> None:
        r = self.router
        if r.on_notice is not None:
            r.on_notice(safe(r.console, text))
        elif r.console is not None:
            r.console.print(Text(safe(r.console, text), style="dim"), soft_wrap=True)

    def _interrupt(self) -> None:
        hook = self.router.on_interrupt
        if hook is not None:
            hook()

    def _message(self) -> StyleAndTextTuples:
        mark = "↳" if can_print(self.router.console, "↳") else "->"
        return [("fg:ansicyan", f"{mark} ")]

    def _toolbar(self) -> StyleAndTextTuples:
        from prompt_toolkit.formatted_text import ANSI, to_formatted_text

        hint: StyleAndTextTuples = [("fg:#888888", self.hint or HINT)]
        if self._status is None:
            return hint
        console_src = self.router.console
        if self._status_console is None:
            from rich.console import Console
            raw_cs = console_src.color_system if console_src is not None else None
            color_system = _COLOR_SYSTEMS.get(raw_cs or "", "standard")
            self._status_console = Console(
                file=io.StringIO(),
                force_terminal=True,
                highlight=False,
                color_system=color_system,
                legacy_windows=False,
            )
        console = self._status_console
        src_width = console_src.width if console_src is not None else 80
        console.width = max(src_width - 1, 20)     # 剛好滿一列會讓終端機多捲一行
        with console.capture() as cap:
            console.print(self._status, end="", soft_wrap=True)
        return [*to_formatted_text(ANSI(cap.get())), ("", "\n"), *hint]

    def _wants_completion(self) -> bool:
        """只有打斜線指令或 @ 路徑時才邊打邊補全：prompt_toolkit 開著邊打邊補全就會在輸入行底下固定留 8 列空白給選單。"""
        from prompt_toolkit.application import get_app_or_none

        app = get_app_or_none()
        if app is None:
            return False
        text = app.current_buffer.document.text_before_cursor
        word = text.rsplit(None, 1)[-1] if text.strip() and not text[-1].isspace() else ""
        return text.startswith("/") or word.startswith("/") or word.startswith("@")

    def _build_session(self) -> PromptSession[str]:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.styles import Style

        install_vt_parser_guard()
        r = self.router
        session: PromptSession[str] = PromptSession(
            history=InMemoryHistory(),
            completer=make_completer(lambda: r._commands, r.workdir, r.read_denied),
            complete_while_typing=Condition(self._wants_completion),
            key_bindings=self._key_bindings(),
            bottom_toolbar=self._toolbar,
            style=Style.from_dict({"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}),
            erase_when_done=True,
            input=r._pt_input,
            output=r._pt_output,
        )

        def _clear_hint(_buffer: object) -> None:
            self.hint = ""

        session.default_buffer.on_text_changed += _clear_hint
        session.app.timeoutlen = session.app.ttimeoutlen = ESC_TIMEOUT_S   # 單按 Esc 立刻算數，和全螢幕一樣
        return session

    def _key_bindings(self) -> KeyBindings:
        from prompt_toolkit.application import get_app
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings

        kb = KeyBindings()
        blank = Condition(lambda: not get_app().current_buffer.text.strip())
        empty = Condition(lambda: not get_app().current_buffer.text)
        not_menu = Condition(lambda: not menu_open(get_app().current_buffer))

        def _cycle_mode(event: KeyPressEvent) -> None:
            hook = self.router.on_cycle_mode
            if hook is not None:
                self.hint = str(hook() or "")
                event.app.invalidate()

        add_prompt_bindings(kb, on_cycle_mode=_cycle_mode)
        add_ignore_alt_chords(kb)   # 沒綁定的 Alt+鍵不能拆成 Esc（中斷）加那個鍵

        @kb.add("up", filter=empty & not_menu)
        def _pull_back(event: KeyPressEvent) -> None:
            from prompt_toolkit.document import Document

            buf = event.current_buffer
            hook = self.on_take_back
            line = hook() if hook is not None else None
            if line is None:
                buf.auto_up(count=event.arg)
                return
            buf.document = Document(line, cursor_position=len(line))

        @kb.add("escape")
        def _escape(event: KeyPressEvent) -> None:
            buf = event.current_buffer
            if menu_open(buf):
                buf.cancel_completion()
            else:
                event.app.exit(result=_INTERRUPT)

        @kb.add("enter", filter=blank)
        def _empty_enter(event: KeyPressEvent) -> None:
            ...

        @kb.add("c-c")
        def _interrupt(event: KeyPressEvent) -> None:
            event.app.exit(result=_INTERRUPT)

        @kb.add("c-d")
        def _ctrl_d(event: KeyPressEvent) -> None:
            if event.current_buffer.text:
                event.current_buffer.delete(1)
            else:
                self.hint = CTRL_D_HINT
                event.app.invalidate()

        return kb

    def _write_terminal(self, text: str) -> None:
        out = self._out
        if out is None:
            raise RuntimeError("steering output is not initialized")
        out.enable_autowrap()
        out.write_raw(text)
        out.flush()
