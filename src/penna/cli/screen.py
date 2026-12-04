"""全螢幕介面（penna 在終端機的預設；--no-tui 關閉）：上方對話紀錄可捲動，狀態列與輸入框固定在底部。

- 對話紀錄（Transcript）存「邏輯行」與它換行後的「列」。Rich Console 寫進來的 ANSI 文字先解析成
  prompt_toolkit 的樣式片段；換行與捲動自己算（全形字寬度用 get_cwidth），不靠游標位置。
- 捲動位置記成「離底部幾列」：0 表示跟著最新輸出；往上捲之後有新輸出，畫面停在原處。
- 輸入框一直可以打字：請求跑到一半送出的文字進 InputRouter 的佇列，成為中途指示。
- 詢問（ask_text / ask_choice）是輸入框的另一個狀態。開啟時先收起草稿；之後要先停手 guard_s 秒，
  Enter 與選項鍵才算數（每吞掉一個鍵就重新計時），避免正在打的字誤按到「允許」。
"""

from __future__ import annotations

import asyncio
import io
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from prompt_toolkit.application import Application
from prompt_toolkit.completion import DynamicCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, Never, is_searching
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (ConditionalContainer, DynamicContainer, Float, FloatContainer, HSplit, Layout, Window,
                                   WindowAlign)
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar, TextArea
from rich.console import Console
from rich.text import Text

from .input_layer import Choice, make_completer
from .keymap import (ESC_TIMEOUT_S, add_prompt_bindings, focus_window, hidden_field, install_vt_parser_guard,
                     strip_continuation)
from .panel import add_panel_bindings, split_lines
from .render import ACCENT

Fragments = list[tuple[str, str]]

_NO_FIELD = ConditionalContainer(Window(), filter=Never())      # Settings 頁沒開時，DynamicContainer 放這個空位

MAX_LINES = 5000
CHOICE_GUARD_S = 0.5
STATUS_TTL_S = 0.4
STATUS_IDLE_S = 5.0
WHEEL_ROWS = 3
HINT = "Enter 送出 · Esc Enter 換行 · PgUp/PgDn 捲動 · Shift+Tab 模式 · Ctrl-C 中斷 · Ctrl-D 離開"


def wrap_fragments(frags: Fragments, width: int) -> list[Fragments]:
    """把一個邏輯行切成寬度不超過 width 的列；全形字算 2 格，不會被切成兩半。空行回傳一個空列。"""
    width = max(1, width)
    if sum(len(t) for _, t in frags) <= width and all(t.isascii() for _, t in frags):
        return [list(frags)]
    rows: list[Fragments] = []
    row: Fragments = []
    used = 0
    for style, text in frags:
        start = 0
        for i, ch in enumerate(text):
            cw = get_cwidth(ch)
            if used + cw > width and used > 0:
                if i > start:
                    row.append((style, text[start:i]))
                rows.append(row)
                row, used, start = [], 0, i
            used += cw
        if start < len(text):
            row.append((style, text[start:]))
    rows.append(row)
    return rows


def ansi_fragments(text: str) -> Fragments:
    """ANSI 文字 → 合併相鄰同樣式的片段（ANSI() 會把每個字拆成一個片段）。"""
    out: Fragments = []
    for style, chunk, *_ in to_formatted_text(ANSI(text)):
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + chunk)
        else:
            out.append((style, chunk))
    return out


class Transcript:
    """對話紀錄：邏輯行（最後一行可能還在串流中）＋ 依目前寬度換行後的列 ＋ 捲動位置。"""

    def __init__(self, max_lines: int = MAX_LINES, width: int = 80, height: int = 24) -> None:
        self.max_lines = max_lines
        self.width = max(1, width)
        self.height = max(1, height)
        self.offset = 0                      # 離底部幾列；0 = 跟著最新輸出
        self.lines: list[Fragments] = [[]]
        self._rows: list[list[Fragments]] = [[[]]]
        self._row_total = 1

    def visible_rows(self) -> int:
        """可顯示的總列數。結尾的空行是「下一行還沒開始」，不算。"""
        return self._row_total - (0 if self.lines[-1] else 1)

    def max_offset(self) -> int:
        return max(0, self.visible_rows() - self.height)

    def write(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "")
        if not text:
            return
        first = len(self.lines) - 1
        before = self.visible_rows()
        for style, chunk in ansi_fragments(text):
            for i, part in enumerate(chunk.split("\n")):
                if i:
                    self.lines.append([])
                if not part:
                    continue
                line = self.lines[-1]
                if line and line[-1][0] == style:
                    line[-1] = (style, line[-1][1] + part)
                else:
                    line.append((style, part))
        self._rewrap(first)
        added = self.visible_rows() - before
        extra = len(self.lines) - 1 - self.max_lines   # 最後一行還開著，不算在上限內
        if extra > 0:
            self._row_total -= sum(len(r) for r in self._rows[:extra])
            del self.lines[:extra]
            del self._rows[:extra]
        if self.offset:
            self.offset = min(self.offset + max(0, added), self.max_offset())

    def _rewrap(self, start: int) -> None:
        for j in range(start, len(self.lines)):
            rows = wrap_fragments(self.lines[j], self.width)
            if j < len(self._rows):
                self._row_total += len(rows) - len(self._rows[j])
                self._rows[j] = rows
            else:
                self._rows.append(rows)
                self._row_total += len(rows)

    def resize(self, width: int, height: int) -> None:
        width, self.height = max(1, width), max(1, height)
        if width != self.width:
            self.width = width
            self._rows, self._row_total = [], 0
            self._rewrap(0)
        self.offset = min(self.offset, self.max_offset())

    def scroll(self, rows: int) -> None:
        """正數往上捲（看較舊的輸出），負數往下。"""
        self.offset = max(0, min(self.offset + rows, self.max_offset()))

    def view(self) -> list[Fragments]:
        """目前視窗要畫的列（最多 height 列）。"""
        need = self.height + self.offset
        last = len(self.lines) - (1 if self.lines[-1] else 2)
        chunks: list[list[Fragments]] = []
        got = 0
        for j in range(last, -1, -1):
            chunks.append(self._rows[j])
            got += len(self._rows[j])
            if got >= need:
                break
        rows = [r for chunk in reversed(chunks) for r in chunk]
        end = len(rows) - self.offset
        return rows[max(0, end - self.height):end]

    def logical_lines(self) -> list[Fragments]:
        return self.lines if self.lines[-1] else self.lines[:-1]


class TranscriptSink:
    """給 Rich Console 與 sys.stdout／sys.stderr 用的檔案物件：寫進來的文字進對話紀錄。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def write(self, text: str) -> int:
        self.screen.write(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")

    def writable(self) -> bool:
        return True


class _OutputControl(UIControl):
    """對話紀錄區：自己決定要畫哪幾列；滑鼠滾輪捲動。"""

    def __init__(self, screen: FullScreen) -> None:
        self.screen = screen

    def create_content(self, width: int, height: int) -> UIContent:
        panel = self.screen.panel
        if panel is not None:   # Settings 頁開著時佔用整個對話紀錄區
            rows = split_lines(panel.render(width - 1, height))
            return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)))
        self.screen.resize(width, height)
        rows = self.screen.transcript.view()
        return UIContent(get_line=lambda i: rows[i] if i < len(rows) else [], line_count=max(1, len(rows)))

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.screen.scroll(WHEEL_ROWS)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.screen.scroll(-WHEEL_ROWS)
            return None
        return NotImplemented


@dataclass
class _Question:
    """輸入框正在回答的問題。choices 為空表示自由文字。"""

    prompt: str
    choices: list[Choice] = field(default_factory=list)
    index: int = 0
    allow_free_text: bool = False
    free_mode: bool = False
    default: str = ""
    quiet_since: float = 0.0             # 上一次按鍵（或開啟）的時間；停手滿 guard_s 才接受選擇
    future: asyncio.Future | None = None


class FullScreen:
    """全螢幕應用程式。由 InputRouter.attach_screen 接上 on_submit／on_interrupt／on_cycle_mode。"""

    def __init__(self, *, commands: list[tuple[str, str]] | None = None, workdir: Path | None = None,
                 history: Any = None, input: Any = None, output: Any = None, mouse: bool = True,
                 guard_s: float = CHOICE_GUARD_S, clock: Callable[[], float] = time.monotonic) -> None:
        install_vt_parser_guard()
        if output is None:
            from prompt_toolkit.output import create_output
            output = create_output(stdout=sys.stdout)
        self.output = output
        size = output.get_size()
        self.transcript = Transcript(width=size.columns, height=size.rows)
        self.sink = TranscriptSink(self)
        self.console = Console(file=self.sink, force_terminal=True, color_system="truecolor", legacy_windows=False,
                               highlight=False, width=size.columns, height=size.rows)
        self._status_console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor",
                                       legacy_windows=False, highlight=False, width=size.columns)
        self.status_fn: Callable[[], Text | None] | None = None
        self.on_submit: Callable[[str | None], None] | None = None
        self.on_interrupt: Callable[[], bool] | None = None
        self.on_cycle_mode: Callable[[], str] | None = None
        # 現在送出的這一行算不算「主提示送出」。請求執行中打的是中途插話，不進輸入歷史（amain 接上「沒有請求在跑」）
        self.records_history: Callable[[], bool] = lambda: True
        self.guard_s = guard_s
        self.clock = clock
        self.question: _Question | None = None
        self.panel: Any = None                       # 開著的 Settings 頁（cli/panel.py）；開著時取代對話紀錄區
        self._panel_done: asyncio.Future | None = None
        self.notice = ""
        self.closed = False
        self._exit_requested = False
        self._ask_lock = asyncio.Lock()
        self._writes = 0
        self._status_cache: tuple[float, int, Fragments] = (-1e9, -1, [])
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

        completer = make_completer(list(commands or []), Path(workdir) if workdir else Path.cwd())
        search = SearchToolbar(text_if_not_searching="")
        self.input_area = TextArea(
            multiline=True, wrap_lines=True, prompt=self._prompt_fragments, history=history, search_field=search,
            completer=DynamicCompleter(lambda: completer if self.question is None else None),
            complete_while_typing=Condition(lambda: self.question is None),
            height=Dimension(min=1, max=10), dont_extend_height=True,
        )   # 選單中不設唯讀：唯讀緩衝區上 emacs 的 n／N／／／? 綁定會蓋過選項熱鍵（[n] 拒絕會失效）
        self._output_window = Window(_OutputControl(self))
        self._panel_field: tuple[Window, Any] | None = None   # 編輯 Settings 欄位時持有焦點的隱藏視窗（open_panel 才建）
        body = HSplit([
            self._output_window,
            DynamicContainer(lambda: self._panel_field[1] if self._panel_field is not None else _NO_FIELD),
            Window(FormattedTextControl(self._rule_fragments), height=1, char="─", style="fg:#4b5563",
                   align=WindowAlign.RIGHT),
            ConditionalContainer(Window(FormattedTextControl(self._choice_fragments), dont_extend_height=True,
                                        wrap_lines=True),
                                 filter=Condition(lambda: self.question is not None and bool(self.question.choices))),
            self.input_area,
            search,
            Window(FormattedTextControl(self._status_fragments), height=1),
        ])
        root = FloatContainer(body, floats=[Float(xcursor=True, ycursor=True,
                                                  content=CompletionsMenu(max_height=8, scroll_offset=1))])
        self.app = Application(layout=Layout(root, focused_element=self.input_area), key_bindings=self._bindings(),
                               full_screen=True, mouse_support=mouse, input=input, output=output,
                               refresh_interval=0.5)

    # ---- 輸出 ----

    def write(self, text: str) -> None:
        """寫進對話紀錄。其他執行緒寫的轉回事件迴圈執行緒，避免和畫面繪製同時改資料。"""
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.write, text)
            except RuntimeError:
                pass
            return
        self.transcript.write(text)
        self._writes += 1
        self.app.invalidate()

    def resize(self, width: int, height: int) -> None:
        if width != self.transcript.width:
            self.console.width = width
            self._status_console.width = width
            self._status_cache = (-1e9, -1, [])
        self.transcript.resize(width, height)

    def scroll(self, rows: int) -> None:
        self.transcript.scroll(rows)
        self.app.invalidate()

    def _rich_fragments(self, text: Text) -> Fragments:
        with self._status_console.capture() as cap:
            self._status_console.print(text, end="", soft_wrap=True)
        return ansi_fragments(cap.get())

    # ---- 畫面各區塊 ----

    def _picking(self) -> bool:
        q = self.question
        return q is not None and bool(q.choices) and not q.free_mode

    def _prompt_fragments(self) -> Fragments:
        q = self.question
        if q is None:
            return [(f"bold fg:{ACCENT}", "> ")]
        if q.choices:
            return [("fg:#888888", "選擇 › ")] if not q.free_mode else [("bold", "輸入：")]
        frags = [("bold", q.prompt.strip() + " ")]
        if q.default:
            frags.append(("fg:#888888", f"[{q.default}] "))
        return frags

    def _rule_fragments(self) -> Fragments:
        if self.transcript.offset:
            return [("fg:#e5c07b", f" ↑ 往上捲了 {self.transcript.offset} 列 · PgDn 回到底部 ")]
        if self.notice:
            return [("fg:#9ca3af", f" {self.notice} ")]
        return [("fg:#6b7280", f" {HINT} ")]

    def _choice_fragments(self) -> Fragments:
        q = self.question
        if q is None:
            return []
        out: Fragments = [("bold", q.prompt.strip() + "\n")]
        for i, ch in enumerate(q.choices):
            on = i == q.index and not q.free_mode
            desc = f" — {ch.description}" if ch.description else ""
            out.append(("reverse" if on else "", f"{'❯ ' if on else '  '}[{ch.key}] {ch.label}{desc}\n"))
        if q.free_mode:
            hint = "輸入內容後按 Enter · Esc 回到選單"
        else:
            hint = "↑/↓ 移動 · Enter 確認 · 直接按選項鍵" + (" · : 自由輸入" if q.allow_free_text else "") + " · Esc 取消"
        out.append(("fg:#888888", hint))
        return out

    def _status_fragments(self) -> Fragments:
        if self.status_fn is None:
            return []
        # 狀態列要估上下文大小（會走過整段對話）：有新輸出時最多每 STATUS_TTL_S 算一次，閒置時每 STATUS_IDLE_S 一次
        now = time.monotonic()
        at, seen, frags = self._status_cache
        age = now - at
        if age < STATUS_TTL_S or (seen == self._writes and age < STATUS_IDLE_S):
            return frags
        try:
            text = self.status_fn()
        except (RuntimeError, ValueError, TypeError, OSError):
            text = None
        frags = self._rich_fragments(text) if text is not None else []
        self._status_cache = (now, self._writes, frags)
        return frags

    # ---- 按鍵 ----

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        picking = Condition(self._picking)
        asking = Condition(lambda: self.question is not None)
        paneling = Condition(lambda: self.panel is not None)
        editing = ~picking & ~paneling & ~is_searching   # Ctrl-R 搜尋中的 Enter／Ctrl-C 交給 prompt_toolkit 內建的搜尋綁定

        @kb.add("enter", filter=editing)
        def _enter(event):
            self._submit()

        def _cycle(event):
            if self.on_cycle_mode is not None:
                self.notice = self.on_cycle_mode()
                self._status_cache = (-1e9, -1, [])

        add_prompt_bindings(kb, on_cycle_mode=_cycle, filter=editing)   # 換行、復原、刪詞、Shift+Tab：和主提示同一份（cli/keymap.py）

        @kb.add("pageup")
        def _page_up(event):
            self.scroll(self.transcript.height - 1)

        @kb.add("pagedown")
        def _page_down(event):
            self.scroll(-(self.transcript.height - 1))

        @kb.add("c-c", filter=~is_searching)
        def _ctrl_c(event):
            buf = self.input_area.buffer
            if self.question is not None:
                self._fail_question()
            elif self.on_interrupt is not None and self.on_interrupt():
                self.notice = "已中斷這次請求"
            elif buf.text:
                buf.reset()
            else:
                self.notice = "按 Ctrl-D 離開"

        @kb.add("c-d")
        def _ctrl_d(event):
            buf = self.input_area.buffer
            if self.question is not None:
                self._fail_question()
            elif buf.text:
                buf.delete(1)
            elif self.on_submit is not None:
                self.on_submit(None)

        @kb.add("up", filter=picking)
        def _up(event):
            q = self.question
            q.index = (q.index - 1) % len(q.choices)

        @kb.add("down", filter=picking)
        def _down(event):
            q = self.question
            q.index = (q.index + 1) % len(q.choices)

        @kb.add("enter", filter=picking)
        def _pick_enter(event):
            if self._settled():
                self._pick(self.question.index)

        @kb.add("escape", filter=asking)
        def _escape(event):
            q = self.question
            if q.free_mode:
                q.free_mode = False
                self.input_area.buffer.reset()
            else:
                self._fail_question()

        @kb.add("<any>", filter=picking)
        def _hotkey(event):
            ch = event.data
            q = self.question
            if not ch or len(ch) != 1 or ord(ch) < 32 or not self._settled():
                return
            if q.allow_free_text and ch == ":":
                q.free_mode = True
                return
            for i, c in enumerate(q.choices):
                if c.key.lower() == ch.lower():
                    self._pick(i)
                    return
            if ch.isdigit() and 1 <= int(ch) <= len(q.choices):
                self._pick(int(ch) - 1)

        # 最後加：同一個鍵後加的優先，Settings 頁開著時方向鍵、Enter、Esc、Ctrl-C 都歸它
        add_panel_bindings(kb, lambda: self.panel, lambda event: self._close_panel(), filter=paneling,
                           on_edit_change=lambda event, editing: self._focus_panel(editing))
        return kb

    def _focus_panel(self, editing: bool) -> None:
        """Settings 頁開著時，焦點不在輸入框（打的字不會落進後面的草稿）；編輯欄位時交給欄位的隱藏視窗。"""
        if self._panel_field is not None:
            focus_window(self.app, self._panel_field[0] if editing else self._output_window)

    def _settled(self) -> bool:
        """詢問開啟後要先停手 guard_s 秒，按鍵才算數；太快的鍵被吞掉，並且重新計時。"""
        q = self.question
        if q is None:
            return True
        now = self.clock()
        if now - q.quiet_since < self.guard_s:
            q.quiet_since = now
            return False
        return True

    def _submit(self) -> None:
        buf = self.input_area.buffer
        text = buf.text
        if self.question is not None:
            if self._settled():
                self._answer(text.strip() if self.question.choices else text, text.strip())
            return
        continued = strip_continuation(text)   # 行尾反斜線：換行繼續打（與一般互動模式相同）
        if continued is not None:
            buf.document = Document(continued + "\n")
            return
        blank = not text.strip()
        record = getattr(buf.history, "record", None)   # PennaHistory：只記主提示送出的行（Buffer 自己的 append 它不理）
        if record is not None and not blank and self.records_history():
            record(text)
        buf.reset(append_to_history=not blank)
        # reset 會清空可搜尋的歷史，prompt_toolkit 要等下次重繪才重新載入；
        # 送出後馬上按 Ctrl-R（或貼上一串按鍵）時會搜不到剛剛那一行，所以現在就開始載入
        buf.load_history_if_not_yet_loaded()
        if blank:
            return
        self.notice = ""
        self.transcript.offset = 0
        echo = Text("\n")
        echo.append("> ", style=f"bold {ACCENT}")
        echo.append(text)
        self.console.print(echo, soft_wrap=True)
        if self.on_submit is not None:
            self.on_submit(text)

    def _pick(self, index: int) -> None:
        ch = self.question.choices[index]
        self._answer(ch.resolved_value(), f"[{ch.key}] {ch.label}")

    def _answer(self, value: str, shown: str) -> None:
        q, self.question = self.question, None
        self.console.print(Text(f"  {q.prompt.strip()} {shown}", style="dim"), soft_wrap=True)
        if q.future is not None and not q.future.done():
            q.future.set_result(value)

    def _fail_question(self) -> None:
        q, self.question = self.question, None
        if q is not None and q.future is not None and not q.future.done():
            q.future.set_exception(EOFError())

    # ---- 詢問 ----

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        return await self._ask(_Question(prompt=prompt, default=default))

    async def ask_choice(self, prompt: str, choices: list[Choice], *, default: str | None = None,
                         allow_free_text: bool = False) -> str:
        index = 0
        if default is not None:
            low = default.lower()
            index = next((i for i, ch in enumerate(choices)
                          if ch.key.lower() == low or (ch.value is not None and ch.value.lower() == low)), 0)
        return await self._ask(_Question(prompt=prompt, choices=list(choices), index=index,
                                         allow_free_text=allow_free_text))

    async def _ask(self, q: _Question) -> str:
        async with self._ask_lock:
            if self.closed:
                raise EOFError
            buf = self.input_area.buffer
            draft = buf.document
            buf.set_document(Document(), bypass_readonly=True)
            q.future = asyncio.get_running_loop().create_future()
            q.quiet_since = self.clock()
            self.question = q
            self.app.invalidate()
            try:
                return await q.future
            finally:
                if self.question is q:
                    self.question = None
                buf.set_document(draft, bypass_readonly=True)
                self.app.invalidate()

    # ---- Settings 頁 ----

    async def open_panel(self, panel: Any) -> bool:
        """在畫面上開啟 Settings 頁直到使用者關閉（和詢問共用鎖，兩者不會同時出現）。"""
        async with self._ask_lock:
            if self.closed:
                return False
            self._panel_done = asyncio.get_running_loop().create_future()
            self.panel = panel
            self._panel_field = hidden_field(panel.field)
            timeoutlen, self.app.timeoutlen = self.app.timeoutlen, ESC_TIMEOUT_S    # 單獨的 Esc 不要等太久
            self._focus_panel(False)
            self.app.invalidate()
            try:
                await self._panel_done
            finally:
                self.panel = None
                self._panel_done = None
                focus_window(self.app, self.input_area.window)
                self._panel_field = None
                self.app.timeoutlen = timeoutlen
                self.app.invalidate()
        return True

    def _close_panel(self) -> None:
        if self._panel_done is not None and not self._panel_done.done():
            self._panel_done.set_result(None)

    # ---- 生命週期 ----

    async def run(self) -> None:
        """跑到 close() 或終端機出錯為止。結束時：還原 stdout／stderr、通知輸入端 EOF、把對話紀錄印回主畫面。"""
        self._loop = asyncio.get_running_loop()
        self._thread_id = threading.get_ident()
        saved = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = self.sink

        def pre_run() -> None:
            if self._exit_requested:
                self.app.exit()

        try:
            await self.app.run_async(pre_run=pre_run, handle_sigint=False, set_exception_handler=False)
        finally:
            sys.stdout, sys.stderr = saved
            self.closed = True
            self._fail_question()
            self._close_panel()
            if self.on_submit is not None:
                self.on_submit(None)
            self.replay()

    def close(self) -> None:
        self._exit_requested = True
        if self.app.is_running and not self.app.future.done():
            self.app.exit()

    def replay(self) -> None:
        """離開全螢幕後把對話紀錄印回主畫面，終端機的捲動紀錄裡還看得到這次對話。"""
        frags: Fragments = []
        for line in self.transcript.logical_lines():
            frags.extend(line)
            frags.append(("", "\n"))
        if frags:
            print_formatted_text(FormattedText(frags), end="", output=self.output)
