"""penna 全螢幕介面的真實示範：Rich 印出 ANSI 文字 → TranscriptSink → Transcript（換行、捲動）。

真的部分：penna.cli.screen.FullScreen、它的 Rich Console、TranscriptSink、Transcript，全部是 src/ 裡的程式碼。
替身部分：鍵盤輸入用 prompt_toolkit 的 pipe input，畫面輸出用 DummyOutput，所以不需要真的終端機，
也不啟動 Application 的事件迴圈（只看資料怎麼流進對話紀錄）。

執行：.venv/Scripts/python.exe docs/penna-tui-engine-demo.py
"""

from __future__ import annotations

import io
import sys

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli.screen import FullScreen

sys.stdout.reconfigure(encoding="utf-8")


def show_rows(rows) -> None:
    for i, row in enumerate(rows):
        text = "".join(t for _, t in row)
        print(f"    列 {i:>2} │{text}")


def step(title: str) -> None:
    print(f"\n=== {title} ===")


with create_pipe_input() as pipe:
    screen = FullScreen(input=pipe, output=DummyOutput())
    size = screen.output.get_size()
    print(f"DummyOutput 回報的終端機大小：{size.columns} 欄 × {size.rows} 列")

    # 1. Rich 把一行帶樣式的文字變成 ANSI 跳脫序列
    step("1. Rich 產生 ANSI 文字")
    line = Text()
    line.append("⏺ ", style="#38bdf8")
    line.append("Read", style="bold")
    line.append("(src/penna/cli/screen.py)")
    probe = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", legacy_windows=False,
                    highlight=False, width=80)
    probe.print(line)
    print("  Rich 寫進檔案物件的原始字串：")
    print("   ", repr(probe.file.getvalue()))

    # 2. 同一行交給 FullScreen 的 console：它的檔案物件是 TranscriptSink
    step("2. TranscriptSink 收到 ANSI，Transcript 解析成 prompt_toolkit 樣式片段")
    print(f"  screen.console.file 的型別：{type(screen.console.file).__name__}")
    screen.console.print(line)
    print("  對話紀錄的第一個邏輯行（樣式, 文字）：")
    for frag in screen.transcript.logical_lines()[0]:
        print("   ", frag)

    # 3. 換行由 Transcript 自己算，全形字佔 2 欄
    step("3. 把寬度縮成 20 欄，同一份邏輯行重新換行")
    screen.console.print("全螢幕介面的對話紀錄自己算換行，中文字一個佔兩欄。")
    screen.resize(20, 6)
    rows = screen.transcript.view()
    print(f"  邏輯行 {len(screen.transcript.logical_lines())} 行，換行後 {len(rows)} 列：")
    show_rows(rows)

    # 4. 捲動位置記成「錨點」：畫面最上面那一列是第幾個邏輯行的第幾列
    step("4. 寫 30 行，往上捲 5 列，再寫 3 行")
    for i in range(1, 31):
        screen.console.print(f"輸出第 {i} 行")
    screen.scroll(5)
    print(f"  捲動後 at_bottom = {screen.transcript.at_bottom()}，錨點 = {screen.transcript.anchor}，"
          f"第 {screen.transcript.position()[0]} / {screen.transcript.position()[1]} 行，畫面顯示：")
    show_rows(screen.transcript.view())
    for i in range(31, 34):
        screen.console.print(f"輸出第 {i} 行")
    print(f"  新輸出 3 行後錨點 = {screen.transcript.anchor}（沒變），畫面仍停在原處：")
    show_rows(screen.transcript.view())
    screen.transcript.scroll_to_bottom()
    print(f"  捲回底部 at_bottom = {screen.transcript.at_bottom()}，錨點 = {screen.transcript.anchor}，畫面跟著最新輸出：")
    show_rows(screen.transcript.view())
