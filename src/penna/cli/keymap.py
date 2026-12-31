"""Prompt key bindings and VT input parsing, including kitty keyboard protocol detection.

輸入框的按鍵綁定與 VT 輸入解析。Shift+Enter 只有在 kitty 鍵盤協定開著時才和 Enter 分得開（見 kitty_key）；
Alt+Enter 與 Ctrl+J 在所有終端機都能換行。"""

from __future__ import annotations

import logging
import re
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, TypeVar

if TYPE_CHECKING:
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import FilterOrBool
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import ConditionalContainer, Window
    from prompt_toolkit.layout.controls import UIControl
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition

_AppT = TypeVar("_AppT")

logger = logging.getLogger(__name__)

_CSI_COMPLETE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]\Z")
_CSI_PARTIAL = re.compile(r"\x1b\[[0-?]*[ -/]*\Z")
# kitty 鍵盤協定（https://sw.kovidgoyal.net/kitty/keyboard-protocol/）：開「分辨跳脫碼」（1）與「回報替代鍵」（4）兩個旗標。
# 開了之後 Shift+Enter 送 ESC[13;2u，和 Enter 分得開；代價是 Esc、Ctrl／Alt 組合鍵也改送 CSI u，由 kitty_key 換回原本的按鍵。
# 旗標 4 讓序列多帶「美式鍵盤上的同一個鍵」：俄文等非拉丁鍵盤配置下按 Ctrl+C，碼位是 с（1089），要靠它換回 c。
# 不支援的終端機會忽略這兩個序列。用 push／pop（不是直接設定），離開時還原成 penna 開啟之前的狀態。
KITTY_KEYS_ON = "\x1b[>5u"
KITTY_KEYS_OFF = "\x1b[<u"
# ESC [ 碼位 [:按 Shift 的碼位] [:美式配置的碼位] [; 修飾鍵 [:事件類型]] u
_CSI_U = re.compile(r"\x1b\[(\d+)(?::(\d*))?(?::(\d+))?(?:;(\d+)(?::\d+)?)?u\Z")
_KITTY_SHIFT, _KITTY_ALT, _KITTY_CTRL = 1, 2, 4
_KITTY_LOCKS = 64 | 128                 # Caps Lock、Num Lock：不影響按鍵本身
# 這些鍵在舊式編碼裡也已經有自己的序列，CSI u 版本照原本的意思解讀：xterm modifyOtherKeys 的 Shift+Enter
# 在 prompt_toolkit 的表裡是 Enter，這裡改成換行（和 kitty 的 ESC[13;2u 一致）
# Ctrl+Shift+A 在舊式編碼裡等於 Ctrl+A，只有 kitty 協定或 xterm modifyOtherKeys 分得開；
# 換成 penna 沒用到的功能鍵（prompt_toolkit 也把 Shift+F11 解成這個鍵）。
SELECT_ALL_KEY = "f23"
# 全螢幕畫面動作鍵（避開 Ctrl/Alt 編輯鍵與 prompt_toolkit Emacs 預設鍵）：
# - F2：切換終端機原生選取模式（暫停滑鼠擷取，讓使用者用滑鼠拖曳複製文字，Windows Terminal / iTerm2 / GNOME Terminal 皆無衝突）
# - F3：複製最後一則助理回覆到系統剪貼簿／OSC 52
SELECT_MODE_KEY = "f2"
COPY_LAST_KEY = "f3"
SCREEN_ACTION_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("F2", "切換原生選取模式（滑鼠拖曳複製）"),
    ("F3", "複製最後一則助理回覆"),
)
_LEGACY_OVERRIDES = {
    "\x1b[27;2;13~": "c-j",
    "\x1b[27;6;97~": SELECT_ALL_KEY, "\x1b[27;6;65~": SELECT_ALL_KEY,
    "\x1b[27;5;99~": "c-c", "\x1b[27;5;67~": "c-c",
}
_CTRL_PUNCT = {32: "c-@", 91: "escape", 92: "c-\\", 93: "c-]", 94: "c-^", 54: "c-^", 95: "c-_", 47: "c-_"}
# 開了旗標 1 之後，小鍵盤「不產生文字」的鍵改送私用區碼位（規格的 functional key 表）：Enter 照一般 Enter，
# 數字與運算符號照它的字元，方向鍵等照一般的導覽鍵（Num Lock 關掉時的方向鍵就是這些）。
_KP_ENTER = 57414
_KP_TEXT = {57399 + i: str(i) for i in range(10)} | {57409: ".", 57410: "/", 57411: "*", 57412: "-", 57413: "+",
                                                     57415: "=", 57416: ","}
_KP_NAV = {57417: "left", 57418: "right", 57419: "up", 57420: "down", 57421: "pageup", 57422: "pagedown",
           57423: "home", 57424: "end", 57425: "insert", 57426: "delete"}


def _kitty_ctrl_key(code: int, shift: int, alt: int) -> str | None:
    if shift and not alt and code in (97, 65):
        return SELECT_ALL_KEY
    if 97 <= code <= 122:
        return "c-" + chr(code)
    if not shift and 65 <= code <= 90:
        return "c-" + chr(code + 32)
    if 48 <= code <= 57 and code != 54:
        return "c-" + chr(code)
    return _CTRL_PUNCT.get(code)


def _kitty_alt_char(code: int, shift: int, shifted_raw: str | None) -> str:
    ch = chr(code)
    if not shift:
        return ch
    shifted = int(shifted_raw) if shifted_raw else 0
    return chr(shifted) if 32 <= shifted < 127 else ch.upper()


def _kitty_special_code(code: int, shift: int, alt: int, ctrl: int) -> tuple[str, str] | str | None:
    if code == 13:
        if alt:
            return ("escape", "c-m")
        return "c-j" if shift else "c-m"
    if code == 127:
        return ("escape", "c-h") if ctrl or alt else "c-h"
    if code == 27:
        return ("escape", "escape") if alt else "escape"
    if code == 9:
        key = "s-tab" if shift else "c-i"
        return ("escape", key) if alt else key
    return None


def kitty_key(sequence: str) -> Keys | str | tuple[Keys, Keys | str] | None:
    """kitty 鍵盤協定的 CSI u 序列換成 prompt_toolkit 的按鍵（或按鍵組）。不是 CSI u 時回傳 None，認不得的組合回傳 Keys.Ignore。

    Shift+Enter 是換行（c-j），Alt+Enter 照舊是 Esc Enter；Ctrl／Alt+Backspace 是刪前一個詞（Esc c-h）；
    Alt+鍵是 Esc 加那個鍵，和舊式編碼一樣，所以既有的 Alt 綁定與 add_ignore_alt_chords 不用改。"""
    m = _CSI_U.match(sequence)
    if m is None:
        return None
    from prompt_toolkit.keys import Keys

    code = int(m.group(1))
    if code > 127 and m.group(3):
        code = int(m.group(3))                          # 非拉丁配置：照美式鍵盤上的位置解讀
    mods = (int(m.group(4) or 1) - 1) & ~_KITTY_LOCKS
    if mods & ~(_KITTY_SHIFT | _KITTY_ALT | _KITTY_CTRL):
        return Keys.Ignore                              # Super、Hyper、Meta：penna 沒有這類綁定
    shift, alt, ctrl = mods & _KITTY_SHIFT, mods & _KITTY_ALT, mods & _KITTY_CTRL
    if code in _KP_NAV:
        prefix = ("c-" if ctrl else "") + ("s-" if shift else "")
        key = Keys(prefix + _KP_NAV[code])
        return (Keys.Escape, key) if alt else key
    if code == _KP_ENTER:
        code = 13
    elif code in _KP_TEXT:
        if not (ctrl or alt):
            return _KP_TEXT[code]
        code = ord(_KP_TEXT[code])
    special = _kitty_special_code(code, shift, alt, ctrl)
    if special is not None:
        if isinstance(special, tuple):
            return (Keys(special[0]), Keys(special[1]))
        return Keys(special)
    if ctrl:
        ctrl_name = _kitty_ctrl_key(code, shift, alt)
        if ctrl_name is None:
            return Keys.Ignore
        key = Keys(ctrl_name)
        if ctrl_name == SELECT_ALL_KEY:
            return key
        return (Keys.Escape, key) if alt else key
    if alt and 32 <= code < 127:
        return (Keys.Escape, _kitty_alt_char(code, shift, m.group(2)))
    return Keys.Ignore

# 單獨按 Esc 時，prompt_toolkit 要先等 ttimeoutlen（0.5 秒）確認後面沒有接序列，Esc 綁成「不 eager」之後
# 還要再等 timeoutlen（預設 1 秒）看看是不是 Esc 加某個鍵。Alt+鍵是一次寫進來的，不受 timeoutlen 影響，
# 所以只有單獨的 Esc 會被這段時間拖慢。
ESC_TIMEOUT_S = 0.05

_unhandled_hook: Callable[[str], None] | None = None
_guard_installed = False
_GUARDED_MATCH_FNS: set[object] = set()


def set_unhandled_key_hook(hook: Callable[[str], None] | None) -> None:
    global _unhandled_hook
    _unhandled_hook = hook


def _report_unhandled(sequence: str) -> None:
    hook = _unhandled_hook
    if hook is None:
        return
    try:
        hook(sequence)
    except Exception:  # noqa: BLE001 - isolate debug hook errors
        logger.debug("VT sequence hook failed", exc_info=True)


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
        original_call = parser._call_handler
        _ = vp._IsPrefixOfLongerMatchCache
        _ = vp._IS_PREFIX_OF_LONGER_MATCH_CACHE
    except (ImportError, AttributeError) as exc:
        warnings.warn(f"prompt_toolkit 的內部名稱變了，無法擋掉未知的按鍵序列：{exc!r}；"
                      "請更新 penna.cli.keymap.install_vt_parser_guard", RuntimeWarning, stacklevel=2)
        return False
    if _guard_installed or original in _GUARDED_MATCH_FNS:
        _guard_installed = True
        return True

    class _Cache(vp._IsPrefixOfLongerMatchCache):
        def __missing__(self, prefix: str) -> bool:
            result = bool(_CSI_PARTIAL.match(prefix)) or super().__missing__(prefix)
            self[prefix] = result
            return result

    def _get_match(self: vp.Vt100Parser, prefix: str) -> Keys | str | tuple[Keys | str, ...] | None:
        override = _LEGACY_OVERRIDES.get(prefix)
        if override is not None:
            return Keys(override)
        match = original(self, prefix)
        if match is None and _CSI_COMPLETE.match(prefix) and not vp._IS_PREFIX_OF_LONGER_MATCH_CACHE[prefix]:
            key = kitty_key(prefix)
            if key is not None:
                return key
            _report_unhandled(prefix)
            return Keys.Ignore
        return match

    def _call_handler(
        self: vp.Vt100Parser,
        key: str | Keys | tuple[Keys | str, ...],
        insert_text: str,
    ) -> None:
        if isinstance(key, tuple):
            for i, k in enumerate(key):
                _call_handler(self, k, insert_text if i == 0 else "")
            return
        # kitty_key 把小鍵盤的數字等鍵換成一般字元；prompt_toolkit 會把整段跳脫序列當成要插入的文字，這裡改成那個字元
        if type(key) is str and len(key) == 1 and insert_text.startswith("\x1b["):
            insert_text = key
        original_call(self, key, insert_text)

    _GUARDED_MATCH_FNS.add(_get_match)
    vp._IS_PREFIX_OF_LONGER_MATCH_CACHE = _Cache()
    type.__setattr__(parser, "_get_match", _get_match)
    type.__setattr__(parser, "_call_handler", _call_handler)
    _guard_installed = True
    return True


def previous_word_offset(document: Document, count: int = 1) -> int:
    pos = document.find_previous_word_beginning(count=count, WORD=False)
    return -document.cursor_position if pos is None else pos


def next_word_offset(document: Document, count: int = 1) -> int:
    return document.find_next_word_ending(count=count, WORD=False) or 0


def ctrl_backspace_data(app: object) -> str:
    """c-h 的 event.data 等於這個字串時，使用者按的是 Ctrl+Backspace（不是 Backspace）。

    VT 輸入（Linux／macOS、Windows Terminal、ConPTY）：Backspace 送 \\x7f，Ctrl+Backspace 送 \\x08。
    Windows 舊式主控台讀取器（prompt_toolkit 的 ConsoleInputReader，只有開不了 VT 輸入時才用）剛好相反：
    Backspace 是 \\x08，Ctrl+Backspace 是 \\x7f。弄反的話，一般的 Backspace 會一次刪掉一個詞。"""
    reader = getattr(getattr(app, "input", None), "console_input_reader", None)
    return "\x7f" if type(reader).__name__ == "ConsoleInputReader" else "\x08"


def delete_selection(buf: Buffer) -> bool:
    """有選取就剪掉選取的文字並回傳 True（Backspace、Delete、打字、貼上都先呼叫它）。"""
    if buf.selection_state is None:
        return False
    buf.cut_selection()
    return True


def select_all(buf: Buffer) -> None:
    """全選；進 Shift 選取模式，接著打字或貼上會取代選取，方向鍵會取消選取（prompt_toolkit 的 emacs 綁定）。"""
    if not buf.text:
        return
    buf.cursor_position = 0
    buf.start_selection()
    if buf.selection_state is not None:
        buf.selection_state.enter_shift_mode()
    buf.cursor_position = len(buf.text)


def selection_span(buf: Buffer) -> tuple[int, int] | None:
    """選取的範圍，和 cut_selection 剪掉的一樣；沒有選取或選取是空的時回傳 None。"""
    if buf.selection_state is None:
        return None
    start, end = next(iter(buf.document.selection_ranges()), (0, 0))
    return (start, end) if start < end else None


def field_fragments(buf: Buffer, placeholder: str = "", *, dim: str = "fg:#888888",
                    caret: bool = False) -> list[tuple[str, str]]:
    """自己畫的單行文字欄位：選取反白，沒有選取時游標所在的字反白（在結尾就畫 █），空白時接著顯示提示字。

    caret=True 時在插入點加上 CURSOR_MARK，讓 caret_window 把終端機的真實游標（輸入法的組字窗跟著它）放到這裡。"""
    text, pos = buf.text, buf.cursor_position
    span = selection_span(buf)
    if span is not None:
        s, e = span
        frags = [(kind, part) for kind, part in (("", text[:s]), ("reverse", text[s:e]), ("", text[e:])) if part]
    elif pos < len(text):
        frags = [("", text[:pos]), ("reverse", text[pos]), ("", text[pos + 1:])]
    else:
        frags = [("", text + "█")] + ([(dim, placeholder)] if not text and placeholder else [])
    return with_caret(frags, pos) if caret else frags


# prompt_toolkit 的 FormattedTextControl 認得這個樣式：它所在的位置就是這個控制項的游標位置
CURSOR_MARK = "[SetCursorPosition]"


def with_caret(frags: list[tuple[str, str]], index: int) -> list[tuple[str, str]]:
    """在第 index 個字元前插入 (CURSOR_MARK, "")。prompt_toolkit 只記錄畫出來的字元位置，所以標記後面一定要有一個字：
    index 在結尾時補一個空白。"""
    out: list[tuple[str, str]] = []
    left = index
    placed = False
    for style, text in frags:
        if not placed and left < len(text):
            if left:
                out.append((style, text[:left]))
            out.append((CURSOR_MARK, ""))
            if text[left:]:
                out.append((style, text[left:]))
            placed = True
            continue
        if not placed:
            left -= len(text)
        out.append((style, text))
    if not placed:
        out += [(CURSOR_MARK, ""), ("", " ")]
    return out


def caret_point(lines: list[list[tuple[str, str]]]) -> Point | None:
    """CURSOR_MARK 在第幾列、第幾個字元（不是第幾格；prompt_toolkit 自己換算全形字的寬度）；沒有標記時回傳 None。"""
    from prompt_toolkit.data_structures import Point

    for y, line in enumerate(lines):
        x = 0
        for style, text, *_ in line:
            if style == CURSOR_MARK:
                return Point(x=x, y=y)
            x += len(text)
    return None


def has_caret(control: object) -> bool:
    """控制項這一幀畫的內容裡有 CURSOR_MARK。自訂控制項用 has_caret 屬性回報；FormattedTextControl 看它快取的片段。"""
    flag = getattr(control, "has_caret", None)
    if flag is not None:
        return bool(flag)
    from prompt_toolkit.layout.controls import FormattedTextControl

    if isinstance(control, FormattedTextControl):
        frags = control._fragments or []
        return any(CURSOR_MARK in frag[0] for frag in frags)
    return False


class _CaretWindowFactory(Protocol):
    def __call__(
        self,
        content: UIControl,
        caret_target: Callable[[], Window | None],
        *,
        dont_extend_height: bool = False,
        wrap_lines: bool = False,
    ) -> Window: ...


_caret_window_cls: _CaretWindowFactory | None = None


def caret_window(
    content: UIControl,
    caret_target: Callable[[], Window | None],
    *,
    dont_extend_height: bool = False,
    wrap_lines: bool = False,
) -> Window:
    """畫得出來的 Window，把自己內容裡 CURSOR_MARK 的螢幕位置複製給 caret_target() 回傳的視窗。

    文字欄位真正的焦點在 hidden_field 的隱藏視窗上；它從不畫到螢幕，所以 prompt_toolkit 找不到它的游標，
    終端機游標（和中文輸入法的組字窗）會跑到 (0, 0)。這裡在可見的視窗畫完後，把標記的位置（已經算進中文全形字的寬度）
    設成焦點視窗的游標位置，並打開游標顯示。目標視窗沒有焦點、或內容裡沒有標記時什麼都不做。"""
    global _caret_window_cls
    if _caret_window_cls is None:
        from prompt_toolkit.application.current import get_app
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.layout import Window

        class CaretWindow(Window):
            def __init__(
                self,
                content: UIControl,
                caret_target: Callable[[], Window | None],
                *,
                dont_extend_height: bool = False,
                wrap_lines: bool = False,
            ) -> None:
                super().__init__(
                    content,
                    dont_extend_height=dont_extend_height,
                    wrap_lines=wrap_lines,
                )
                self.caret_target = caret_target

            # write_to_screen 遇到 z_index 會延後繪製；這個方法跑完時 render_info 一定是這一幀的
            def _write_to_screen_at_index(
                self,
                screen: Screen,
                mouse_handlers: MouseHandlers,
                write_position: WritePosition,
                parent_style: str,
                erase_bg: bool,
            ) -> None:
                super()._write_to_screen_at_index(
                    screen, mouse_handlers, write_position, parent_style, erase_bg
                )
                self._copy_caret(screen)

            def _copy_caret(self, screen: Screen) -> None:
                target = self.caret_target()
                info = self.render_info
                if target is None or info is None or get_app().layout.current_window is not target:
                    return
                if not has_caret(self.content):
                    return
                cpos = info.ui_content.cursor_position
                mapping = info._rowcol_to_yx
                yx = mapping.get((cpos.y, cpos.x))
                if yx is None and cpos.x > 0:       # 標記後面沒有畫出字元（被截掉）：退一格再加上那個字的寬度
                    prev = mapping.get((cpos.y, cpos.x - 1))
                    if prev is not None:
                        y, x = prev
                        yx = (y, x + max(1, screen.data_buffer[y][x].width))
                if yx is None:
                    return
                screen.set_cursor_position(target, Point(x=yx[1], y=yx[0]))
                screen.show_cursor = True

        _caret_window_cls = CaretWindow
    return _caret_window_cls(
        content,
        caret_target,
        dont_extend_height=dont_extend_height,
        wrap_lines=wrap_lines,
    )


def add_edit_bindings(kb: KeyBindings, *, filter: FilterOrBool = True) -> None:
    from prompt_toolkit.filters import is_read_only, to_filter
    from prompt_toolkit.key_binding.bindings.named_commands import get_by_name

    editable = to_filter(filter) & ~is_read_only

    def kill(event: KeyPressEvent, offset: int) -> None:
        buf = event.current_buffer
        if delete_selection(buf) or not offset:
            return
        deleted = buf.delete_before_cursor(count=-offset) if offset < 0 else buf.delete(count=offset)
        if deleted:
            event.app.clipboard.set_text(deleted)

    @kb.add("c-z", filter=editable, save_before=lambda event: False)
    def _undo(event: KeyPressEvent) -> None:
        event.current_buffer.undo()

    @kb.add("c-w", filter=editable)
    @kb.add("escape", "c-h", filter=editable)       # 不少終端機的 Ctrl+Backspace 送 Esc DEL（\x1b\x7f）
    def _delete_previous_word(event: KeyPressEvent) -> None:
        kill(event, previous_word_offset(event.current_buffer.document, event.arg))

    @kb.add("c-delete", filter=editable)
    def _delete_next_word(event: KeyPressEvent) -> None:
        kill(event, next_word_offset(event.current_buffer.document, event.arg))

    # Backspace 與 Ctrl+Backspace 在 prompt_toolkit 裡都是 c-h，只能用 event.data 分辨（見 ctrl_backspace_data）
    @kb.add("c-h", filter=editable, save_before=lambda event: not event.is_repeat)
    def _backspace(event: KeyPressEvent) -> None:
        if delete_selection(event.current_buffer):
            return
        if event.data == ctrl_backspace_data(event.app):
            kill(event, previous_word_offset(event.current_buffer.document, event.arg))
        else:
            get_by_name("backward-delete-char").call(event)

    @kb.add("delete", filter=editable)
    def _delete(event: KeyPressEvent) -> None:
        if not delete_selection(event.current_buffer):
            get_by_name("delete-char").call(event)

    # 全選：僅保留 Ctrl+Shift+A（kitty／modifyOtherKeys）；Ctrl+A 還原為標準 Readline 移至行首
    @kb.add(SELECT_ALL_KEY, filter=editable)
    def _select_all(event: KeyPressEvent) -> None:
        select_all(event.current_buffer)


def add_newline_bindings(kb: KeyBindings, *, filter: FilterOrBool = True) -> None:
    @kb.add("escape", "enter", filter=filter)
    @kb.add("c-j", filter=filter)
    def _newline(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")


def add_prompt_bindings(kb: KeyBindings, *, on_cycle_mode: Callable[[KeyPressEvent], None] | None = None, filter: FilterOrBool = True) -> None:
    add_newline_bindings(kb, filter=filter)
    add_edit_bindings(kb, filter=filter)
    if on_cycle_mode is not None:
        kb.add("s-tab", filter=filter)(on_cycle_mode)


def add_screen_action_bindings(
    kb: KeyBindings,
    *,
    on_toggle_select_mode: Callable[[KeyPressEvent], None] | None = None,
    on_copy_last: Callable[[KeyPressEvent], None] | None = None,
    filter: FilterOrBool = True,
) -> None:
    """綁定全螢幕畫面的獨立功能鍵（原生選取模式、複製回覆）。

    - F2（SELECT_MODE_KEY）：切換原生選取模式，套用 `filter`
    - F3（COPY_LAST_KEY）：複製最後一則助理回覆，套用 `filter`
    """
    from prompt_toolkit.filters import to_filter

    base = to_filter(filter)
    if on_toggle_select_mode is not None:
        kb.add(SELECT_MODE_KEY, filter=base)(on_toggle_select_mode)
    if on_copy_last is not None:
        kb.add(COPY_LAST_KEY, filter=base)(on_copy_last)


def add_ignore_alt_chords(kb: KeyBindings, *, filter: FilterOrBool = True) -> None:
    """沒有這條的話，prompt_toolkit 會把它拆成「單獨的 Esc」和「那個鍵」：Esc 在欄位裡是取消編輯、在表單裡是略過這題，
    後面的鍵又照常處理（例如設定頁的 q 關掉整頁）。Alt+B、Alt+F、Esc+Enter 等有綁定的組合不受影響（精確綁定優先於 <any>）。
    單獨按 Esc 照舊：它還是 Esc 加任意鍵的前綴，等 timeoutlen 過了才當成單獨的 Esc。"""

    @kb.add("escape", "<any>", filter=filter)
    def _ignore(event: KeyPressEvent) -> None:
        pass


def menu_open(buf: Buffer) -> bool:
    """補全選單真的有項目。補全在背景執行緒跑的時候，complete_state 會先是一個空的狀態，那不算開著。"""
    state = buf.complete_state
    return state is not None and bool(state.completions)


def add_single_line_paste(kb: KeyBindings, *, filter: FilterOrBool = True) -> None:
    from prompt_toolkit.keys import Keys

    @kb.add(Keys.BracketedPaste, filter=filter)
    def _paste(event: KeyPressEvent) -> None:
        text = paste_as_one_line(event.data)
        if text:
            delete_selection(event.current_buffer)
            event.current_buffer.insert_text(text)


def paste_as_one_line(text: str) -> str:
    text = re.sub(r"[ \t]*[\r\n]+[ \t]*", " ", text)
    return "".join(ch for ch in text if ch.isprintable())


def strip_continuation(text: str) -> str | None:
    return text[:-1] if text.endswith("\\") else None


def hidden_field(buffer: Buffer) -> tuple[Window, ConditionalContainer]:
    from prompt_toolkit.filters import Never
    from prompt_toolkit.layout import ConditionalContainer, Window
    from prompt_toolkit.layout.controls import BufferControl

    window = Window(BufferControl(buffer=buffer))
    return window, ConditionalContainer(window, filter=Never())


def focus_window(app: Application[_AppT], window: Window) -> None:
    if app.layout.current_window is not window:
        app.layout.focus(window)
