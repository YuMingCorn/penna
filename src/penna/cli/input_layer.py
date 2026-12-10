from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rich.console import Console
from rich.text import Text

from ..runtime import events as ev
from .ask_form import QuestionForm, add_form_bindings, parse_reply, print_question, skipped_answer
from .history import DEFAULT_HISTORY_SIZE, make_history
from .keymap import (ESC_TIMEOUT_S, add_edit_bindings, add_ignore_alt_chords, add_prompt_bindings,
                     add_single_line_paste, caret_window, delete_selection, field_fragments, focus_window, hidden_field,
                     install_vt_parser_guard, strip_continuation)
from .steering import InputGuard, SteerInput

CHOICE_PLACEHOLDER = "(type something)"
CHOICE_HINT = "↑↓ 選擇 · Enter 確認 · Esc 取消"
CHOICE_HINT_FREE = "↑↓ 選擇或直接輸入 · Enter 確認 · Esc 取消"
STEER_BADGE = "[立即注入] "
FALLBACK_NOTICE = "互動選單未啟用（未安裝 prompt_toolkit）"


@dataclass
class Choice:
    key: str
    label: str
    description: str = ""
    value: str | None = None

    def resolved_value(self) -> str:
        return self.key if self.value is None else self.value


PANEL_MAX_ROWS = 32


def _has_prompt_toolkit() -> bool:
    return importlib.util.find_spec("prompt_toolkit") is not None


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
    return line.strip().startswith("/")


class DeferredEchoLine(str):
    ...


class WaitingLines(asyncio.Queue):
    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        super().__init__()
        self._on_change = on_change

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    def _put(self, item: str | None) -> None:
        super()._put(item)
        self._changed()

    def _get(self) -> str | None:
        item = super()._get()
        self._changed()
        return item

    def snapshot(self) -> list[str]:
        return [line for line in self._queue if line is not None]

    def pop_last(self, accept: Callable[[str], bool] = lambda line: True) -> str | None:
        for i in range(len(self._queue) - 1, -1, -1):
            line = self._queue[i]
            if line is not None and accept(line):
                del self._queue[i]
                self._changed()
                return line
        return None


class InputRouter:
    def __init__(
        self,
        console: Console | None,
        *,
        commands: list[tuple[str, str]] | None = None,
        force_fallback: bool = False,
        stdin: Any = None,
        workdir: Path | None = None,
        pt_input: Any = None,
        pt_output: Any = None,
        history_size: int = DEFAULT_HISTORY_SIZE,
        read_denied: Callable[[], Callable[[Path], bool] | None] | None = None,
    ) -> None:
        self.console = console
        self.read_denied = read_denied      # @ 補全不列出讀取被拒絕的檔案
        self.history_size = history_size
        self._pt_input = pt_input
        self._pt_output = pt_output
        self.workdir = Path(workdir) if workdir is not None else Path.cwd()
        self.on_cycle_mode: Callable[[], str] | None = None
        self._toolbar_text = ""
        self.prompts = WaitingLines(self._waiting_changed)     # Enter：排隊，等這次請求整個結束才當下一個請求
        self.steers = WaitingLines(self._steers_changed)       # Ctrl+Enter／Alt+S：立即注入，下一個回合邊界就送進去
        # steers 裡有可注入的行（不是斜線指令）時設起來：agent.scope.steer_signal 用它打斷進行中的串流或工具批次。
        # 每次 steers 增減都重算（deliver_steer、drain_steer、next_prompt、take_back），訊號不會過期
        self.steer_signal = asyncio.Event()
        self._waiters: list[asyncio.Future[str]] = []
        self._held: list[str] = []
        self._drained_quiet: list[str] = []   # drain_steer 交出的「用到才回顯」行，交還時再包回 DeferredEchoLine
        self._loop: asyncio.AbstractEventLoop | None = None
        self.eof = False
        self.on_interrupt: Callable[[], Any] | None = None
        self._commands: list[tuple[str, str]] = list(commands or [])
        self._force_fallback = force_fallback
        self._stdin = stdin
        self._started = False
        self._tty_session: Any = None
        self._history: Any = None
        self._ask_session: Any = None
        self._tty_executor: ThreadPoolExecutor | None = None
        self._tty_lock: asyncio.Lock | None = None
        self.screen: Any = None
        self.prompt_lock: asyncio.Lock | None = None
        self.on_notice: Callable[[str], None] | None = None
        self.on_status_flush: Callable[[], None] | None = None
        self._active_guard: InputGuard | None = None
        self._steer = SteerInput(self)

    def steering(self):
        return self._steer.scope()

    def take_status(self, bar: Any) -> bool:
        return self._steer.take_status(bar)

    @property
    def steer_live(self) -> bool:
        return self._steer.live

    @property
    def steer_draft(self) -> str:
        return self._steer.draft_text

    @property
    def steer_hint(self) -> str:
        return self._steer.hint

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._commands = list(commands)

    def attach_screen(self, screen: Any) -> None:
        self.screen = screen
        screen.on_submit = self._deliver
        screen.on_steer = self.deliver_steer
        screen.on_interrupt = lambda: bool(self.on_interrupt is not None and self.on_interrupt())
        screen.on_cycle_mode = lambda: str(self.on_cycle_mode() or "") if self.on_cycle_mode is not None else ""
        screen.waiting = self.waiting
        screen.take_back = self.take_back
        screen.read_denied = self.read_denied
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

    def _make_key_bindings(self) -> Any:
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

    def _build_prompt_session(self) -> Any:
        from prompt_toolkit import PromptSession

        from .completion import make_completer

        install_vt_parser_guard()
        self._history = make_history(self.history_size)
        return PromptSession(
            history=self._history,
            completer=make_completer(lambda: self._commands, self.workdir, self.read_denied),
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

    def _deliver(self, line: str | None) -> None:
        if line is None:
            self.eof = True
            for fut in self._waiters:
                if not fut.done():
                    fut.set_exception(EOFError())
            self._waiters.clear()
            self.prompts.put_nowait(None)
            return
        while self._waiters:
            fut = self._waiters.pop(0)
            if not fut.done():
                fut.set_result(line)
                return
        self.prompts.put_nowait(line)

    def deliver_steer(self, line: str) -> None:
        """立即注入：drain_steer 只取這個佇列；請求結束時還沒注入的，next_prompt 會先處理。"""
        self.steers.put_nowait(line)

    def close(self) -> None:
        executor, self._tty_executor = self._tty_executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    async def _run_tty(self, fn) -> Any:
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

    def _ask_prompt_session(self) -> Any:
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
                frags.append((style, f"{pointer}[{ch.key}] {ch.label}{desc}\n"))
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
            except Exception:  # noqa: BLE001
                pass

        if self.console is not None:
            if prompt:
                self.console.print(Text(prompt))
            for i, ch in enumerate(choices, 1):
                line = Text(f"  {i}. [{ch.key}] {ch.label}")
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
            except Exception:  # noqa: BLE001
                pass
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

    async def open_panel(self, panel: Any) -> bool:
        if self.eof:
            return False
        if self.screen is not None:
            return await self.screen.open_panel(panel)
        if not (self.is_interactive_tty and self._started):
            return False
        on_set = getattr(panel, "on_set", None)          # 新增模型的面板沒有 on_set：關掉之後才在迴圈上儲存
        if on_set is not None:
            panel.on_set = lambda key, value: self._call_on_loop(on_set, key, value)
        try:
            await self._run_tty(lambda: self._tty_panel_sync(panel))
        finally:
            if on_set is not None:
                panel.on_set = on_set
        return True

    def _call_on_loop(self, fn: Callable[..., Any], *args: Any, timeout: float = 30.0) -> Any:
        loop = self._loop
        if loop is None or not loop.is_running():
            return fn(*args)
        done: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def _run() -> None:
            try:
                done.set_result(fn(*args))
            except Exception as exc:  # noqa: BLE001
                done.set_exception(exc)

        loop.call_soon_threadsafe(_run)
        return done.result(timeout)

    def _tty_panel_sync(self, panel: Any) -> None:
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.controls import FormattedTextControl

        from .panel import add_panel_bindings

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

    async def next_prompt(self) -> str:
        if not self.steers.empty():
            return self.show_consumed(self.steers.get_nowait())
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

    def show_consumed(self, line: str) -> str:
        if isinstance(line, DeferredEchoLine) and self.screen is not None:
            self.screen.echo_prompt(line)
        return str(line)

    def return_steers(self, lines: list[str]) -> None:
        """請求停了但沒注入的中途指示放回佇列最前面（比之後才打的行早），請求結束後 next_prompt 先處理它們。"""
        later = self.steers.snapshot()
        while not self.steers.empty():
            self.steers.get_nowait()
        quiet, self._drained_quiet = self._drained_quiet, []
        returned: list[str] = []
        for line in lines:
            if line in quiet:
                quiet.remove(line)
                returned.append(DeferredEchoLine(line))
            else:
                returned.append(line)
        for line in [*returned, *later]:
            self.steers.put_nowait(line)

    def drain_steer(self) -> list[str]:
        """只取立即注入的佇列；Enter 排隊的 prompts 留給 next_prompt。"""
        out: list[str] = []
        self._drained_quiet = []
        while True:
            try:
                line = self.steers.get_nowait()
            except asyncio.QueueEmpty:
                break
            if line is None:
                continue
            quiet = isinstance(line, DeferredEchoLine)
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                self._held.append(DeferredEchoLine(line) if quiet else line)
                continue
            if quiet:
                self._drained_quiet.append(str(line))
            out.append(str(line))
        return out

    def take_held(self) -> list[str]:
        out, self._held = self._held, []
        self._waiting_changed()
        return out

    pop_held = take_held

    def has_draft(self) -> bool:
        """The user has typed text in the input box that is not sent yet."""
        return self.screen is not None and self.screen.has_draft()

    def waiting(self) -> tuple[list[str], list[str]]:
        lines: list[str] = []
        commands = list(self._held)
        for badge, queue in ((STEER_BADGE, self.steers), ("", self.prompts)):
            for line in queue.snapshot():
                line = line.strip()
                if _is_command(line):
                    commands.append(line)
                elif line:
                    lines.append(badge + line)
        return lines, commands

    def take_back(self) -> str | None:
        def accept(line: str) -> bool:
            return bool(line.strip()) and not _is_command(line)

        line = self.prompts.pop_last(accept)
        if line is None:
            line = self.steers.pop_last(accept)
        return None if line is None else str(line)

    def _steers_changed(self) -> None:
        live = any(line.strip() and not _is_command(line) for line in self.steers.snapshot())
        apply = self.steer_signal.set if live else self.steer_signal.clear
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop and loop.is_running():
            loop.call_soon_threadsafe(apply)    # asyncio.Event 不是執行緒安全的：從別的執行緒來就交給迴圈設
        else:
            apply()
        self._waiting_changed()

    def _waiting_changed(self) -> None:
        if self.screen is not None:
            self.screen.app.invalidate()
