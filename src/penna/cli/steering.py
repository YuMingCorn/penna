"""請求執行中的輸入框：使用者可以一邊等一邊打字，打的字在模型的下一輪成為中途指示（<user-steering>）。

為什麼需要它：TTY + prompt_toolkit 的預設模式裡，輸入是「拉」的——只有 InputRouter.next_prompt() 才會開一次
PromptSession，而主迴圈在 run_prompt 裡等請求，所以請求執行中沒有人在讀 stdin，drain_steer() 永遠是空的；
打的字留在終端機緩衝區，等到下一個提示（可能是權限確認選單）才被讀走，Enter 或 y 就這樣誤答了確認。
（非 TTY 有常駐的 reader 執行緒、--tui 有全螢幕輸入框，只有這條路徑沒有常駐的讀者。）

做法（全部在主事件迴圈上，和 --tui 一樣不另開執行緒）：
- steering() 範圍內，一個背景 task 反覆開一行 PromptSession（prompt_async）。Enter 把整行放進 InputRouter 的
  prompts 佇列（drain_steer 讀的那一個）；Ctrl-C 呼叫 on_interrupt；Ctrl-D 不結束 penna。
- 範圍內 sys.stdout / sys.stderr 換成 AboveInputWriter：只寫完整的行，並用 run_in_terminal 寫在輸入框上方。
- 確認選單、AskUser 表單等要用終端機的人（InputRouter._run_tty）先「借走」終端機：輸入框收起並記住草稿，
  借走的人用完輸入框才帶著草稿回來；借走期間按的鍵由 InputGuard 擋住，不會誤答。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from rich.text import Text

from .keymap import add_prompt_bindings, install_vt_parser_guard
from .render import can_print, safe

if TYPE_CHECKING:
    from .input_layer import InputRouter

GUARD_S = 0.5        # 借走終端機的對話框開啟後，要先停手這麼久，按鍵才算數
EMIT_GAP_S = 0.05    # 輸入框上方連續輸出時，把短時間內的幾行合成一次重畫
POLL_S = 0.05        # 輸入框等對話框結束的輪詢間隔
PREVIEW_CHARS = 80
HINT = "請求執行中 · Enter 排入下一輪 · Ctrl-C 中斷"
CTRL_D_HINT = "請求還在執行，Ctrl-D 不會結束 penna（Ctrl-C 可中斷這次請求）"

_YIELD = "\x00yield"        # app.exit 的結果：輸入框被借走或請求結束，草稿留著
_INTERRUPT = "\x00interrupt"  # Ctrl-C


class InputGuard:
    """防誤觸：使用者正在打字時對話框跳出來，他還在打的字與 Enter 不能當成回答。

    對話框開啟（arm）後要先停手 guard_s 秒，Enter 與可印字元才算數；太快的鍵被吞掉，並且重新計時。
    吞掉的可印字元由 swallowed 留給輸入框草稿（那些字本來是打給輸入框的）；Enter 等控制鍵直接丟掉。
    --tui 的詢問用同一套規則（cli/screen.py 的 _settled）。"""

    def __init__(self, guard_s: float = GUARD_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.guard_s = guard_s
        self.clock = clock
        self.quiet_since = clock()
        self.swallowed: list[str] = []

    def arm(self) -> None:
        """對話框真正開始的時間：從這一刻起算停手時間。"""
        self.quiet_since = self.clock()

    def accept(self, data: str = "") -> bool:
        """這個鍵可以交給對話框嗎？False 表示太快，已吞掉並重新計時。"""
        now = self.clock()
        if now - self.quiet_since >= self.guard_s:
            return True
        self.quiet_since = now
        if data and data.isprintable():
            self.swallowed.append(data)
        return False


class AboveInputWriter:
    """steering 期間代替 sys.stdout / sys.stderr 的檔案物件。

    - 只寫「完整的行」：串流到一半的字（Renderer 用 end="" 一小段一小段印）先留在緩衝區，等收到換行才寫；
      半行文字夾在輸入框旁邊，會被輸入框的重畫蓋掉或疊在一起。範圍結束時 close() 把尾巴補上。
    - 單一消費者（事件迴圈上的 task）依序寫出，輸入框在畫面上時用 run_in_terminal 寫在它上方，否則直接寫。
      drain() 等到目前收到的完整行都寫完，確認選單等要接手終端機的人先呼叫它，兩邊的畫面不會交錯。
    - 任何執行緒都可以呼叫 write()。"""

    def __init__(self, loop: asyncio.AbstractEventLoop, emit: Callable[[str], None], real: Any,
                 *, gap_s: float = EMIT_GAP_S) -> None:
        self._loop = loop
        self._emit_text = emit
        self._real = real
        self._gap = gap_s
        self._lock = threading.Lock()
        self._partial = ""
        self._ready: list[str] = []
        self._pump: asyncio.Task | None = None
        self._flushing = False
        self._hurry = asyncio.Event()
        self._closed = False

    # ---- 檔案物件介面 ----

    def write(self, data: str) -> int:
        if self._closed:
            return self._real.write(data)
        if not data:
            return 0
        with self._lock:
            self._partial += data
            head, sep, tail = self._partial.rpartition("\n")
            if sep:
                self._ready.append(head + "\n")
                self._partial = tail
        if sep:
            try:
                self._loop.call_soon_threadsafe(self._kick)
            except RuntimeError:     # 迴圈已關閉：沒人會來寫了，直接寫
                self._emit_text(self._take())
        return len(data)

    def flush(self) -> None:
        """不寫半行：Rich 每次 print 之後都會 flush，照做的話串流的半行文字就會夾在輸入框旁邊。"""

    def isatty(self) -> bool:
        isatty = getattr(self._real, "isatty", None)
        return bool(isatty()) if callable(isatty) else False

    def writable(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:   # encoding、errors、fileno、buffer 等一律用原本的 stdout 的
        return getattr(self._real, name)

    # ---- 寫出 ----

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
            if self._gap and not self._flushing:     # 短時間內連續來的幾行合成一次重畫；drain() 會叫醒它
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
        except Exception:  # noqa: BLE001
            if not wrote:            # 輸入框上方寫不進去：寧可直接寫，也不丟字
                write_it()

    async def drain(self) -> None:
        """等到目前收到的完整行都寫完。"""
        self._flushing = True
        self._hurry.set()
        try:
            await asyncio.sleep(0)    # 讓其他執行緒排進來的 _kick 先跑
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
        """寫完剩下的完整行，再把沒收到換行的尾巴補上；之後的 write() 直接交給原本的 stdout。"""
        try:
            await self.drain()
        finally:
            self._closed = True
            with self._lock:
                tail, self._partial = self._partial, ""
            if tail:
                self._emit_text(tail)


class SteerInput:
    """請求執行中的輸入框（見模組說明）。InputRouter 持有一個，對外是 steering() 與 suspended()。"""

    def __init__(self, router: InputRouter, *, guard_s: float = GUARD_S,
                 clock: Callable[[], float] = time.monotonic, gap_s: float = EMIT_GAP_S) -> None:
        self.router = router
        self.guard_s = guard_s
        self.clock = clock
        self.gap_s = gap_s
        self.direct: Callable[[str], None] = self._write_terminal   # 測試可以換掉
        self.hint = ""                       # 輸入框底下的提示（Ctrl-D、Shift+Tab 的回應）
        self.active = False                  # steering() 範圍開著
        self._draft_text = ""                # 收起來（或請求結束時留下）的草稿與游標位置
        self._draft_cursor = 0
        self._owners = 0                     # 借走（或排隊要借）終端機的對話框數
        self._app: Any = None                # 輸入框在畫面上時的 Application
        self._session: Any = None
        self._idle: asyncio.Event | None = None   # 輸入框不在畫面上時為 set
        self._yield_flag = False
        self._task: asyncio.Task | None = None
        self._writer: AboveInputWriter | None = None
        self._out: Any = None
        self._status: Text | None = None     # Renderer 最後一次送來的狀態列（畫在輸入框底下的工具列）
        self._status_console: Any = None

    # ---- 狀態（給測試與提示列看） ----

    def take_status(self, bar: Text) -> bool:
        """Renderer.print_status 的出口：範圍開著時狀態列改畫在輸入框底下的工具列，回傳 True（Renderer 就不印）。
        狀態列是不換行、原地覆寫的一行，寫進輸出流會被 AboveInputWriter 當成「還沒寫完的半行」一直扣著。"""
        if not self.active:
            return False
        self._status = bar
        app = self._app
        if app is not None:
            app.invalidate()
        return True

    @property
    def live(self) -> bool:
        """輸入框現在在畫面上。"""
        return self._app is not None

    @property
    def draft_text(self) -> str:
        if self._app is not None and self._session is not None:
            return str(self._session.default_buffer.text)
        return self._draft_text

    def keep_draft(self, text: str) -> None:
        """別處收起來的半行字（例如被信件關掉的主提示）：輸入框下次開起來時接著用。"""
        self._draft_text, self._draft_cursor = text, len(text)

    def take_carry(self) -> str:
        """請求結束時還沒送出的草稿：交給下一個主提示當預設文字（只帶一次）。"""
        text, self._draft_text, self._draft_cursor = self._draft_text, "", 0
        return text

    # ---- 範圍：請求執行期間 ----

    def _usable(self) -> bool:
        r = self.router
        if r.screen is not None or not (r.is_interactive_tty and r._started) or r._loop is None:
            return False
        if r._pt_output is not None:     # 測試給了輸出：照用
            return True
        if not sys.stdout.isatty():
            return False
        from prompt_toolkit.utils import is_dumb_terminal
        return not is_dumb_terminal()

    @asynccontextmanager
    async def scope(self) -> AsyncIterator[None]:
        """請求執行期間讓輸入框保持開著。不能用（非 TTY、全螢幕、終端機不支援）時什麼都不做。"""
        if self.active or not self._usable():
            yield
            return
        r = self.router
        try:
            self._session = self._session or self._build_session()
            from prompt_toolkit.application import get_app_session
            self._out = r._pt_output or get_app_session().output   # 要在換掉 sys.stdout 之前取得
        except Exception as exc:  # noqa: BLE001  終端機開不起輸入框：維持以前的行為
            self._say(f"· 請求執行中無法保留輸入框：{exc}")
            yield
            return
        loop = asyncio.get_running_loop()
        self._idle = asyncio.Event()
        self._idle.set()
        self.hint = ""
        saved_out, saved_err = sys.stdout, sys.stderr
        saved_legacy = getattr(r.console, "legacy_windows", None)
        writer = self._writer = AboveInputWriter(loop, lambda text: self.direct(text), saved_out, gap_s=self.gap_s)
        sys.stdout = sys.stderr = writer
        if saved_legacy:                          # 舊版 Windows 主控台 Rich 會繞過 stdout 直接呼叫 API，攔不到
            r.console.legacy_windows = False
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
                    if saved_legacy:
                        r.console.legacy_windows = saved_legacy
                    self._writer = None
                    left = 0 if r.eof else r.prompts.qsize()
                    if left:
                        self._say(f"· 有 {left} 則排入的輸入沒趕上這次請求，接著依序處理")
                    if self._status is not None and r.on_status_flush is not None:
                        r.on_status_flush()    # 工具列收起來了：把最後一版狀態列照舊印在輸出裡
                    self._status = None

    # ---- 借走終端機：確認選單、AskUser 表單 ----

    @asynccontextmanager
    async def suspended(self) -> AsyncIterator[InputGuard | None]:
        """要用終端機的對話框進場前呼叫：輸入框收起（草稿記下來），對話框用完才讓它回來。
        回傳防誤觸的 InputGuard；輸入框沒開時什麼都不做，回傳 None。"""
        if not self.active:
            yield None
            return
        self._owners += 1
        guard = InputGuard(self.guard_s, self.clock)
        had_draft = False
        try:
            if self.live:
                if self._writer is not None:
                    await self._writer.drain()      # 對話框前面印的幾行（工具名稱、參數）先畫完
                self._leave()
            assert self._idle is not None
            await self._idle.wait()
            had_draft = bool(self._draft_text)
            yield guard
        finally:
            if guard.swallowed and had_draft:     # 草稿是打到一半的：吞掉的字是同一句話的後半。空行上的鍵不是打給輸入框的，丟掉
                self._append("".join(guard.swallowed))
            self._owners -= 1

    # ---- 輸入框本體 ----

    def _prompt_locked(self) -> bool:
        lock = self.router.prompt_lock
        return lock is not None and lock.locked()

    async def _run(self) -> None:
        r = self.router
        try:
            while self.active:
                if self._owners or self._prompt_locked():     # 有人在問：等整個確認／提問結束，不只是一個選單
                    await asyncio.sleep(POLL_S)
                    continue
                kind, value = await self._read_one()
                if kind == "line":
                    self._submit(value)
                elif kind == "interrupt":
                    self._interrupt()
                elif kind == "eof":
                    r._deliver(None)       # 輸入結束（終端機關了）：和一般提示的 Ctrl-D 一樣
                    return
                elif kind == "error":
                    self._say(f"· 請求執行中的輸入框已關閉：{value}")
                    return
        except Exception as exc:  # noqa: BLE001
            self._say(f"· 請求執行中的輸入框已關閉：{exc}")

    async def _read_one(self) -> tuple[str, Any]:
        """讀一次輸入框。回傳 ("line", 文字) / ("yield", None) / ("interrupt", None) / ("eof", None) / ("error", 例外)。"""
        from prompt_toolkit.document import Document

        session = self._session
        assert self._idle is not None
        self._idle.clear()
        self._yield_flag = False
        self._app = session.app
        try:
            result = await session.prompt_async(
                self._message(), default=Document(self._draft_text, self._draft_cursor),
                pre_run=self._pre_run, handle_sigint=False, set_exception_handler=False)
        except EOFError:
            return "eof", None
        except Exception as exc:  # noqa: BLE001
            return "error", exc
        finally:
            self._app = None
            doc = session.default_buffer.document
            self._draft_text, self._draft_cursor = doc.text, doc.cursor_position
            self._idle.set()
        if result == _YIELD:
            self._fold_typeahead(session)
            return "yield", None
        if result == _INTERRUPT:
            return "interrupt", None
        self._draft_text, self._draft_cursor = "", 0
        return "line", result

    def _pre_run(self) -> None:
        if self._yield_flag and self._app is not None:
            self._app.exit(result=_YIELD)

    def _leave(self) -> None:
        """請輸入框收起（草稿由 _read_one 記下）。輸入框還沒開起來時，pre_run 會馬上讓它結束。"""
        self._yield_flag = True
        app = self._app
        if app is not None and app.future is not None and not app.future.done():
            app.exit(result=_YIELD)

    def _append(self, text: str) -> None:
        self._draft_text += text
        self._draft_cursor = len(self._draft_text)

    def _fold_typeahead(self, session: Any) -> None:
        """輸入框收起時，prompt_toolkit 會把還沒處理的鍵存成 typeahead，下一個應用程式一開就先吃掉。
        可印字元還給草稿（那是打給輸入框的），其餘丟掉，不讓確認選單吃到。"""
        from prompt_toolkit.input.typeahead import get_typeahead

        try:
            pending = get_typeahead(session.app.input)
        except Exception:  # noqa: BLE001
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
        r._deliver(line)       # 和非 TTY、全螢幕同一條路：drain_steer 讀這個佇列
        preview = " ".join(stripped.split())
        if len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS - 1] + "…"
        mark = "↳" if can_print(r.console, "↳") else "->"
        what = "已排入指令（請求結束後執行）" if stripped.startswith("/") else "已排入"
        self._say(f"{mark} {what}：{preview}")

    def _say(self, text: str) -> None:
        """印一行淡色提示。有 Renderer 就交給它（它會先收掉串流到一半的字與狀態列）。"""
        r = self.router
        if r.on_notice is not None:
            r.on_notice(safe(r.console, text))
        else:
            r.console.print(Text(safe(r.console, text), style="dim"), soft_wrap=True)

    def _interrupt(self) -> None:
        hook = self.router.on_interrupt
        if hook is not None:
            hook()

    # ---- prompt_toolkit 的設定 ----

    def _message(self) -> Any:
        mark = "↳" if can_print(self.router.console, "↳") else "->"
        return [("fg:ansicyan", f"{mark} ")]

    def _toolbar(self) -> Any:
        """輸入框底下：第一行是狀態列（有的話），第二行是操作提示。"""
        from prompt_toolkit.formatted_text import ANSI, to_formatted_text

        hint = [("fg:#888888", self.hint or HINT)]
        if self._status is None:
            return hint
        if self._status_console is None:
            import io

            from rich.console import Console
            r = self.router
            self._status_console = Console(file=io.StringIO(), force_terminal=True, highlight=False,
                                           color_system=r.console.color_system or "standard", legacy_windows=False)
        console = self._status_console
        console.width = max(self.router.console.width - 1, 20)     # 剛好滿一列會讓終端機多捲一行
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
        return text.startswith("/") or word.startswith("@")

    def _build_session(self) -> Any:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.styles import Style

        from .input_layer import make_completer

        install_vt_parser_guard()
        r = self.router
        history = getattr(r._tty_session, "history", None) or InMemoryHistory()
        session = PromptSession(
            history=history,
            completer=make_completer(list(r._commands), r.workdir),
            complete_while_typing=Condition(self._wants_completion),
            key_bindings=self._key_bindings(),
            bottom_toolbar=self._toolbar,
            style=Style.from_dict({"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}),
            erase_when_done=True,     # 送出的字由「已排入」那一行代表，收起的草稿不留在畫面上
            input=r._pt_input,
            output=r._pt_output,
        )
        session.default_buffer.on_text_changed += lambda _buffer: setattr(self, "hint", "")   # 一打字就回到預設提示
        return session

    def _key_bindings(self) -> Any:
        from prompt_toolkit.application import get_app
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings

        kb = KeyBindings()
        blank = Condition(lambda: not get_app().current_buffer.text.strip())

        def _cycle_mode(event):
            hook = self.router.on_cycle_mode
            if hook is not None:
                self.hint = str(hook() or "")
                event.app.invalidate()

        add_prompt_bindings(kb, on_cycle_mode=_cycle_mode)      # 換行、復原、刪詞、Shift+Tab：和主提示同一份（cli/keymap.py）

        @kb.add("enter", filter=blank)
        def _empty_enter(event):
            """空行按 Enter：什麼都不送，輸入框也不必收起再開。"""

        @kb.add("c-c")
        def _interrupt(event):
            event.app.exit(result=_INTERRUPT)

        @kb.add("c-d")
        def _ctrl_d(event):
            if event.current_buffer.text:
                event.current_buffer.delete(1)
            else:
                self.hint = CTRL_D_HINT
                event.app.invalidate()

        return kb

    def _write_terminal(self, text: str) -> None:
        out = self._out
        out.enable_autowrap()
        out.write_raw(text)
        out.flush()
