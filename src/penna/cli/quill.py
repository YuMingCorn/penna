"""penna 的羽毛筆圖示（靜態）。

18x18 半格方塊圖案（每兩列像素疊成一列終端機字元：上半格前景色、下半格背景色，
總高 9 列，剛好對齊啟動畫面右側的資訊區塊）。羽片沿筆身軸線做 24-bit 連續漸層
（冰青 → 天藍 → 靛紫 → 玫粉），搭配發光羽軸、白金套環與金色筆尖；
終端機印不出半格方塊（例如舊版 cmd 的 cp950）時自動退回 ASCII 版。
"""

from __future__ import annotations

from rich.style import Style
from rich.text import Text

from .theme import Stops, current_theme

# 固定色（套環與筆尖）；羽片 H/F/E/Q 走目前主題的連續漸層（cli/theme.py 的各組 stops）
PALETTE: dict[str, str] = {
    "S": "#f8fafc",   # 白金套環亮面
    "M": "#cbd5e1",   # 白金套環
    "D": "#64748b",   # 白金套環陰影
    "W": "#fef9c3",   # 金色筆尖反光
    "G": "#facc15",   # 金色筆尖
    "A": "#d97706",   # 金色筆尖陰影
}

QUILL = (
    ".FHH..............",
    "FQFFHH............",
    "EFFQFFHH..........",
    "EEFFFQFFH.........",
    "..EFFFQFFH........",
    "..EFFFFQFFH.......",
    "..EEFFFFQFFH......",
    "....EEFFFQFF......",
    "....EFFFFQFFH.....",
    ".....EEFFFQFF.....",
    "......EEFFQFFH....",
    "........EFFQFF....",
    "..........EMSS....",
    "............DMS...",
    ".............AGW..",
    "..............AGG.",
    "................GW",
    ".................G",
)

ASCII_QUILL = """\
        __
      ,' /
    ,'  /
  ,'  ,'
 /_,-'
//"""

_BLOCKS = "▀▄█"


def _sample_gradient(stops: Stops, t: float) -> str:
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            u = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            r = round(c0[0] + (c1[0] - c0[0]) * u)
            g = round(c0[1] + (c1[1] - c0[1]) * u)
            b = round(c0[2] + (c1[2] - c0[2]) * u)
            return f"#{r:02x}{g:02x}{b:02x}"
    r, g, b = stops[-1][1]
    return f"#{r:02x}{g:02x}{b:02x}"


def _pixel_color(ch: str, x: int, y: int, width: int, height: int,
                 roles: dict[str, Stops]) -> str | None:
    if ch == ".":
        return None
    stops = roles.get(ch)
    if stops is not None:
        denom = (width - 1) * 0.55 + (height - 1) * 0.45
        t_axis = (x * 0.55 + y * 0.45) / denom
        t_vane = (t_axis - 0.06) / 0.62
        return _sample_gradient(stops, t_vane)
    return PALETTE.get(ch)


def _half_blocks() -> Text:
    t = current_theme()
    roles: dict[str, Stops] = {
        "H": t.highlight_stops,
        "F": t.vane_stops,
        "E": t.shadow_stops,
        "Q": t.rachis_stops,
    }
    text = Text(no_wrap=True)
    height = len(QUILL)
    width = len(QUILL[0])
    for y in range(0, height, 2):
        for x, (top, bottom) in enumerate(zip(QUILL[y], QUILL[y + 1])):
            fg = _pixel_color(top, x, y, width, height, roles)
            bg = _pixel_color(bottom, x, y + 1, width, height, roles)
            if fg is None and bg is None:
                text.append(" ")
            elif bg is None:
                text.append("▀", Style(color=fg))
            elif fg is None:
                text.append("▄", Style(color=bg))
            elif fg == bg:
                text.append("█", Style(color=fg))
            else:
                text.append("▀", Style(color=fg, bgcolor=bg))
        if y + 2 < height:
            text.append("\n")
    return text


def quill(encoding: str | None, ascii_style: str = "") -> Text:
    """羽毛筆圖示；encoding 印不出半格方塊時回傳 ASCII 版（套用 ascii_style）。"""
    try:
        _BLOCKS.encode(encoding or "utf-8")
    except (UnicodeEncodeError, LookupError):
        return Text(ASCII_QUILL, style=ascii_style, no_wrap=True)
    return _half_blocks()
