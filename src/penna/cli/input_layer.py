"""互動輸入層（InputLayer）：統一管理終端機 stdin 讀取、選擇選單與斜線指令補全。

設計原則：
- 單一 stdin 擁有者：非 TTY 或未安裝 prompt_toolkit 時走原本的 input() daemon 執行緒；
  TTY 且已安裝 prompt_toolkit 時改由 PromptSession 在單一 executor 執行緒讀取，絕不兩邊搶 stdin。
- 非 TTY / -p 行為與既有 InputRouter 100% 相容。
- TTY + prompt_toolkit 的輸入是「拉」的（只有 next_prompt 會開提示），請求執行中沒有人讀 stdin；
  所以 steering() 範圍（cli/steering.py）在請求執行期間保持一行輸入框，打的字進 prompts 佇列成為中途指示，
  確認選單與 AskUser 表單要用終端機時由 _run_tty 先請輸入框收起，用完才讓它回來。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rich.console import Console
from rich.text import Text

from ..runtime import events as ev
from ..tools.files import ignored_dirs
from .ask_form import QuestionForm, parse_reply, print_question, skipped_answer
from .history import DEFAULT_HISTORY_SIZE, make_history
from .keymap import (ESC_TIMEOUT_S, add_edit_bindings, add_ignore_alt_chords, add_prompt_bindings,
                     add_single_line_paste, focus_window, hidden_field, install_vt_parser_guard, strip_continuation)
from .steering import InputGuard, SteerInput

FALLBACK_NOTICE = "互動選單未啟用（未安裝 prompt_toolkit）"


@dataclass
class Choice:
    """互動選單的單一選項。"""
    key: str
    label: str
    description: str = ""
    value: str | None = None

    def resolved_value(self) -> str:
        return self.key if self.value is None else self.value


AT_PATH_MAX_ENTRIES = 200
PANEL_MAX_ROWS = 32   # 一般模式的 Settings 頁最多佔幾列（全螢幕模式用整個畫面）


def at_path_candidates(workdir: Path, partial: str) -> list[tuple[str, bool]]:
    """`@` 路徑補全的候選：只列 partial 所在的那一層（os.scandir），回傳 (相對路徑, 是否目錄)。
    跳過 Glob/Grep 同一份忽略清單（ignored_dirs）；隱藏檔只有在 partial 的檔名部分以 . 開頭時才列；
    資料夾排前面、結尾帶 /，最多 AT_PATH_MAX_ENTRIES 筆。"""
    norm = partial.replace("\\", "/")
    head, _, prefix = norm.rpartition("/")
    base = workdir / head if head else workdir
    if norm.startswith("/"):
        base = Path(head or "/")
    try:
        entries = list(os.scandir(base))
    except OSError:
        return []
    skip = ignored_dirs(workdir)
    low = prefix.lower()
    shown_head = head + "/" if head else ""
    found: list[tuple[str, bool]] = []
    for entry in entries:
        name = entry.name
        if name in skip or not name.lower().startswith(low):
            continue
        if name.startswith(".") and not prefix.startswith("."):
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        found.append((shown_head + name + ("/" if is_dir else ""), is_dir))
    found.sort(key=lambda it: (not it[1], it[0].lower()))
    return found[:AT_PATH_MAX_ENTRIES]


def _has_prompt_toolkit() -> bool:
    return importlib.util.find_spec("prompt_toolkit") is not None


def make_completer(commands: list[tuple[str, str]], workdir: Path) -> Any:
    """斜線指令（整行以 / 開頭）與 @ 檔案路徑（游標前的字以 @ 開頭）合併的補全器。"""
    from prompt_toolkit.completion import Completer, Completion

    class ReplCompleter(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            word = text.rsplit(None, 1)[-1] if text.strip() and not text[-1].isspace() else ""
            if word.startswith("@"):
                for rel, is_dir in at_path_candidates(workdir, word[1:]):
                    yield Completion("@" + rel, start_position=-len(word),
                                     display_meta="目錄" if is_dir else "")
                return
            if not text.startswith("/") or " " in text:
                return
            low = text.lower()
            for name, desc in commands:
                if name.lower().startswith(low):
                    yield Completion(name, start_position=-len(text), display_meta=desc)

    return ReplCompleter()


def _match_choice(raw: str, choices: list[Choice], *, default: str | None, allow_free_text: bool) -> str | None:
    """比對文字輸入與選項清單；比對失敗且不允許自由文字時回傳 None。"""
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
    """排隊的行是斜線指令：不注入模型，等請求結束再執行（drain_steer 收進 _held）。"""
    return line.strip().startswith("/")


class QuietLine(str):
    """全螢幕裡排在後面送出的行（請求執行中，或前面還有行在排）：還沒寫進對話紀錄，只在輸入框上方的預覽裡。
    「回顯過沒有」跟著佇列裡的這一則走，不另存一份：真的被取用時才寫進對話紀錄，而且只寫一次——
    drain_steer 注入模型（Renderer 印「已注入你的中途指示」）、next_prompt 當成下一個提示取走（回顯成 `> 行`）、
    收進 _held 的斜線指令執行時（show_consumed）。↑ 取回就完全沒有痕跡。"""


class WaitingLines(asyncio.Queue):
    """排隊等著送出的輸入，None 是輸入結束的記號。InputRouter.prompts 就是它：全螢幕的預覽、↑ 取回、
    drain_steer 讀的是同一份，所以畫面上看到的就是會送出去的，沒有第二份可以對不上。每次增減都呼叫 on_change。"""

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
        """目前排著的行，依送出順序，不含輸入結束的記號。"""
        return [line for line in self._queue if line is not None]

    def pop_last(self, accept: Callable[[str], bool] = lambda line: True) -> str | None:
        """取走最後一個 accept 的行；輸入結束的記號與不 accept 的行留在原處。沒有就回傳 None。"""
        for i in range(len(self._queue) - 1, -1, -1):
            line = self._queue[i]
            if line is not None and accept(line):
                del self._queue[i]
                self._changed()
                return line
        return None


class InputRouter:
    """唯一讀 stdin 的地方。

    - 非 TTY 或未安裝 prompt_toolkit：使用單一 daemon 執行緒跑 input() + _waiters / prompts 佇列。
    - TTY 且已安裝 prompt_toolkit：使用 PromptSession（單一 executor 執行緒），提供斜線指令補全、
      輸入歷史、反斜線多行續行與方向鍵互動選單。
    """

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
    ) -> None:
        self.console = console
        self.history_size = history_size
        self._pt_input = pt_input     # 測試用：prompt_toolkit 選單的輸入（管線）與輸出；None 就用真的終端機
        self._pt_output = pt_output
        self.workdir = Path(workdir) if workdir is not None else Path.cwd()
        self.on_cycle_mode: Callable[[], str] | None = None   # Shift+Tab：切換權限模式，回傳要顯示的文字（在事件迴圈執行緒呼叫）
        self._toolbar_text = ""
        self.prompts = WaitingLines(self._waiting_changed)
        self._waiters: list[asyncio.Future[str]] = []
        self._held: list[str] = []   # 中途打的斜線指令：先收著，等這次請求結束再執行
        self._loop: asyncio.AbstractEventLoop | None = None
        self.eof = False
        self.on_interrupt: Callable[[], Any] | None = None   # 提示上按 Ctrl-C 時在事件迴圈執行緒呼叫（CLI 的單一中斷入口）
        self._commands: list[tuple[str, str]] = list(commands or [])
        self._force_fallback = force_fallback
        self._stdin = stdin
        self._started = False
        self._tty_session: Any = None
        self._history: Any = None            # 主提示的輸入歷史（PennaHistory）；只有主提示接它，見 _prompt_line_sync
        self._ask_session: Any = None        # 權限詢問等單行問答用的提示：不接輸入歷史
        self._tty_executor: ThreadPoolExecutor | None = None
        self._tty_lock: asyncio.Lock | None = None
        self.screen: Any = None
        self.prompt_lock: asyncio.Lock | None = None   # app.py 給確認與提問共用的鎖：它被持有時，請求執行中的輸入框不回來
        self.on_notice: Callable[[str], None] | None = None   # 輸入框要印的提示行（Renderer.note：不會黏在狀態列或半行文字後面）
        self.on_status_flush: Callable[[], None] | None = None   # 輸入框收起後補印最後一版狀態列（Renderer.print_status）
        self._active_guard: InputGuard | None = None   # 正在跑的選單／表單的防誤觸（只有從輸入框手上借走時才有）
        self._steer = SteerInput(self)

    def steering(self):
        """請求執行期間讓輸入框保持開著：打的字進 prompts 佇列，成為下一輪的中途指示（見 cli/steering.py）。
        不是互動 TTY（非 TTY、-p、全螢幕）時什麼都不做。"""
        return self._steer.scope()

    def take_status(self, bar: Any) -> bool:
        """Renderer 的狀態列出口：請求執行中的輸入框開著時由它的工具列畫，回傳 True。"""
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

    def attach_screen(self, screen: Any) -> None:
        """全螢幕模式（cli/screen.py）：輸入框取代 stdin 讀取。送出的每一行都進 prompts 佇列，
        所以請求跑到一半送出的就是中途指示（drain_steer）；詢問改由輸入框回答。"""
        self.screen = screen
        screen.on_submit = self._deliver
        screen.on_interrupt = lambda: bool(self.on_interrupt is not None and self.on_interrupt())
        screen.on_cycle_mode = lambda: str(self.on_cycle_mode() or "") if self.on_cycle_mode is not None else ""
        screen.waiting = self.waiting
        screen.take_back = self.take_back
        for line in screen.take_pending():   # 啟動期間（接上之前）打的行與 Ctrl-D：照順序進佇列，就像接上之後才打的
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
        """共用的提示綁定（換行、復原、刪詞，見 cli/keymap.py）；Shift+Tab 呼叫 on_cycle_mode 並把結果顯示在底部工具列。"""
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
        """在提示的 worker 執行緒上呼叫：把 on_cycle_mode 丟回事件迴圈執行緒執行（與 on_interrupt 同一模式），
        等結果回來當作要顯示的文字。沒有掛 callback 或迴圈不可用時回傳 None。"""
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

        install_vt_parser_guard()
        self._history = make_history(self.history_size)
        return PromptSession(
            history=self._history,
            completer=make_completer(list(self._commands), self.workdir),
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

    async def _run_tty(self, fn) -> Any:
        if self._tty_executor is None:
            self._tty_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="penna-tty-input")
        if self._tty_lock is None:
            self._tty_lock = asyncio.Lock()
        if self._tty_session is None:
            self._tty_session = self._build_prompt_session()
        loop = asyncio.get_running_loop()
        # 請求執行中輸入框是開著的：先請它收起（草稿記下來），用完才讓它回來；沒開的時候 guard 是 None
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
        """權限詢問與其他單行問答用的提示：和主提示分開，不接輸入歷史
        （↑ 不會翻出主提示打過的指令，回答也不會被記下來）。"""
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
        """use_completer=True 是主提示：續行接成一筆，照原樣（含換行）記進輸入歷史一次；
        其他（權限詢問、ask_text）用不接歷史的另一個提示，什麼都不記。"""
        session = self._tty_session if use_completer else self._ask_prompt_session()
        kwargs: dict[str, Any] = {"default": default}
        if not use_completer:
            kwargs["completer"] = None
        lines: list[str] = []
        current_prompt = prompt_text
        while True:
            part = session.prompt(current_prompt, **kwargs)
            self._toolbar_text = ""   # Shift+Tab 的提示只顯示到這一行送出，之後 /mode 等改了也不會殘留舊值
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
        """權限詢問或其他單行輸入：印出提示並拿下一行。
        eof_ends_input=False：這一行上的 Ctrl-D 只表示「這個問題不回答」（AskUser 的問題），不會讓整個輸入層結束。"""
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
        """向使用者詢問一段文字；留空時回傳 default。"""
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
    ) -> str:
        from prompt_toolkit.application import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
        from prompt_toolkit.utils import get_cwidth

        install_vt_parser_guard()
        idx = 0
        if default is not None:
            low_def = default.lower()
            for i, ch in enumerate(choices):
                if ch.key.lower() == low_def or (ch.value is not None and ch.value.lower() == low_def):
                    idx = i
                    break

        state: dict[str, Any] = {"idx": idx, "free_mode": False, "result": None, "cancelled": False}
        free = Buffer(multiline=False)       # 自由輸入的文字：游標、詞跳轉、復原都由 Buffer 與 keymap 的綁定負責
        free_mode = Condition(lambda: state["free_mode"])

        def render_text():
            frags: list[tuple[str, str]] = [("bold", f"{prompt}\n")]
            for i, ch in enumerate(choices):
                pointer = "❯ " if i == state["idx"] and not state["free_mode"] else "  "
                style = "reverse" if i == state["idx"] and not state["free_mode"] else ""
                desc = f" — {ch.description}" if ch.description else ""
                frags.append((style, f"{pointer}[{ch.key}] {ch.label}{desc}"))
                if i < len(choices) - 1 or not state["free_mode"]:
                    frags.append(("", "\n"))
            if not state["free_mode"]:
                hint = "↑/↓ 移動 · Enter 確認 · 直接按選項鍵"
                if allow_free_text:
                    hint += " · 按 : 進入自由輸入"
                frags.append(("fg:#888888", hint))
            return frags

        label = "輸入："
        options = Window(FormattedTextControl(render_text))
        free_window = Window(BufferControl(buffer=free), wrap_lines=True, dont_extend_height=True)
        free_row = ConditionalContainer(
            VSplit([Window(FormattedTextControl([("bold", label)]), width=get_cwidth(label), dont_extend_width=True),
                    free_window]), filter=free_mode)

        kb = KeyBindings()
        guard = self._active_guard

        def held(data: str) -> bool:
            """從輸入框手上借走終端機時：使用者還在打字，Enter 與可印字元先吞掉（見 InputGuard）。"""
            return guard is not None and not guard.accept(data)

        @kb.add("up")
        def _up(event):
            if not state["free_mode"]:
                state["idx"] = (state["idx"] - 1) % len(choices)

        @kb.add("down")
        def _down(event):
            if not state["free_mode"]:
                state["idx"] = (state["idx"] + 1) % len(choices)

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

        @kb.add("escape")
        def _esc(event):
            if state["free_mode"]:
                state["free_mode"] = False
                free.reset()                         # 離開自由輸入：欄位回到原本的空白
                focus_window(event.app, options)
            else:
                state["cancelled"] = True
                event.app.exit()

        @kb.add("<any>")
        def _any(event):
            data = event.data
            if state["free_mode"]:
                # 可印字元（含輸入法一次送來的一段字）插進欄位；其他的鍵（方向鍵、Ctrl+…）是 Buffer 的內建綁定
                if data and data.isprintable() and not held(data):
                    free.save_to_undo_stack()
                    free.insert_text(data)
                return
            if not data or len(data) != 1 or ord(data) < 32 or held(data):
                return
            if allow_free_text and data == ":":
                state["free_mode"] = True
                free.reset()
                focus_window(event.app, free_window)
                return
            matched = _match_choice(data, choices, default=None, allow_free_text=False)
            if matched is not None:
                state["result"] = matched
                event.app.exit()

        add_edit_bindings(kb, filter=free_mode)
        add_single_line_paste(kb, filter=free_mode)
        add_ignore_alt_chords(kb)                    # Alt+沒綁定的鍵：不離開自由輸入、不取消選單、也不當成選項鍵
        app = Application(
            layout=Layout(HSplit([options, free_row]), focused_element=options),
            key_bindings=kb,
            full_screen=False,
            input=self._pt_input, output=self._pt_output,
        )
        app.timeoutlen = ESC_TIMEOUT_S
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
    ) -> str:
        """讓使用者從選項清單挑一個值；TTY 用方向鍵選單，非 TTY 用文字編號／按鍵輸入。"""
        if not choices:
            raise ValueError("choices 不可為空")
        if self.eof:
            raise EOFError
        if self.screen is not None:
            return await self.screen.ask_choice(prompt, choices, default=default, allow_free_text=allow_free_text)

        if self.is_interactive_tty and self._started:
            try:
                return await self._run_tty(
                    lambda: self._tty_choice_sync(prompt, choices, default=default, allow_free_text=allow_free_text)
                )
            except EOFError:
                raise
            except Exception:  # noqa: BLE001
                pass  # 終端機不支援控制碼時退回文字選單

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
        """AskUser 的選單（在 executor 執行緒跑）：每個按鍵交給 QuestionForm.handle，畫面是 form.render()。
        Ctrl-D、Esc 只略過一題，Ctrl-C 全部略過；這裡不設定 self.eof，也不丟 EOFError。"""
        from prompt_toolkit.application import Application
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.keys import Keys
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Layout
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        install_vt_parser_guard()
        kb = KeyBindings()
        guard = self._active_guard
        page = Window(FormattedTextControl(form.render, show_cursor=False), wrap_lines=True)
        hidden = [hidden_field(field) for field in form.fields]     # 每題一個看不見的欄位視窗，只在輪到那題打字時拿焦點

        def sync(event) -> None:
            """游標在目前這題「自己輸入」那一列時，焦點交給那題的 Buffer（編輯鍵由它處理）；其他時候回到頁面。"""
            target = hidden[form.tab][0] if form.on_text_row and not form.done else page
            focus_window(event.app, target)

        def held(data: str) -> bool:
            """從輸入框手上借走終端機時：使用者還在打字，Enter 與可印字元先吞掉（見 InputGuard）。"""
            return guard is not None and not guard.accept(data)

        def dispatch(event, key: str) -> None:
            if (key == "enter" or len(key) == 1) and held("\r" if key == "enter" else key):
                return
            form.handle(key)
            if form.done:
                event.app.exit()
            else:
                sync(event)

        for name in ("up", "down", "left", "right", "tab", "s-tab", "enter", "escape", "c-d", "c-c"):
            kb.add(name)(lambda event, name=name: dispatch(event, name))

        @kb.add(Keys.BracketedPaste)
        def _paste(event):
            if not held(event.data):
                form.handle_text(event.data)
                sync(event)

        @kb.add("<any>")
        def _any(event):
            data = event.data
            if len(data) == 1:
                dispatch(event, data)
            elif data and data.isprintable() and not held(data):     # 輸入法一次送來的一段字
                form.handle_text(data)
                sync(event)

        # 刪字、詞跳轉、Home/End、Ctrl+U/K/W/Z 等：焦點在題目的 Buffer 時是它的內建綁定加共用綁定
        add_edit_bindings(kb, filter=Condition(lambda: form.on_text_row and not form.done))
        add_ignore_alt_chords(kb)                    # Alt+沒綁定的鍵：不略過這題，字也不會打到下一題
        app = Application(
            layout=Layout(HSplit([page, *(container for _, container in hidden)]),
                          focused_element=hidden[form.tab][0] if form.on_text_row else page),
            key_bindings=kb, full_screen=False, erase_when_done=True,
            input=self._pt_input, output=self._pt_output,
        )
        app.timeoutlen = ESC_TIMEOUT_S
        try:
            app.run()
        except KeyboardInterrupt:
            form.handle("c-c")
        return form.answers()

    async def ask_questions(self, questions: list[ev.Question], *, who: str = "penna") -> list[ev.QuestionAnswer]:
        """AskUser：向使用者問一組題目，每題回傳一個回答。使用者略過（留空、Esc、Ctrl-D）或輸入已經結束的題目標成略過；
        這裡的 Ctrl-D 只表示略過這一題，不會讓整個輸入層結束，也不丟 EOFError。"""
        if self.eof:
            return [skipped_answer(q) for q in questions]
        if self.screen is None and self.is_interactive_tty and self._started:
            form = QuestionForm(questions, who=who)
            try:
                return await self._run_tty(lambda: self._tty_form_sync(form))
            except Exception:  # noqa: BLE001
                pass  # 終端機不支援控制碼時退回一行一行問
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
        """開啟 Settings 頁（cli/panel.py）直到使用者關閉；沒有互動終端機時回傳 False，呼叫端改印靜態內容。"""
        if self.eof:
            return False
        if self.screen is not None:
            return await self.screen.open_panel(panel)
        if not (self.is_interactive_tty and self._started):
            return False
        on_set = panel.on_set
        panel.on_set = lambda key, value: self._call_on_loop(on_set, key, value)
        try:
            await self._run_tty(lambda: self._tty_panel_sync(panel))
        finally:
            panel.on_set = on_set
        return True

    def _call_on_loop(self, fn: Callable[..., Any], *args: Any, timeout: float = 30.0) -> Any:
        """在提示的 worker 執行緒上呼叫：fn 改的是 CLI 的狀態（設定、模型），丟回事件迴圈執行緒執行並等結果。"""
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
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        from .panel import add_panel_bindings

        install_vt_parser_guard()

        def render():
            size = app.output.get_size()
            return panel.render(size.columns - 1, min(PANEL_MAX_ROWS, max(8, size.rows - 2)))

        # 面板自己畫文字與游標；編輯中焦點交給持有 panel.field 的隱藏視窗，編輯鍵就是 Buffer 的內建綁定
        page = Window(FormattedTextControl(render, show_cursor=False))
        field_window, field_container = hidden_field(panel.field)
        kb = KeyBindings()
        add_panel_bindings(kb, lambda: panel, lambda event: event.app.exit(),
                           on_edit_change=lambda event, editing: focus_window(event.app, field_window if editing else page))
        app = Application(layout=Layout(HSplit([page, field_container]), focused_element=page),
                          key_bindings=kb, full_screen=False, erase_when_done=True)
        app.timeoutlen = ESC_TIMEOUT_S
        app.run()

    def _read_repl_line(self) -> str:
        """在 executor 執行緒讀主提示。Ctrl-C 是按鍵事件：交給 on_interrupt，這一行回傳空字串。
        在這裡（而不是等 await 的那一端）處理，因為提示還開著時，等它的 task 可能已被取消，例外會被丟掉。"""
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
        """一行排著的輸入要被執行了：排隊時沒寫進對話紀錄的（QuietLine）現在回顯，樣子和直接打的一樣。
        排隊時已經回顯過的行（啟動期間打的、沒有請求在跑時打的）原樣放行，不會回顯第二次。回傳一般的 str。"""
        if isinstance(line, QuietLine) and self.screen is not None:
            self.screen.echo_prompt(line)
        return str(line)

    def drain_steer(self) -> list[str]:
        """非阻塞取出已經打進來、還沒被讀走的輸入，當成這次請求的中途指示。

        給 `AgentScope.steer` 用，所以必須非阻塞，而且不能吞掉 EOF 記號（None）——
        原樣放回，主迴圈才會照常結束。
        斜線指令不注入模型（那是 CLI 要做的事），先收進 `_held`，等這次請求結束再執行。
        """
        out: list[str] = []
        eof_marker = False
        while True:
            try:
                line = self.prompts.get_nowait()
            except asyncio.QueueEmpty:
                break
            if line is None:
                eof_marker = True
                break
            quiet = isinstance(line, QuietLine)
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                self._held.append(QuietLine(line) if quiet else line)   # strip 會丟掉標記：等執行時才回顯的指令要保留
                continue
            out.append(line)
        if eof_marker:
            self.prompts.put_nowait(None)
        return out

    def take_held(self) -> list[str]:
        """取出跑到一半時打進來的斜線指令（這次請求結束後依序執行）。"""
        out, self._held = self._held, []
        self._waiting_changed()
        return out

    pop_held = take_held

    def waiting(self) -> tuple[list[str], list[str]]:
        """還在排隊的輸入，全螢幕的預覽畫的就是它：(下一輪注入模型的行, 請求結束後執行的斜線指令)，各依處理順序。
        已收進 _held 的指令比佇列裡的都早打，所以排在前面。"""
        lines: list[str] = []
        commands = list(self._held)
        for line in self.prompts.snapshot():
            line = line.strip()
            if _is_command(line):
                commands.append(line)
            elif line:
                lines.append(line)
        return lines, commands

    def take_back(self) -> str | None:
        """↑ 取回：預覽裡最後一則「待送」的行離開佇列，由呼叫端放回輸入框。斜線指令（已收進 _held 的，和還在佇列裡的）不取。"""
        line = self.prompts.pop_last(lambda line: bool(line.strip()) and not _is_command(line))
        return None if line is None else str(line)   # 回到輸入框的是一般文字：再送出時由 _submit 重新決定要不要回顯

    def _waiting_changed(self) -> None:
        if self.screen is not None:
            self.screen.app.invalidate()
