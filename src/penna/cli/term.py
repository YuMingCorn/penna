"""Terminal synchronization, ANSI line replay, flag width, and Windows console helpers."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from penna.config.primitives import env_copy, env_raw

if TYPE_CHECKING:
    from prompt_toolkit.output import DummyOutput as _SyncOutputBase
    from prompt_toolkit.output import Output
else:
    _SyncOutputBase = object

BSU = "\x1b[?2026h"                 # begin synchronized update
ESU = "\x1b[?2026l"                 # end synchronized update
DECRQM_SYNC = "\x1b[?2026$p"        # 問終端機：支援 DEC 2026 嗎？
RESET = "\x1b[0m"

_SYNC_REPLY = re.compile(r"\x1b\[\?2026;(\d)\$y\Z")


def sync_override(value: str | None = None) -> bool | None:
    value = (env_raw("PENNA_SYNC_OUTPUT") if value is None else value) or ""
    return {"1": True, "0": False}.get(value.strip())


def parse_sync_reply(sequence: str) -> int | None:
    """DECRQM 對 DEC 2026 的回覆 ESC[?2026;N$y → N（0 不認得、1 開著、2 關著但支援、3／4 永久開／關）；不是這個回覆就回 None。"""
    m = _SYNC_REPLY.match(sequence)
    return int(m.group(1)) if m else None


def supports_sync(status: int) -> bool:
    return status in (1, 2)


def is_vt_output(output: object) -> bool:
    from prompt_toolkit.output.vt100 import Vt100_Output

    if isinstance(output, Vt100_Output):
        return True
    if sys.platform == "win32":
        from prompt_toolkit.output.windows10 import Windows10_Output

        return isinstance(output, Windows10_Output)
    return False


class SyncOutput(_SyncOutputBase):
    def __init__(self, inner: Output) -> None:
        self.inner = inner
        self.enabled = False
        self._open = False

    def begin(self, _app: object = None) -> None:
        if self.enabled and not self._open:
            self._open = True
            self.inner.write_raw(BSU)

    def flush(self) -> None:
        if self._open:
            self._open = False
            self.inner.write_raw(ESU)
        self.inner.flush()

    def disable(self) -> None:
        was_active = self.enabled or self._open
        self.enabled = False
        self._open = False
        if was_active:
            self.inner.write_raw(ESU)

    def __getattr__(self, name: str) -> object:
        if name == "inner":                 # 還沒設 inner（copy／pickle 先建空物件再查屬性）：不要自己呼叫自己
            raise AttributeError(name)
        return getattr(self.inner, name)

    if not TYPE_CHECKING:
        @property
        def __class__(self) -> type:
            """isinstance(output, Windows10_Output) 對包裝也成立。prompt_toolkit 的 Windows 滑鼠事件（Keys.WindowsMouseEvent，
            舊式主控台視窗裡真正的滑鼠記錄）用 isinstance 判斷輸出的種類，不成立就當作沒有處理器：包了之後滑鼠會整個失效。
            isinstance(output, SyncOutput) 仍然成立（isinstance 先看 type(output)）。"""
            return type(self.inner)


REGIONAL_INDICATORS = range(0x1F1E6, 0x1F200)     # 國旗由兩個區域指示符號組成（🇹🇼 = U+1F1F9 U+1F1FC）


def flag_cells(env: Mapping[str, str] | None = None, platform: str | None = None) -> int | None:
    """只有 Windows 上的 VS Code（經過 ConPTY）實測過：
    其他 Emoji 的寬度它和 prompt_toolkit 都一致，只有國旗不同。"""
    env = env_copy() if env is None else env
    value = env.get("PENNA_FLAG_WIDTH", "").strip()
    if value in ("2", "4"):
        return int(value)
    on_windows = (sys.platform if platform is None else platform) == "win32"
    return 2 if on_windows and env.get("TERM_PROGRAM") == "vscode" else None


def set_flag_cells(cells: int) -> None:
    """兩層快取都要清掉：字寬快取也存了含這些字元的字串總寬，畫面的 Char 快取存了每個字的寬度。"""
    from prompt_toolkit.layout import screen as pt_screen
    from prompt_toolkit.utils import _CHAR_SIZES_CACHE

    width = cells // 2
    if all(_CHAR_SIZES_CACHE.get(chr(cp)) == width for cp in REGIONAL_INDICATORS):
        return
    _CHAR_SIZES_CACHE.clear()
    _CHAR_SIZES_CACHE.update({chr(cp): width for cp in REGIONAL_INDICATORS})
    pt_screen._CHAR_CACHE.clear()


# 序列的切法和 prompt_toolkit 的 ANSI 解析器一模一樣：它吃掉的換行這裡也不當作換行
_TOKEN = re.compile(r"\x1b\[([0-9;]*)m|\n|\x1b(?:\[([0-9;]*)(.?)|.?)", re.S)
MAX_ACTIVE = 32


def split_raw_lines(text: str) -> list[str]:
    if "\x1b" not in text:
        return text.split("\n")
    out: list[str] = []
    active: dict[str, None] = {}
    start, end, prefix = 0, len(text), ""
    for m in _TOKEN.finditer(text):
        params = m[1]
        if params is not None:
            if _is_sgr_reset(params):
                if active:
                    active.clear()
            else:
                tok = m[0]
                active.pop(tok, None)
                active[tok] = None
                if len(active) > MAX_ACTIVE:
                    del active[next(iter(active))]
        elif m[0] == "\n":
            out.append(_piece(prefix, text[start:m.start()], active))
            start, prefix = m.end(), "".join(active)
        elif m[3] == "" or m[0] == "\x1b":
            end = m.start()
            break
    out.append(_piece(prefix, text[start:end], active))
    return out


def _is_sgr_reset(params: str) -> bool:
    return not params.strip("0;")


def _piece(prefix: str, body: str, active: dict[str, None]) -> str:
    if not body:
        return ""
    return prefix + body + RESET if active else prefix + body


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


def _fix_escape(m: re.Match[str]) -> str:
    link, n = m.group(1), m.group(2)
    if isinstance(link, str):
        return link + "\x1b\\"          # 收尾字元統一成 ST：BEL 是控制字元，下一步會被丟掉
    if not isinstance(n, str):
        return ""
    return " " * min(int(n.split(";", 1)[0] or 0), 9999)


def _close_link(raw: str) -> str:
    found = _LINK.findall(raw) if "\x1b]8;" in raw else None
    return raw + _LINK_CLOSE if found and found[-1] else raw


def replay_text(raws: Iterable[str]) -> str:
    lines = [_close_link(r) for r in raws]
    if not lines:
        return ""
    return _CONTROL.sub("", _ESC_SEQ.sub(_fix_escape, "\r\n".join(lines) + "\r\n"))


_SAVED_CODE_PAGES: dict[str, int] = {}


def setup_windows_console() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        if not _SAVED_CODE_PAGES:
            _SAVED_CODE_PAGES.update(input=int(k32.GetConsoleCP()), output=int(k32.GetConsoleOutputCP()))
        k32.SetConsoleOutputCP(65001)
        k32.SetConsoleCP(65001)
        # Re-enable CTRL_C_EVENT if a parent wrapper (e.g. Git Bash / MSYS2) inherited SetConsoleCtrlHandler(NULL, TRUE).
        k32.SetConsoleCtrlHandler(None, False)
    except (OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            pass


def flush_stdio() -> None:
    """安全 flush stdout 與 stderr（os._exit 前呼叫，避免緩衝區遺失）。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.flush()
        except (OSError, ValueError):
            pass


def restore_windows_console() -> None:
    """把主控台的輸入／輸出 code page 還原成 setup_windows_console 之前的值；可重複呼叫，非 Windows 不做事。"""
    saved = dict(_SAVED_CODE_PAGES)
    _SAVED_CODE_PAGES.clear()
    if sys.platform != "win32" or not saved:
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        if saved.get("input"):
            k32.SetConsoleCP(saved["input"])
        if saved.get("output"):
            k32.SetConsoleOutputCP(saved["output"])
    except (OSError, AttributeError):
        pass
