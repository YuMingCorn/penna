"""啟動畫面（`banner.py`）的渲染測試。

守三件事：
1. 兩欄資訊的**對齊**——全形中文 label 不會把值推到錯位（這是 #6 把排版交給
   `render.kv_table` 的主要理由；舊寫法用字串 padding 會跑）。
2. **字元降級**——印不出半格方塊的終端機（舊 cmd 的 cp950、ascii）羽毛筆換 ASCII 版。
3. **樣式層共用**——主色取自 `theme.py`，兩欄表格取自 `render.py`，banner 不另做一套。

輸出寫到記憶體再比字串：`force_terminal=False` 時 Rich 不插 ANSI，比對穩定。
注意 StringIO 的 `encoding` 只影響 `Console.encoding`（也就是 `can_print`/`quill` 的判斷），
Rich 寫 StringIO 時不會真的編碼，所以這裡不會看到 `?` 取代字元。
"""

from __future__ import annotations

import io

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.panel import Panel

from penna.cli import banner
from penna.cli import render as render_mod
from penna.cli.theme import current_theme

_ALIVE: list[Console] = []


def make_console(encoding: str | None = None, *, width: int = 100) -> Console:
    """聲明該編碼的 StringIO 子類別（Console.encoding 讀 file.encoding），
    藉此模擬印不出方塊字元的終端機。與 test_render.py 同一招。"""
    buf = io.StringIO() if encoding is None else type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    console = Console(file=buf, width=width, force_terminal=False)
    _ALIVE.append(console)
    return console


def out(console: Console) -> str:
    return console.file.getvalue()


@pytest.fixture(autouse=True)
def _clean_glyph_cache(monkeypatch):
    """can_print() 的快取每個測試換一張乾淨表，避免測試之間互相影響。"""
    monkeypatch.setattr(render_mod, "_PRINTABLE_BY_ENCODING_AND_CHAR", {})
    _ALIVE.clear()
    yield
    _ALIVE.clear()


WELCOME_KW = dict(version="0.8.0", model="qwen-coder", base_url="http://10.0.0.5:8080/v1",
                  context_tokens=204_800, workdir="repo", mode="default", shell="bash",
                  session_id="20261201-101500-ab12cd")


def render_welcome(console: Console, **over) -> str:
    kw = dict(WELCOME_KW)
    kw.update(over)
    console.print(banner.welcome(encoding=console.encoding, **kw))
    return out(console)


def value_col(text: str, label: str, value: str) -> int:
    """label 那行裡 value 的**顯示寬度**起點（Rich 按 cell 排版，全形字算 2 格，
    所以不能用字元索引，要用 cell_len）。"""
    for line in text.splitlines():
        if label in line and value in line:
            return cell_len(line[:line.index(value)])
    raise AssertionError(f"輸出找不到 {label!r} / {value!r}：\n{text}")


# ---- A. 內容：啟動畫面要讓人看到這會話的關鍵設定 -------------------------

def test_welcome_shows_head_and_every_setting():
    t = render_welcome(make_console())
    assert "Welcome to" in t and "penna" in t and "v0.8.0" in t
    for label, value in (("模型", "qwen-coder"), ("Shell", "bash"),
                         ("服務", "http://10.0.0.5:8080/v1"), ("上下文", "200k tokens"),
                         ("工作目錄", "repo"), ("權限模式", "default"),
                         ("對話", "20261201-101500-ab12cd")):
        assert label in t and value in t, f"{label} / {value}"


def test_welcome_lists_the_tips_line():
    t = render_welcome(make_console())
    for tip in ("/help", "/mode", "Ctrl-C", "Ctrl-D"):
        assert tip in t


def test_resumed_session_is_marked_with_message_count():
    t = render_welcome(make_console(), resumed_messages=42)
    assert "接續" in t and "42" in t


def test_fresh_session_has_no_resume_marker():
    assert "接續" not in render_welcome(make_console())


def test_shell_row_is_optional():
    """CLI 沒給 shell 時這列的值是空字串，不該把其他列推歪。"""
    t = render_welcome(make_console(), shell="")
    cols = {value_col(t, "模型", "qwen-coder"), value_col(t, "上下文", "200k tokens"),
            value_col(t, "權限模式", "default")}
    assert len(cols) == 1


# ---- B. 對齊：全形中文 label 不能把值推歪（#6 的核心訴求）---------------

def test_full_width_labels_keep_values_in_one_column():
    """label 有全形也有半形（模型／權限模式／Shell），值必須落在同一欄。"""
    t = render_welcome(make_console())
    cols = {
        value_col(t, "模型", "qwen-coder"),
        value_col(t, "Shell", "bash"),
        value_col(t, "上下文", "200k tokens"),
        value_col(t, "權限模式", "default"),
    }
    assert len(cols) == 1, f"兩欄沒對齊：{sorted(cols)}"


def test_long_workdir_does_not_break_the_other_rows():
    """工作目錄很長時 Rich 會折行（overflow=fold），其他列的對齊不能跟著歪。"""
    t = render_welcome(make_console(), workdir="D:\\very\\long\\path\\to\\the\\project\\repo\\sub")
    cols = {value_col(t, "模型", "qwen-coder"), value_col(t, "權限模式", "default")}
    assert len(cols) == 1


# ---- C. 字元降級 --------------------------------------------------------

BLOCK_MARK, ASCII_MARK = "▀", "/_,-'"


@pytest.mark.parametrize("encoding,logo_marker", [
    (None, BLOCK_MARK),     # 印得出半格方塊：彩色羽毛筆
    ("ascii", ASCII_MARK),
    ("big5", ASCII_MARK),
    ("cp950", ASCII_MARK),  # cp950 有 █ 與 ▄，但沒有 ▀，所以也要改用 ASCII 版
    ("cp1252", ASCII_MARK),
])
def test_logo_falls_back_with_the_console_encoding(encoding, logo_marker):
    t = render_welcome(make_console(encoding))
    assert logo_marker in t
    other = ASCII_MARK if logo_marker == BLOCK_MARK else BLOCK_MARK
    assert other not in t


def test_head_and_tips_glyphs_fall_back_too():
    """框裡的 ✻ 與 tips 的 · 也要走 render.safe()：不處理的話真實 cp950/ascii 終端機
    下 print_welcome 會 UnicodeEncodeError，整個啟動畫面崩掉（曾發生過）。"""
    for encoding, head_mark in (("ascii", "*"), ("cp950", "*"), (None, "✻")):
        t = render_welcome(make_console(encoding))
        assert head_mark in t
        assert ("✻" not in t) is (head_mark != "✻")


def test_print_welcome_survives_a_cp950_stream():
    """真正的防崩潰測試：Console 接到一個真的 cp950 串流（Rich 會真的編碼，
    漏掉任何一個降級字元就拋 UnicodeEncodeError）。cp950 是 Windows cmd 的常見編碼：
    中文與框線／· 都有，唯獨 ✻ 沒有——正是之前啟動就崩潰的那個組合。"""
    sink = io.TextIOWrapper(io.BytesIO(), encoding="cp950", newline="")
    c = Console(file=sink, width=80, force_terminal=False)
    banner.print_welcome(c, version="0.8.0", model="m", base_url="http://x/v1",
                         context_tokens=8192, workdir="repo", mode="plan", session_id="s1")
    c.file.flush()
    written = sink.buffer.getvalue().decode("cp950")
    assert "Welcome to penna" in written and "工作目錄" in written
    assert "✻" not in written and "*" in written


# ---- D. 樣式層共用：主色來自 cli/theme.py，兩欄表格來自 render.py ----------------------

def test_the_default_theme_accent_is_the_shared_style_layer_color():
    assert current_theme().accent == "#38bdf8"


def test_welcome_panel_border_uses_the_theme_accent():
    p = banner.welcome(encoding="utf-8", version="1", model="m", base_url="http://x",
                       context_tokens=1000, workdir="w", mode="default", session_id="s")
    assert isinstance(p, Panel)
    assert p.border_style == current_theme().accent


def test_welcome_layouts_its_rows_with_the_shared_kv_table(monkeypatch):
    """排版必須交給 render.kv_table，不是在 banner 裡另做一套 padding。"""
    calls: list[list] = []
    real = render_mod.kv_table

    def spy(rows, **kw):
        calls.append(list(rows))
        return real(rows, **kw)

    monkeypatch.setattr(banner, "kv_table", spy)
    render_welcome(make_console())
    assert len(calls) == 1
    assert [k for k, _ in calls[0]] == ["模型", "Shell", "服務", "上下文", "工作目錄", "權限模式", "對話"]


def test_print_welcome_passes_the_console_encoding_to_the_logo():
    c = make_console("ascii")
    banner.print_welcome(c, version="0.8.0", model="m", base_url="http://x/v1",
                         context_tokens=8192, workdir="repo", mode="plan", session_id="s1")
    t = out(c)
    assert ASCII_MARK in t and BLOCK_MARK not in t
    assert "8k tokens" in t and "plan" in t


# ---- E. 數字格式 --------------------------------------------------------

@pytest.mark.parametrize("n,expect", [
    (0, "0"),
    (1023, "1,023"),
    (1024, "1k"),
    (204_800, "200k"),
    (1536, "1,536"),          # 不是 1024 的整數倍 → 用千分位，不硬湊 k
])
def test_fmt_tokens(n, expect):
    assert banner._fmt_tokens(n) == expect


def test_fmt_tokens_is_1024_based_unlike_render_fmt_k():
    """注意：啟動畫面用 1024 制，/status 與 /usage 的 render.fmt_k 用 1000 制。
    同一個 256k 視窗兩處顯示不同（250k vs 256.0k）——現況如實記錄，待統一（任務 #39）。"""
    assert banner._fmt_tokens(256_000) == "250k"
    assert render_mod.fmt_k(256_000) == "256.0k"
