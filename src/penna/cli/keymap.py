"""Shift+Enter 在今天的終端機裡和 Enter 送出一樣的位元組，分不出來，所以沒有綁定。"""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from typing import Any

_CSI_COMPLETE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]\Z")
_CSI_PARTIAL = re.compile(r"\x1b\[[0-?]*[ -/]*\Z")

# 單獨按 Esc 時，prompt_toolkit 要先等 ttimeoutlen（0.5 秒）確認後面沒有接序列，Esc 綁成「不 eager」之後
# 還要再等 timeoutlen（預設 1 秒）看看是不是 Esc 加某個鍵。Alt+鍵是一次寫進來的，不受 timeoutlen 影響，
# 所以只有單獨的 Esc 會被這段時間拖慢。
ESC_TIMEOUT_S = 0.05

_unhandled_hook: Callable[[str], None] | None = None
_guard_installed = False


def set_unhandled_key_hook(hook: Callable[[str], None] | None) -> None:
    global _unhandled_hook
    _unhandled_hook = hook


def _report_unhandled(sequence: str) -> None:
    hook = _unhandled_hook
    if hook is None:
        return
    try:
        hook(sequence)
    except Exception:  # noqa: BLE001
        pass


def install_vt_parser_guard() -> bool:
    """prompt_toolkit 的 Vt100Parser 每次查詢才讀取模組層級的 _IS_PREFIX_OF_LONGER_MATCH_CACHE：換成子類別的實例，
    讓還沒收完的 CSI 前綴（ESC[99;5）也算「後面還有」，解析器才會等到結尾位元組，而不是在半途把它當成一般文字。
    Windows 上只要主控台接受 VT 輸入，走的也是 Vt100Parser（prompt_toolkit/input/win32.py 的 Vt100ConsoleInputReader）。"""
    global _guard_installed
    try:
        from prompt_toolkit.input import vt100_parser as vp
        from prompt_toolkit.keys import Keys

        parser = vp.Vt100Parser
        original = parser._get_match
        base_cache = vp._IsPrefixOfLongerMatchCache
        vp._IS_PREFIX_OF_LONGER_MATCH_CACHE
    except (ImportError, AttributeError) as exc:
        warnings.warn(f"prompt_toolkit 的內部名稱變了，無法擋掉未知的按鍵序列：{exc!r}；"
                      "請更新 penna.cli.keymap.install_vt_parser_guard", RuntimeWarning, stacklevel=2)
        return False
    if _guard_installed or getattr(original, "_penna_guard", False):
        _guard_installed = True
        return True

    class _Cache(base_cache):
        def __missing__(self, prefix: str) -> bool:
            result = bool(_CSI_PARTIAL.match(prefix)) or super().__missing__(prefix)
            self[prefix] = result
            return result

    def _get_match(self: Any, prefix: str) -> Any:
        match = original(self, prefix)
        if match is None and _CSI_COMPLETE.match(prefix) and not vp._IS_PREFIX_OF_LONGER_MATCH_CACHE[prefix]:
            _report_unhandled(prefix)
            return Keys.Ignore
        return match

    setattr(_get_match, "_penna_guard", True)
    vp._IS_PREFIX_OF_LONGER_MATCH_CACHE = _Cache()
    parser._get_match = _get_match
    _guard_installed = True
    return True


def previous_word_offset(document: Any, count: int = 1) -> int:
    pos = document.find_previous_word_beginning(count=count, WORD=False)
    return -document.cursor_position if pos is None else pos


def next_word_offset(document: Any, count: int = 1) -> int:
    return document.find_next_word_ending(count=count, WORD=False) or 0


def ctrl_backspace_data(app: Any) -> str:
    """c-h 的 event.data 等於這個字串時，使用者按的是 Ctrl+Backspace（不是 Backspace）。

    VT 輸入（Linux／macOS、Windows Terminal、ConPTY）：Backspace 送 \\x7f，Ctrl+Backspace 送 \\x08。
    Windows 舊式主控台讀取器（prompt_toolkit 的 ConsoleInputReader，只有開不了 VT 輸入時才用）剛好相反：
    Backspace 是 \\x08，Ctrl+Backspace 是 \\x7f。弄反的話，一般的 Backspace 會一次刪掉一個詞。"""
    reader = getattr(getattr(app, "input", None), "console_input_reader", None)
    return "\x7f" if type(reader).__name__ == "ConsoleInputReader" else "\x08"


def add_edit_bindings(kb: Any, *, filter: Any = True) -> None:
    from prompt_toolkit.filters import is_read_only, to_filter
    from prompt_toolkit.key_binding.bindings.named_commands import get_by_name

    editable = to_filter(filter) & ~is_read_only

    def kill(event: Any, offset: int) -> None:
        buf = event.current_buffer
        if not offset:
            return
        deleted = buf.delete_before_cursor(count=-offset) if offset < 0 else buf.delete(count=offset)
        if deleted:
            event.app.clipboard.set_text(deleted)

    @kb.add("c-z", filter=editable, save_before=lambda event: False)
    def _undo(event: Any) -> None:
        event.current_buffer.undo()

    @kb.add("c-w", filter=editable)
    @kb.add("escape", "c-h", filter=editable)       # 不少終端機的 Ctrl+Backspace 送 Esc DEL（\x1b\x7f）
    def _delete_previous_word(event: Any) -> None:
        kill(event, previous_word_offset(event.current_buffer.document, event.arg))

    @kb.add("c-delete", filter=editable)
    def _delete_next_word(event: Any) -> None:
        kill(event, next_word_offset(event.current_buffer.document, event.arg))

    # Backspace 與 Ctrl+Backspace 在 prompt_toolkit 裡都是 c-h，只能用 event.data 分辨（見 ctrl_backspace_data）
    @kb.add("c-h", filter=editable, save_before=lambda event: not event.is_repeat)
    def _backspace(event: Any) -> None:
        if event.data == ctrl_backspace_data(event.app):
            kill(event, previous_word_offset(event.current_buffer.document, event.arg))
        else:
            get_by_name("backward-delete-char").call(event)


def add_newline_bindings(kb: Any, *, filter: Any = True) -> None:
    @kb.add("escape", "enter", filter=filter)
    @kb.add("c-j", filter=filter)
    def _newline(event: Any) -> None:
        event.current_buffer.insert_text("\n")


def add_prompt_bindings(kb: Any, *, on_cycle_mode: Callable[[Any], None] | None = None, filter: Any = True) -> None:
    add_newline_bindings(kb, filter=filter)
    add_edit_bindings(kb, filter=filter)
    if on_cycle_mode is not None:
        kb.add("s-tab")(on_cycle_mode)


def add_ignore_alt_chords(kb: Any, *, filter: Any = True) -> None:
    """沒有這條的話，prompt_toolkit 會把它拆成「單獨的 Esc」和「那個鍵」：Esc 在欄位裡是取消編輯、在表單裡是略過這題，
    後面的鍵又照常處理（例如設定頁的 q 關掉整頁）。Alt+B、Alt+F、Esc+Enter 等有綁定的組合不受影響（精確綁定優先於 <any>）。
    單獨按 Esc 照舊：它還是 Esc 加任意鍵的前綴，等 timeoutlen 過了才當成單獨的 Esc。"""
    from prompt_toolkit.keys import Keys

    @kb.add("escape", Keys.Any, filter=filter)
    def _ignore(event: Any) -> None:
        pass


def menu_open(buf: Any) -> bool:
    """補全選單真的有項目。補全在背景執行緒跑的時候，complete_state 會先是一個空的狀態，那不算開著。"""
    state = buf.complete_state
    return state is not None and bool(state.completions)


def add_single_line_paste(kb: Any, *, filter: Any = True) -> None:
    from prompt_toolkit.keys import Keys

    @kb.add(Keys.BracketedPaste, filter=filter)
    def _paste(event: Any) -> None:
        text = paste_as_one_line(event.data)
        if text:
            event.current_buffer.insert_text(text)


def paste_as_one_line(text: str) -> str:
    text = re.sub(r"[ \t]*[\r\n]+[ \t]*", " ", text)
    return "".join(ch for ch in text if ch.isprintable())


def strip_continuation(text: str) -> str | None:
    return text[:-1] if text.endswith("\\") else None


def hidden_field(buffer: Any) -> tuple[Any, Any]:
    from prompt_toolkit.filters import Never
    from prompt_toolkit.layout import ConditionalContainer, Window
    from prompt_toolkit.layout.controls import BufferControl

    window = Window(BufferControl(buffer=buffer))
    return window, ConditionalContainer(window, filter=Never())


def focus_window(app: Any, window: Any) -> None:
    if app.layout.current_window is not window:
        app.layout.focus(window)
