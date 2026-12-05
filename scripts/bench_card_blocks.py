"""量對話紀錄區塊（Transcript.put_block）的成本：一萬行歷史、換掉靠近結尾的卡片，以及換完之後的 view()。

用法：python scripts/bench_card_blocks.py [重複次數]
每次重複都新建一份對話紀錄，跟著底部與捲在中間各量一輪；每輪交錯換大、換小，印每個操作的 P50／P95／最大值（毫秒）。
只量行程內的函式呼叫（不含 Rich 轉 ANSI 與畫面繪製）；結果取決於換行的行數與畫面高度，和歷史長度無關。
"""

from __future__ import annotations

import statistics
import sys
import time

from penna.cli.screen import Transcript

HISTORY = 10_000
ROUNDS = 2_000


def card(i: int, size: int) -> str:
    return "".join(f"\x1b[32m⏺ \x1b[0mRead(f{i}.py)\n" if n == 0 else f"    結果行 {n} " + "x" * 40 + "\n"
                   for n in range(size))


def run(scrolled: bool) -> tuple[list[float], list[float]]:
    t = Transcript(max_lines=HISTORY * 2, width=80, height=40)
    t.write("".join(f"歷史 {i} 中文 {'y' * (i % 90)}\n" for i in range(HISTORY)))
    for i in range(5):
        t.put_block(f"c{i}", card(i, 6))
    if scrolled:
        t.scroll(HISTORY // 2)
    t.view()
    puts, views = [], []
    for n in range(ROUNDS):
        key = f"c{n % 5}"
        size = 6 if n % 2 else 30
        text = card(n % 5, size)
        t0 = time.perf_counter()
        t.put_block(key, text)
        t1 = time.perf_counter()
        t.view()
        t2 = time.perf_counter()
        puts.append((t1 - t0) * 1000)
        views.append((t2 - t1) * 1000)
    return puts, views


def p(values: list[float], q: float) -> float:
    return statistics.quantiles(values, n=100)[int(q) - 1]


def main() -> None:
    repeats = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    for scrolled in (False, True):
        for r in range(repeats):
            puts, views = run(scrolled)
            print(f"{'捲在中間' if scrolled else '跟著底部'} 第 {r + 1}/{repeats} 輪：put_block P50 {p(puts, 50):.3f} P95 {p(puts, 95):.3f} "
                  f"max {max(puts):.3f} ms；view P50 {p(views, 50):.3f} P95 {p(views, 95):.3f} max {max(views):.3f} ms")


if __name__ == "__main__":
    main()
