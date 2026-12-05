"""全螢幕介面和終端機之間的三件事：同步輸出（DEC 2026）、國旗的寬度，以及離開全螢幕時把對話紀錄原樣印回去。

純函式與一個薄薄的 Output 包裝；不依賴 screen.py。

同步輸出：一幀的位元組用 BSU（ESC[?2026h）和 ESU（ESC[?2026l）包起來，終端機收到 ESU 才一次畫出，不會畫到一半。
SyncOutput 保證 BSU 一定和它的 ESU 在同一次寫入裡：BSU 只在 begin() 寫進緩衝區，下一次 flush() 一定先補 ESU。

原始 ANSI 重印：對話紀錄寫入時保留 Rich 產生的原始 ANSI，離開時一次寫出，不重算樣式（用 print_formatted_text 重印
10,000 行要 1.3–1.6 秒，主要是逐種樣式字串的解析；原始字串過濾後接成一段約 50 毫秒，bench_tui.py 的語料 2.9 MB）。
- split_raw_lines：寫入時把一次寫入切成邏輯行，每一行自成一體（開頭補上還在生效的 SGR，結尾補重設），
  所以裁掉舊行、或後面又接上別的寫入，樣式都不會漏到別的行。
- replay_text：離開時只留 SGR（顏色與樣式）和 OSC 8 超連結；清畫面、切換螢幕、改標題、裝置查詢等序列一律丟掉。
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Mapping
from typing import Any

BSU = "\x1b[?2026h"                 # begin synchronized update
ESU = "\x1b[?2026l"                 # end synchronized update
DECRQM_SYNC = "\x1b[?2026$p"        # 問終端機：支援 DEC 2026 嗎？
RESET = "\x1b[0m"

_SYNC_REPLY = re.compile(r"\x1b\[\?2026;(\d)\$y\Z")


# ---- 同步輸出 ----

def sync_override(value: str | None = None) -> bool | None:
    """環境變數 PENNA_SYNC_OUTPUT：'1' 強制開、'0' 強制關（兩者都不送查詢），其他或沒設就是 None（自動偵測）。"""
    value = (os.environ.get("PENNA_SYNC_OUTPUT") if value is None else value) or ""
    return {"1": True, "0": False}.get(value.strip())


def parse_sync_reply(sequence: str) -> int | None:
    """DECRQM 對 DEC 2026 的回覆 ESC[?2026;N$y → N（0 不認得、1 開著、2 關著但支援、3／4 永久開／關）；不是這個回覆就回 None。"""
    m = _SYNC_REPLY.match(sequence)
    return int(m.group(1)) if m else None


def supports_sync(status: int) -> bool:
    return status in (1, 2)


def is_vt_output(output: Any) -> bool:
    """用 VT 跳脫碼畫畫面的輸出（Vt100_Output、Windows 10 的 Windows10_Output）。舊式 Win32Output 與 DummyOutput 不是。"""
    from prompt_toolkit.output.vt100 import Vt100_Output

    if isinstance(output, Vt100_Output):
        return True
    if sys.platform == "win32":
        from prompt_toolkit.output.windows10 import Windows10_Output

        return isinstance(output, Windows10_Output)
    return False


class SyncOutput:
    """包住 VT 輸出，flush() 多做一件事：這一幀已經 begin() 的話，先補 ESU 再寫出。

    其他一切（write、cursor_goto、get_size……）原樣交給 inner。不碰 prompt_toolkit 的私有緩衝區：
    BSU 與 ESU 都用公開的 write_raw 排進同一個緩衝區，緩衝區本來就是一次 flush 寫出。
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.enabled = False
        self._open = False

    def begin(self, _app: Any = None) -> None:
        """一幀開始前（before_render）：同步輸出開著就先排進 BSU。"""
        if self.enabled and not self._open:
            self._open = True
            self.inner.write_raw(BSU)

    def flush(self) -> None:
        if self._open:
            self._open = False
            self.inner.write_raw(ESU)
        self.inner.flush()

    def __getattr__(self, name: str) -> Any:
        if name == "inner":                 # 還沒設 inner（copy／pickle 先建空物件再查屬性）：不要自己呼叫自己
            raise AttributeError(name)
        return getattr(self.inner, name)

    @property
    def __class__(self) -> type:
        """isinstance(output, Windows10_Output) 對包裝也成立。prompt_toolkit 的 Windows 滑鼠事件（Keys.WindowsMouseEvent，
        舊式主控台視窗裡真正的滑鼠記錄）用 isinstance 判斷輸出的種類，不成立就當作沒有處理器：包了之後滑鼠會整個失效。
        isinstance(output, SyncOutput) 仍然成立（isinstance 先看 type(output)）。"""
        return type(self.inner)


# ---- 國旗的寬度 ----

REGIONAL_INDICATORS = range(0x1F1E6, 0x1F200)     # 國旗由兩個區域指示符號組成（🇹🇼 = U+1F1F9 U+1F1FC）


def flag_cells(env: Mapping[str, str] | None = None, platform: str | None = None) -> int | None:
    """國旗在終端機上佔幾格。PENNA_FLAG_WIDTH=2 或 4 直接指定；沒指定時，Windows 上的 VS Code 終端機是 2，
    其他情況回傳 None，也就是照 prompt_toolkit 的算法（每個區域指示符號 2 格，一面國旗 4 格）。
    只有 Windows 上的 VS Code（經過 ConPTY）實測過（docs/bench/phase1-runs/probe-vscode-terminal.json）：
    其他 Emoji 的寬度它和 prompt_toolkit 都一致，只有國旗不同。其他系統上的 VS Code 沒量過，不自動改。"""
    env = os.environ if env is None else env
    value = env.get("PENNA_FLAG_WIDTH", "").strip()
    if value in ("2", "4"):
        return int(value)
    on_windows = (sys.platform if platform is None else platform) == "win32"
    return 2 if on_windows and env.get("TERM_PROGRAM") == "vscode" else None


def set_flag_cells(cells: int) -> None:
    """讓 prompt_toolkit 算寬度時，一面國旗佔 cells 格（每個區域指示符號 cells // 2 格）。整個行程共用。
    兩層快取都要清掉：字寬快取也存了含這些字元的字串總寬，畫面的 Char 快取存了每個字的寬度。已經是這個寬度就不動。"""
    from prompt_toolkit.layout import screen as pt_screen
    from prompt_toolkit.utils import _CHAR_SIZES_CACHE

    width = cells // 2
    if all(_CHAR_SIZES_CACHE.get(chr(cp)) == width for cp in REGIONAL_INDICATORS):
        return
    _CHAR_SIZES_CACHE.clear()
    _CHAR_SIZES_CACHE.update({chr(cp): width for cp in REGIONAL_INDICATORS})
    pt_screen._CHAR_CACHE.clear()


# ---- 原始 ANSI：寫入時切行 ----

# 一個 SGR、一個換行，或其他跳脫序列。序列的切法和 prompt_toolkit 的 ANSI 解析器一模一樣（所以它吃掉的換行這裡也不當作換行）：
# ESC [ 數字與分號 再加「任何一個」收尾字元，或 ESC 加任何一個字元。(1) 是 SGR 的參數；(2)(3) 是其他 CSI 的參數與收尾字元。
_TOKEN = re.compile(r"\x1b\[([0-9;]*)m|\n|\x1b(?:\[([0-9;]*)(.?)|.?)", re.S)
MAX_ACTIVE = 32         # 同一次寫入裡「還在生效的 SGR」最多記幾種（沒有重設的怪輸出才會碰到上限，超過就忘掉最舊的）


def split_raw_lines(text: str) -> list[str]:
    """一次寫入（已把 \\r\\n 與 \\r 正規化）切成邏輯行，回傳每一行的原始 ANSI，行數 = 換行數 + 1。

    每一行都自成一體：
    - 開頭補上這次寫入中還在生效的 SGR（上次重設之後出現過的），因為畫面上解析時 SGR 會跨過換行；
    - 結尾還有樣式在生效就補一個重設，因為下一次寫入的解析是從頭開始的，不接著這次的樣式；
    - 結尾斷在序列中間（ESC[3 還沒收完）的殘片丟掉，ANSI 解析器也是這樣；
    - 空行是空字串。
    沒有 ESC 的寫入直接切開。
    """
    if "\x1b" not in text:
        return text.split("\n")
    out: list[str] = []
    active: dict[str, None] = {}         # 還在生效的 SGR，依出現順序（dict 當有序集合）
    start, end, prefix = 0, len(text), ""
    for m in _TOKEN.finditer(text):
        params = m[1]
        if params is not None:                      # SGR
            if not params.strip("0;"):
                if active:
                    active.clear()                 # ESC[m、ESC[0m、ESC[0;0m：全部重設
            else:
                tok = m[0]
                active.pop(tok, None)              # 重複的序列只留最後一個：每個 SGR 都是「把屬性設成某值」，
                active[tok] = None                 # 去掉較早的重複不影響最後的狀態
                if len(active) > MAX_ACTIVE:
                    del active[next(iter(active))]
        elif m[0] == "\n":
            out.append(_piece(prefix, text[start:m.start()], active))
            start, prefix = m.end(), "".join(active)
        elif m[3] == "" or m[0] == "\x1b":
            end = m.start()                        # 斷在序列中間的殘片，只可能出現在結尾
            break
    out.append(_piece(prefix, text[start:end], active))
    return out


def _piece(prefix: str, body: str, active: dict[str, None]) -> str:
    if not body:
        return ""
    return prefix + body + RESET if active else prefix + body


# ---- 原始 ANSI：離開時過濾 ----

# 只比對「要丟掉或改寫」的跳脫序列；SGR 用負向預查跳過（它們佔多數，不必為每一個呼叫 Python），原樣留著。
# 順序：OSC 8 超連結（留下，第 1 組）→ 游標往右 ESC[nC（ANSI 解析器把它變成 n 個空白，改成空白，第 2 組）→ 一般 CSI →
# 其他 OSC → 收尾字元不照規矩的 CSI → 其他 ESC。超連結要整段比對：它的收尾字元 ESC \ 單獨看是「其他 ESC」，會被丟掉。
# 每一種都不吃 \r：行與行之間的 \r\n 是分隔線，沒收尾的 OSC 或殘缺的序列不能吃掉它、也不能一路比對到下一行去。
_ESC_SEQ = re.compile(
    r"(\x1b\]8;[^\x07\x1b\r]*)(?:\x07|\x1b\\)"
    r"|\x1b(?!\[[0-9;]*m)(?:\[([0-9;]*)C"
    r"|\[[0-?]*[ -/]*[@-~]"
    r"|\][^\x07\x1b\r]*(?:\x07|\x1b\\)"
    r"|\[[0-9;]*[^\r]"
    r"|[^\r]?)")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f]")    # 留下 \t \n \r；其餘 C0、DEL、C1（含單字元的 CSI 0x9b）
_LINK = re.compile(r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)")
_LINK_CLOSE = "\x1b]8;;\x1b\\"


def _fix_escape(m: re.Match) -> str:
    link, n = m.group(1), m.group(2)
    if link is not None:
        return link + "\x1b\\"          # 收尾字元統一成 ST：BEL 是控制字元，下一步會被丟掉
    return "" if n is None else " " * min(int(n.split(";", 1)[0] or 0), 9999)


def _close_link(raw: str) -> str:
    """行尾還開著超連結（最後一個 OSC 8 的網址不是空的）就補關閉序列。"""
    found = _LINK.findall(raw) if "\x1b]8;" in raw else None
    return raw + _LINK_CLOSE if found and found[-1] else raw


def replay_text(raws: Iterable[str]) -> str:
    """把每行的原始 ANSI 接成離開全螢幕時要寫出的一整段文字（每行以 \\r\\n 結尾）；沒有任何行回傳空字串。

    只留 SGR 與 OSC 8 超連結；其他 CSI、OSC、ESC 序列與控制字元丟掉，所以對話紀錄裡的
    清畫面（ESC[2J）、切到另一個螢幕（ESC[?1049h）、改標題、裝置查詢（ESC[6n）都不會在終端機上生效。
    超連結在行尾還開著的話補關閉序列，不讓後面的行也變成連結。
    """
    lines = [_close_link(r) for r in raws]
    if not lines:
        return ""
    return _CONTROL.sub("", _ESC_SEQ.sub(_fix_escape, "\r\n".join(lines) + "\r\n"))
