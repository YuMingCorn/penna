"""penna 的羽毛筆圖示（靜態）。

設計原稿在 docs/penna-ui/penna_ui.py（四種主題、四種狀態的動畫）；這裡只留啟動畫面用的部分：
obsidian 配色與 idle 狀態的 16x16 圖案。每兩列像素疊成一列終端機字元（上半格前景色、下半格背景色），
所以圖示高 8 列。終端機印不出半格方塊（例如舊版 cmd 的 cp950）時改用 ASCII 版。
"""

from __future__ import annotations

from rich.style import Style
from rich.text import Text

# 圖案裡每個字母對應一個顏色；"." 是透明
PALETTE: dict[str, str] = {
    "F": "#3e4a5e",   # 羽片
    "E": "#263042",   # 羽片陰影
    "H": "#7686a0",   # 羽片亮邊
    "Q": "#bac8de",   # 羽軸
    "S": "#ecf2f8",   # 金屬套亮面
    "M": "#94a3b8",   # 金屬套
    "D": "#4a586e",   # 金屬套陰影
    "G": "#facc15",   # 金色筆尖
    "A": "#c48408",   # 筆尖陰影
    "W": "#ffffff",   # 反光
}

QUILL = (
    "...........HHFF.",
    ".........HHFFQF.",
    "........HFFQFEE.",
    "........FFQFFEE.",
    ".......HFFQFFEE.",
    "......HFFQFFEE..",
    "......FFQFFE....",
    ".....HFWSFFE....",
    ".....FSMSFE.....",
    "....FSMDE.......",
    "....SMD.........",
    "...SMD..........",
    "...MD...........",
    "..WGA...........",
    ".GGA............",
    ".G..............",
)

ASCII_QUILL = """\
        __
      ,' /
    ,'  /
  ,'  ,'
 /_,-'
//"""

_BLOCKS = "▀▄█"


def _half_blocks() -> Text:
    text = Text(no_wrap=True)
    for y in range(0, len(QUILL), 2):
        for top, bottom in zip(QUILL[y], QUILL[y + 1]):
            fg, bg = PALETTE.get(top), PALETTE.get(bottom)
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
        if y + 2 < len(QUILL):
            text.append("\n")
    return text


def quill(encoding: str | None, ascii_style: str = "") -> Text:
    """羽毛筆圖示；encoding 印不出半格方塊時回傳 ASCII 版（套用 ascii_style）。"""
    try:
        _BLOCKS.encode(encoding or "utf-8")
    except (UnicodeEncodeError, LookupError):
        return Text(ASCII_QUILL, style=ascii_style, no_wrap=True)
    return _half_blocks()
