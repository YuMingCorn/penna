"""輸入層的單一按鍵表：所有文字輸入（主提示、插話框、--tui 輸入框、設定頁／選單／AskUser 的欄位）共用這裡的行為。

文字編輯本身交給 prompt_toolkit 的 Buffer 與它內建的 emacs 綁定，這裡只放 penna 自己的規則：

| 按鍵 | 行為 | 來源 |
|---|---|---|
| ←/→、Home/End、Ctrl+A/E、Ctrl+U/K、Ctrl+←/→、Alt+B/F | 移動游標、刪到行首／行尾 | prompt_toolkit 內建 |
| Enter | 送出（欄位是「確定」） | 各介面自己的處理；主提示與插話框是 PromptSession 內建 |
| Esc+Enter、Ctrl+J、行尾反斜線 | 換行，不送出 | add_newline_bindings、strip_continuation |
| Ctrl+Z | 復原（Ctrl+_ 也還是復原） | add_edit_bindings |
| Ctrl+W、Ctrl+Backspace（\\x1b\\x7f 與 \\x08）、Ctrl+Delete | 依「詞邊界」刪詞 | add_edit_bindings |
| 未知的 CSI 序列 | 丟掉，不插進文字，也不當成 Esc | install_vt_parser_guard |
| Alt+沒有綁定的鍵（Esc 加那個鍵） | 設定頁、選單、AskUser 表單：整組丟掉，不取消、不略過、不打字 | add_ignore_alt_chords |

詞邊界只有一個定義：prompt_toolkit Document 的 find_previous_word_beginning(WORD=False) 與 find_next_word_ending(WORD=False)，
也就是 Ctrl+←／→ 內建用的那一個。中英交界、網址裡的 - 與 / 都算邊界；Ctrl+W 與 Ctrl+Delete 停在同一個地方。

Shift+Enter 在今天的終端機裡和 Enter 送出一樣的位元組，分不出來，所以沒有綁定。
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from typing import Any

# 一個完整的 CSI 序列：ESC [ 參數位元組 中間位元組 結尾位元組（結尾在 0x40-0x7E）；以及「還沒收完」的前綴
_CSI_COMPLETE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]\Z")
_CSI_PARTIAL = re.compile(r"\x1b\[[0-?]*[ -/]*\Z")

# 單獨按 Esc 時，prompt_toolkit 要先等 ttimeoutlen（0.5 秒）確認後面沒有接序列，Esc 綁成「不 eager」之後
# 還要再等 timeoutlen（預設 1 秒）看看是不是 Esc 加某個鍵。Alt+鍵是一次寫進來的，不受 timeoutlen 影響，
# 所以只有單獨的 Esc 會被這段時間拖慢。設定頁、選單、AskUser 表單把 timeoutlen 縮到這個值（單獨 Esc 約 0.55 秒）。
# 慢速 SSH 上要不要拉長還沒實測（未驗證）。
ESC_TIMEOUT_S = 0.05

_unhandled_hook: Callable[[str], None] | None = None
_guard_installed = False


# ---- 未知序列 ----

def set_unhandled_key_hook(hook: Callable[[str], None] | None) -> None:
    """每丟掉一個未知序列就呼叫 hook(序列)。給之後的 --debug-ui 記成 unhandled_key；傳 None 取消。"""
    global _unhandled_hook
    _unhandled_hook = hook


def _report_unhandled(sequence: str) -> None:
    hook = _unhandled_hook
    if hook is None:
        return
    try:
        hook(sequence)
    except Exception:  # noqa: BLE001  記錄用的 hook 出錯，輸入不能跟著中斷
        pass


def install_vt_parser_guard() -> bool:
    """讓 prompt_toolkit 的 VT 解析器丟掉「完整但沒人認得」的 CSI 序列，而不是把它拆成 Esc 加一串字元插進文字。

    沒有這道過濾時，未知序列 ESC[99;5~ 會被拆成：Esc（在設定頁等於取消編輯）、然後 [99;5~ 當文字插入。
    終端機對裝置查詢的回覆（例如 ESC[?1;2c）也一樣。Windows 上只要主控台接受 VT 輸入，走的是同一個
    Vt100Parser（prompt_toolkit/input/win32.py 的 Vt100ConsoleInputReader），所以一份修補兩個平台都有效。

    依賴 prompt_toolkit.input.vt100_parser 的三個內部名稱：
    - Vt100Parser._get_match：把一段輸入對到按鍵。這裡換成包裝版：原本對不到、又是完整 CSI 時回傳 Keys.Ignore。
    - _IsPrefixOfLongerMatchCache：「這段輸入後面還可能接更長的序列嗎」的快取類別。
    - _IS_PREFIX_OF_LONGER_MATCH_CACHE：解析器實際查的快取物件（模組層級，每次查詢才讀取）。
      換成子類別的實例，讓還沒收完的 CSI 前綴（ESC[99;5）也算「後面還有」，解析器才會等到結尾位元組，
      而不是在半途把它當成一般文字。

    這三個名稱不是公開 API。tests/test_keymap.py 會在名稱消失時失敗；執行時名稱不見就發出警告並回傳 False
    （未知序列又會被插進文字，但 penna 照常運作）。可以重複呼叫：已經裝過就直接回傳 True。
    每丟掉一個序列，呼叫 set_unhandled_key_hook 設定的 hook。"""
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

    setattr(_get_match, "_penna_guard", True)       # 之後再呼叫時認得「已經裝過了」
    vp._IS_PREFIX_OF_LONGER_MATCH_CACHE = _Cache()
    parser._get_match = _get_match
    _guard_installed = True
    return True


# ---- 詞邊界 ----

def previous_word_offset(document: Any, count: int = 1) -> int:
    """游標往前到詞首的相對位移（<= 0）。Ctrl+←、Ctrl+W、Ctrl+Backspace 共用。
    前面只有空白、找不到詞時，位移到文字開頭（和 readline 的 unix-word-rubout 一樣）。"""
    pos = document.find_previous_word_beginning(count=count, WORD=False)
    return -document.cursor_position if pos is None else pos


def next_word_offset(document: Any, count: int = 1) -> int:
    """游標往後到詞尾的相對位移（>= 0）。Ctrl+→、Ctrl+Delete 共用。"""
    return document.find_next_word_ending(count=count, WORD=False) or 0


# ---- 共用綁定 ----

def ctrl_backspace_data(app: Any) -> str:
    """c-h 的 event.data 等於這個字串時，使用者按的是 Ctrl+Backspace（不是 Backspace）。

    VT 輸入（Linux／macOS、Windows Terminal、ConPTY）：Backspace 送 \\x7f，Ctrl+Backspace 送 \\x08。
    Windows 舊式主控台讀取器（prompt_toolkit 的 ConsoleInputReader，只有開不了 VT 輸入時才用）剛好相反：
    Backspace 是 \\x08，Ctrl+Backspace 是 \\x7f。弄反的話，一般的 Backspace 會一次刪掉一個詞。"""
    reader = getattr(getattr(app, "input", None), "console_input_reader", None)
    return "\x7f" if type(reader).__name__ == "ConsoleInputReader" else "\x08"


def add_edit_bindings(kb: Any, *, filter: Any = True) -> None:
    """Ctrl+Z 復原、Ctrl+W／Ctrl+Backspace／Ctrl+Delete 依統一詞邊界刪詞。對當下取得焦點的 Buffer 生效，唯讀時不動。"""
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
    """Esc+Enter、Ctrl+J 插入換行，不送出。"""
    @kb.add("escape", "enter", filter=filter)
    @kb.add("c-j", filter=filter)
    def _newline(event: Any) -> None:
        event.current_buffer.insert_text("\n")


def add_prompt_bindings(kb: Any, *, on_cycle_mode: Callable[[Any], None] | None = None, filter: Any = True) -> None:
    """主提示、插話框、--tui 輸入框共用：換行、復原、刪詞，加上 Shift+Tab 切換權限模式（on_cycle_mode(event)）。
    filter 只管換行與編輯；Shift+Tab 不套 filter（各介面自己的對話框要用 Shift+Tab 時，另外再綁在後面）。"""
    add_newline_bindings(kb, filter=filter)
    add_edit_bindings(kb, filter=filter)
    if on_cycle_mode is not None:
        kb.add("s-tab")(on_cycle_mode)


def add_ignore_alt_chords(kb: Any, *, filter: Any = True) -> None:
    """Esc 後面緊接著一個沒有其他綁定的鍵（Alt+其他鍵，終端機一次送來 Esc 加那個鍵）：整組丟掉。

    沒有這條的話，prompt_toolkit 會把它拆成「單獨的 Esc」和「那個鍵」：Esc 在欄位裡是取消編輯、在表單裡是略過這題，
    後面的鍵又照常處理（例如設定頁的 q 關掉整頁）。Alt+B、Alt+F、Esc+Enter 等有綁定的組合不受影響（精確綁定優先於 <any>）。
    單獨按 Esc 照舊：它還是 Esc 加任意鍵的前綴，等 timeoutlen 過了才當成單獨的 Esc。"""
    from prompt_toolkit.keys import Keys

    @kb.add("escape", Keys.Any, filter=filter)
    def _ignore(event: Any) -> None:
        pass


def add_single_line_paste(kb: Any, *, filter: Any = True) -> None:
    """單行欄位的 bracketed paste：換行變空白，插在游標處，絕不送出。"""
    from prompt_toolkit.keys import Keys

    @kb.add(Keys.BracketedPaste, filter=filter)
    def _paste(event: Any) -> None:
        text = paste_as_one_line(event.data)
        if text:
            event.current_buffer.insert_text(text)


# ---- 文字規則 ----

def paste_as_one_line(text: str) -> str:
    """貼進單行欄位的文字：每一處換行（\\r\\n、\\r、\\n，連同兩側空白）變成一個空白，其他控制字元丟掉。"""
    text = re.sub(r"[ \t]*[\r\n]+[ \t]*", " ", text)
    return "".join(ch for ch in text if ch.isprintable())


def strip_continuation(text: str) -> str | None:
    """行尾的反斜線表示「換行繼續打」：回傳去掉反斜線的內容；不是續行就回傳 None。"""
    return text[:-1] if text.endswith("\\") else None


# ---- 欄位的焦點 ----

def hidden_field(buffer: Any) -> tuple[Any, Any]:
    """一個不畫出來、只負責持有焦點的欄位：回傳 (Window, 要放進 Layout 的容器)。
    設定頁與 AskUser 表單自己畫文字和游標，編輯鍵交給取得焦點的 Buffer 與 prompt_toolkit 的內建綁定。
    編輯中才把焦點交給它（focus_window）；平常焦點在別處，內建的編輯綁定碰不到它。"""
    from prompt_toolkit.filters import Never
    from prompt_toolkit.layout import ConditionalContainer, Window
    from prompt_toolkit.layout.controls import BufferControl

    window = Window(BufferControl(buffer=buffer))
    return window, ConditionalContainer(window, filter=Never())


def focus_window(app: Any, window: Any) -> None:
    """把焦點交給 window（已經在那裡就不動）。"""
    if app.layout.current_window is not window:
        app.layout.focus(window)
