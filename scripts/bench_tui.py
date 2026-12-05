#!/usr/bin/env python
"""penna 全螢幕介面的壓測：Phase 0 量基準，Phase 1 之後用同一支腳本重跑對照。

    python scripts/bench_tui.py micro       in-process：(a) Rich 產生輸出、(b) 樣式解析、(c) Transcript 換行／切片／寫入
    python scripts/bench_tui.py render      in-process：真的跑 FullScreen（pipe 輸入、寫進記憶體的 VT100 輸出），量 (d) 單幀
    python scripts/bench_tui.py conpty      Windows：同 render 的工作量，但在 ConPTY 子行程裡用真的輸出與鍵盤輸入
    python scripts/bench_tui.py startup     ConPTY：行程啟動到第一幀 after_render（penna.exe、python -m penna、下限程式）
    python scripts/bench_tui.py importtime  首幀前的 -X importtime 排行與同步 I/O／子行程清單（在 ConPTY 子行程裡量）
    python scripts/bench_tui.py probe       在你自己的終端機裡跑：問它支不支援 DEC 2026 同步輸出
    python scripts/bench_tui.py conpty-exit ConPTY：正常 close、取消 task、app.exit(exception=) 三種結束方式，驗證主機位元組的結尾還原好了
    python scripts/bench_tui.py all --out internal/bench/tui-baseline.json

切點只掛在改版後仍存在的介面：Console.print、Transcript.write／view／resize、
Application.before_render／after_render、Output.flush。不改 src/ 的任何程式碼。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
PY = sys.executable
PENNA_EXE = Path(PY).with_name("penna.exe" if sys.platform == "win32" else "penna")

# ---- 統計 ----


def summary(samples_s: list[float]) -> dict:
    """秒 → 毫秒的 n、P50、P95、max、mean。樣本少於 20 個時 P95 就是接近最大值，報告要照實寫。"""
    if not samples_s:
        return {"n": 0}
    v = sorted(x * 1000 for x in samples_s)

    def q(p: float) -> float:
        return v[min(len(v) - 1, max(0, round(p * (len(v) - 1))))]

    return {"n": len(v), "p50": round(q(0.5), 4), "p95": round(q(0.95), 4), "max": round(v[-1], 4),
            "mean": round(statistics.fmean(v), 4)}


def timed(fn, *args, **kw):
    t = time.perf_counter()
    out = fn(*args, **kw)
    return time.perf_counter() - t, out


# ---- 語料：中英混排、Emoji、程式碼區塊、24-bit TrueColor ----

EN = ("the quick brown fox jumps over lazy dog render frame buffer transcript stream token viewport "
      "scroll resize latency cache wrap fragment style output terminal").split()
ZH = "對話紀錄串流換行捲動全形字寬度輸入框狀態列工具結果模型回覆中文混排測試效能閃爍終端機畫面"
EMOJI = ["😀", "🚀", "✅", "🧪", "👍🏽", "👩‍💻", "🇹🇼", "⚠️", "🔥", "🎉"]
CODE = ["def view(self) -> list[Fragments]:", "    need = self.height + self.offset",
        "    for j in range(last, -1, -1):", "        chunks.append(self._rows[j])  # 反向掃描",
        "    rows = [r for c in reversed(chunks) for r in c]", "    return rows[max(0, end - h):end]",
        "async def run(self) -> None:", "    await self.app.run_async(pre_run=pre_run)", "}"]


def _zh(rnd: random.Random, n: int) -> str:
    return "".join(rnd.choice(ZH) for _ in range(n))


def _mixed(rnd: random.Random, tokens: int) -> str:
    out = []
    for _ in range(tokens):
        k = rnd.random()
        out.append(_zh(rnd, rnd.randint(2, 6)) if k < 0.5 else rnd.choice(EMOJI) if k < 0.58 else rnd.choice(EN))
    return " ".join(out)


def _hex(rnd: random.Random) -> str:
    return f"#{rnd.randrange(256):02x}{rnd.randrange(256):02x}{rnd.randrange(256):02x}"


def corpus(n: int, seed: int = 7) -> list:
    """n 個 Rich Text，每個一個邏輯行。比例：英文 30%、中英混排 25%、Emoji 10%、程式碼區塊 20%、
    逐字不同色的 TrueColor 漸層 10%（片段合併幫不上忙的最壞情況）、300–900 字長段落 5%。"""
    from rich.text import Text

    rnd = random.Random(seed)
    items: list = []
    while len(items) < n:
        k = rnd.random()
        if k < 0.30:
            items.append(Text(" ".join(rnd.choice(EN) for _ in range(rnd.randint(8, 40)))))
        elif k < 0.55:
            items.append(Text(_mixed(rnd, rnd.randint(10, 40))))
        elif k < 0.65:
            items.append(Text(" ".join(rnd.choice(EMOJI) + rnd.choice(EN) for _ in range(rnd.randint(4, 20)))))
        elif k < 0.85:
            items.append(Text("```python", style="dim"))
            for _ in range(rnd.randint(3, 10)):
                t = Text()
                for word in rnd.choice(CODE).split(" "):
                    t.append(word + " ", style=f"{_hex(rnd)} on #1e1e1e")
                items.append(t)
            items.append(Text("```", style="dim"))
        elif k < 0.95:
            t = Text()
            for ch in _mixed(rnd, rnd.randint(8, 20))[:110]:
                t.append(ch, style=_hex(rnd))
            items.append(t)
        else:
            items.append(Text(_mixed(rnd, rnd.randint(120, 300))[:900], style="italic"))
    return items[:n]


def stream_chunks(n: int, seed: int = 11) -> list[str]:
    """串流用的 chunk：每段 2–12 字，中英混排加 Emoji，約每 80–200 字一個換行，偶爾一段程式碼。"""
    rnd = random.Random(seed)
    text_parts = []
    while sum(len(p) for p in text_parts) < n * 8:
        if rnd.random() < 0.1:
            text_parts.append("\n```\n" + "\n".join(rnd.choice(CODE) for _ in range(rnd.randint(2, 6))) + "\n```\n")
        else:
            text_parts.append(_mixed(rnd, rnd.randint(15, 45))[:rnd.randint(80, 200)] + "\n")
    text = "".join(text_parts)
    out, i = [], 0
    while len(out) < n and i < len(text):
        k = rnd.randint(2, 12)
        out.append(text[i:i + k])
        i += k
    return out


# ---- (a)(b)(c) in-process 微基準 ----


class _Collect:
    """Console 的檔案：收下這次 print 寫出的 ANSI 字串。"""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.parts: list[str] = []

    def write(self, s: str) -> int:
        self.parts.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def take(self) -> str:
        s = "".join(self.parts)
        self.parts.clear()
        return s


class _TranscriptFile(_Collect):
    """和 TranscriptSink 一樣：寫進來的文字直接進 Transcript.write（少了 FullScreen.write 的 invalidate）。"""

    def __init__(self, transcript) -> None:
        super().__init__()
        self.t = transcript

    def write(self, s: str) -> int:
        self.t.write(s)
        return len(s)


def _console(file, width: int = 120):
    from rich.console import Console

    return Console(file=file, force_terminal=True, color_system="truecolor", legacy_windows=False,
                   highlight=False, width=width, height=40)


def _to_bottom(t) -> None:
    """跳回底部。只用公開行為：新版有 scroll_to_bottom()，舊版用一個很大的負數捲動。"""
    f = getattr(t, "scroll_to_bottom", None)
    f() if f is not None else t.scroll(-10**9)


def _to_top(t) -> None:
    f = getattr(t, "scroll_to_top", None)
    f() if f is not None else t.scroll(10**9)


def _at_bottom(t) -> bool:
    f = getattr(t, "at_bottom", None)
    return f() if f is not None else t.offset == 0


def raw_store_memory(t, ansi_lines: list[str]) -> dict:
    """原始 ANSI 儲存（Transcript.raws）多佔多少記憶體。
    raws_getsizeof：raws 這個 list 加上「不和片段共用」的字串（沒有跳脫字元的行，片段的文字和原始字串是同一個物件，不重複算）。
    transcript_traced：tracemalloc 量同一批語料灌進一個新 Transcript 之後多出的位元組（含片段、行、raws），給比例用。"""
    import tracemalloc

    frag_ids = {id(text) for line in t.lines for _, text in line}
    own = [r for r in t.raws if id(r) not in frag_ids]
    raws_bytes = sys.getsizeof(t.raws) + sum(sys.getsizeof(r) for r in own)
    from penna.cli.screen import Transcript

    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    fresh = Transcript(max_lines=len(ansi_lines) + 10, width=120, height=40)
    for s in ansi_lines:
        fresh.write(s)
    traced = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    return {"lines": len(t.raws), "raws_getsizeof_mb": round(raws_bytes / 2**20, 2),
            "raw_chars_mb": round(sum(map(len, t.raws)) / 2**20, 2),
            "lines_sharing_text_with_fragments": len(t.raws) - len(own),
            "transcript_traced_mb": round(traced / 2**20, 2)}


def micro(lines: int = 10_000) -> dict:
    from rich.text import Text

    from penna.cli.screen import MAX_LINES, Transcript, ansi_fragments, wrap_fragments

    res: dict = {"lines": lines, "default_max_lines": MAX_LINES}
    items = corpus(lines)
    col = _Collect()
    con = _console(col)

    # (a) Rich：每個邏輯行一次 console.print（Renderer._line 的呼叫方式）
    a, ansi_lines = [], []
    for it in items:
        dt, _ = timed(con.print, it, soft_wrap=True)
        a.append(dt)
        ansi_lines.append(col.take())
    res["a_rich_print_line"] = summary(a)

    # (b) 樣式解析：ANSI 字串 → prompt_toolkit 片段（Transcript.write 裡的 ansi_fragments）
    b, frag_counts, char_counts = [], [], []
    for s in ansi_lines:
        dt, frags = timed(ansi_fragments, s)
        b.append(dt)
        frag_counts.append(len(frags))
        char_counts.append(sum(len(t) for _, t in frags))
    res["b_ansi_parse_line"] = summary(b)
    res["fragments_per_line"] = {"mean": round(statistics.fmean(frag_counts), 2), "max": max(frag_counts),
                                 "chars_per_fragment": round(sum(char_counts) / max(1, sum(frag_counts)), 2)}
    res["ansi_bytes_total"] = sum(len(s.encode()) for s in ansi_lines)

    # 串流 chunk 的 (a)(b)：Renderer._w 的呼叫方式
    chunks = stream_chunks(5000)
    a2, b2 = [], []
    for ch in chunks:
        dt, _ = timed(con.print, Text(ch), end="", soft_wrap=True)
        a2.append(dt)
        dt, _ = timed(ansi_fragments, col.take())
        b2.append(dt)
    res["a_rich_print_chunk"] = summary(a2)
    res["b_ansi_parse_chunk"] = summary(b2)

    # (c) Transcript：10,000 行歷史（上限放到 lines+10，否則被預設的 MAX_LINES 裁掉）
    t = Transcript(max_lines=lines + 10, width=120, height=40)
    w = []
    for s in ansi_lines:
        dt, _ = timed(t.write, s)
        w.append(dt)
    res["c_write_line_fill"] = summary(w)
    logical = t.logical_lines()
    assert len(logical) == lines, "語料沒有全部寫進對話紀錄"
    total_rows = sum(len(wrap_fragments(list(line), 120)) for line in logical)   # 壓測自己算，不用 Transcript 的內部欄位
    res["rows_at_120"] = total_rows

    # 離開全螢幕的重印：每行寫入時保留的原始 ANSI 過濾後接成一整段（之後只剩一次 write_raw）。舊版沒有 replay_text，就略過
    if hasattr(t, "replay_text"):
        res["c_replay_text_10k"] = summary([timed(t.replay_text)[0] for _ in range(7)])
        res["c_replay_text_bytes"] = len(t.replay_text())
        res["raw_store_memory"] = raw_store_memory(t, ansi_lines)

    rnd = random.Random(3)
    res["c_view_tail"] = summary([timed(t.view)[0] for _ in range(2000)])
    # 隨機捲動位置：從底部往上捲 k 列（k 在整段歷史裡均勻分布），只計 view() 的時間
    scroll = []
    for _ in range(2000):
        _to_bottom(t)
        t.scroll(rnd.randint(0, max(0, total_rows - t.height)))
        scroll.append(timed(t.view)[0])
    res["c_view_scroll_random"] = summary(scroll)
    # 捲動本身的成本（按鍵處理在 before_render 之前，幀時間量不到它）：PgUp 一頁＋view、滾輪 3 列＋view
    page, wheel = [], []
    for _ in range(1000):
        _to_bottom(t)
        t.scroll(rnd.randint(0, max(0, total_rows - 2 * t.height)))
        page.append(timed(lambda: (t.scroll(t.height - 1), t.view()))[0])
        wheel.append(timed(lambda: (t.scroll(3), t.view()))[0])
    res["c_scroll_page_view_warm"] = summary(page)
    res["c_scroll_wheel_view_warm"] = summary(wheel)
    res["c_jump_top_view"] = summary([timed(lambda: (_to_bottom(t), _to_top(t), t.view()))[0] for _ in range(20)])
    res["c_view_top"] = summary([timed(t.view)[0] for _ in range(50)])
    res["c_jump_bottom_view"] = summary([timed(lambda: (_to_top(t), _to_bottom(t), t.view()))[0] for _ in range(20)])
    _to_bottom(t)

    # Resize：create_content 先 resize() 再 view()；寬度改變那一幀全量重排
    rs = {}
    for width in [80, 60, 120, 100] * 3:
        dt, _ = timed(t.resize, width, 40)
        dv, rows = timed(t.view)
        assert len(rows) == 40
        rs.setdefault(str(width), []).append(dt + dv)
    res["c_resize_frame_by_width"] = {k: summary(v) for k, v in rs.items()}
    res["c_resize_frame_all"] = summary([x for v in rs.values() for x in v])
    # 改寬之後立刻往上翻頁（換行快取還是舊寬度的，冷）：每次換一個寬度，從底部連按 5 次 PgUp
    cold = []
    for width in [80, 60, 120, 100] * 3:
        t.resize(width, 40)
        _to_bottom(t)
        for _ in range(5):
            cold.append(timed(lambda: (t.scroll(t.height - 1), t.view()))[0])
    res["c_scroll_page_view_cold_after_resize"] = summary(cold)
    t.resize(120, 40)
    _to_bottom(t)

    # 串流 chunk 走完整條管線：console.print → Transcript.write（10k 行歷史在上面）
    con_t = _console(_TranscriptFile(t))
    e2e = [timed(con_t.print, Text(ch), end="", soft_wrap=True)[0] for ch in chunks[:3000]]
    res["e2e_chunk_print_to_transcript"] = summary(e2e)

    # 滿載：預設上限 5000 行，之後每次寫入都裁掉最舊的一行
    full = Transcript(width=120, height=40)
    for s in ansi_lines[:MAX_LINES]:
        full.write(s)
    res["c_write_line_at_cap"] = summary([timed(full.write, s)[0] for s in ansi_lines[MAX_LINES:MAX_LINES + 2000]])

    # 一次寫入一大段（Rich 印整份檔案或長 diff 時就是一次 write）：同樣式的長段落不能是平方成本
    block = "".join(f"line {i:05d} " + "x" * 68 + "\n" for i in range(4000))
    res["c_write_block_4000_lines_once"] = summary(
        [timed(Transcript(max_lines=5000, width=120, height=40).write, block)[0] for _ in range(5)])

    # 單一未換行長段落持續串流：每個 chunk 都重排整條邏輯行
    long_t = Transcript(width=120, height=40)
    con_l = _console(_TranscriptFile(long_t))
    rnd = random.Random(5)
    para = _mixed(rnd, 6000).replace("\n", " ")[:20_000]
    buckets: dict[str, list[float]] = {}
    pos = 0
    while pos < len(para):
        piece = para[pos:pos + 4]
        dt, _ = timed(con_l.print, Text(piece), end="", soft_wrap=True)
        key = "0-1k" if pos < 1000 else "1k-5k" if pos < 5000 else "5k-10k" if pos < 10_000 else "10k-20k"
        buckets.setdefault(key, []).append(dt)
        pos += 4
    res["e2e_longline_chunk_by_length"] = {k: summary(v) for k, v in buckets.items()}

    # 狀態列：status_line 組字＋Rich capture＋ANSI 解析（FullScreen._status_fragments 的成本，不含 status_fn 的資料來源）
    from penna.cli.render import status_line
    from penna.cli.tui_state import Activity, idle
    from penna.context.compact import estimate_tokens

    scon = _console(io.StringIO())
    usage = {"prompt_tokens": 12_400, "completion_tokens": 3_100, "turns": 7}

    def status_once():
        text = status_line(scon, task_bits=None, usage=usage, ctx_tokens=23_000, window=128_000)
        with scon.capture() as cap:
            scon.print(text, end="", soft_wrap=True)
        return ansi_fragments(cap.get())

    res["status_bar_render"] = summary([timed(status_once)[0] for _ in range(500)])
    msgs = _fake_messages(200)
    res["status_context_estimate_200msgs"] = summary([timed(estimate_tokens, msgs)[0] for _ in range(20)])
    res["status_context_estimate_bytes"] = sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)
    return res


def _fake_messages(n: int, seed: int = 9) -> list[dict]:
    """狀態列的 context_estimate 每次走過整段對話：用 n 則、平均約 2KB 的訊息模擬長對話。"""
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        role = ("user", "assistant", "tool")[i % 3]
        out.append({"role": role, "content": _mixed(rnd, rnd.randint(100, 500))})
    return out


# ---- (d) 真的跑 FullScreen：串流、打字、捲動、Resize、閒置 ----

TIMELINE = {"warm": (0.0, 1.0), "stream": (1.0, 7.0), "stream_resize": (7.0, 9.0), "cooldown": (9.0, 10.0),
            "idle": (10.0, 20.0)}
SCROLL_AT = (4.0, 5.0)        # 串流中往上捲（PageUp×3），5.0 秒時 PageDown×3 回到底部
RESIZE_COLS = [80, 60, 120, 100]


def phase_of(t: float) -> str:
    for name, (a, b) in TIMELINE.items():
        if a <= t < b:
            return name
    return "after"


class _NullOut:
    """記憶體裡的終端機：只數位元組。沒有 buffer 屬性，flush_stdout 直接呼叫 write(str)。"""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.bytes = 0

    def write(self, s: str) -> int:
        self.bytes += len(s.encode("utf-8", "replace"))
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True


class FrameProbe:
    """掛在 Application 與 Output 上的計時：每一幀的 render 耗時、flush 耗時與位元組、view 耗時、按鍵延遲。"""

    def __init__(self, screen, t0_ref: list[float]) -> None:
        self.screen = screen
        self.app = screen.app
        self.t0 = t0_ref
        self.frames: list[dict] = []
        self.keys: list[dict] = []          # 每個處理過的鍵：(處理時間, 那之後第一幀畫完的時間)
        self._pending_keys: list[float] = []
        self._cur: dict | None = None
        self.first_render: float | None = None
        out = screen.output
        inner = getattr(out, "vt100_output", out)     # Windows10_Output 把真正的輸出包在 vt100_output 裡
        self._inner = inner
        orig_flush = out.flush
        probe = self

        def flush() -> None:
            buf = getattr(inner, "_buffer", None)
            n = sum(len(s.encode("utf-8", "replace")) for s in buf) if buf else 0
            t = time.perf_counter()
            orig_flush()
            if probe._cur is not None:
                probe._cur["flush"] += time.perf_counter() - t
                probe._cur["bytes"] += n

        out.flush = flush
        transcript = screen.transcript
        orig_view = transcript.view

        def view():
            t = time.perf_counter()
            rows = orig_view()
            if probe._cur is not None:
                probe._cur["view"] += time.perf_counter() - t
            return rows

        transcript.view = view
        orig_resize = transcript.resize

        def resize(width: int, height: int) -> None:
            t = time.perf_counter()
            orig_resize(width, height)
            dt = time.perf_counter() - t
            probe.resize_calls.append(dt)
            if probe._cur is not None:
                probe._cur["resize"] += dt

        transcript.resize = resize
        orig_get_size = out.get_size

        def get_size():
            t = time.perf_counter()
            size = orig_get_size()
            dt = time.perf_counter() - t
            probe.get_size_calls.append(dt)
            if probe._cur is not None:
                probe._cur["get_size"] += dt
            return size

        out.get_size = get_size
        self.writes = 0                     # 對話紀錄收到幾次寫入（用來把幀分成「輸出觸發」與「按鍵觸發」）
        self._writes_seen = 0
        self._prev_size: tuple[int, int] | None = None
        orig_write = screen.write

        def write(text: str) -> None:
            probe.writes += 1
            orig_write(text)

        screen.write = write                # TranscriptSink 每次寫入都呼叫 self.screen.write，會走到這個實例屬性
        self.resize_calls: list[float] = []
        self.get_size_calls: list[float] = []
        self.gc_pauses: list[float] = []
        self.gc_events: list[tuple[float, float]] = []      # (結束時間 perf_counter, 耗時)
        self._gc_t = 0.0
        import gc

        def on_gc(phase: str, _info: dict) -> None:
            if phase == "start":
                probe._gc_t = time.perf_counter()
                return
            end = time.perf_counter()
            dt = end - probe._gc_t
            probe.gc_pauses.append(dt)
            probe.gc_events.append((end, dt))
            if probe._cur is not None:
                probe._cur["gc"] += dt

        gc.callbacks.append(on_gc)
        self._gc_cb = on_gc
        self.app.before_render += self._before
        self.app.after_render += self._after
        self.app.key_processor.after_key_press += self._key

    def _before(self, _app) -> None:
        # 這一幀之前有沒有鍵被處理、有沒有新的寫入：_after 用它們判斷這一幀是誰觸發的
        self._cur = {"t": time.perf_counter(), "flush": 0.0, "bytes": 0, "view": 0.0, "resize": 0.0,
                     "get_size": 0.0, "gc": 0.0, "key": bool(self._pending_keys),
                     "wrote": self.writes != self._writes_seen}
        self._writes_seen = self.writes

    def _after(self, _app) -> None:
        cur, self._cur = self._cur, None
        if cur is None:
            return
        now = time.perf_counter()
        if self.first_render is None:
            self.first_render = time.time()
            self.t0[0] = now
        rel = now - self.t0[0]
        size = (self.screen.transcript.width, self.screen.transcript.height)
        # 歸因的優先順序：有鍵 > 改了大小 > 有新寫入 > 其他（狀態計時器、歷史載入等）。鍵和輸出同一幀時算鍵，所以輸出幀數是下限
        cause = ("key" if cur.pop("key") else "resize" if self._prev_size not in (None, size)
                 else "output" if cur["wrote"] else "other")
        self._prev_size = size
        cur.update(dur=now - cur["t"], rel=rel, phase=phase_of(rel), size=size, cause=cause)
        self.frames.append(cur)
        for k in self._pending_keys:
            self.keys.append({"processed": k, "rendered": time.time(), "phase": phase_of(rel)})
        self._pending_keys.clear()

    def _key(self, _kp) -> None:
        self._pending_keys.append(time.time())

    def report(self) -> dict:
        import gc

        if self._gc_cb in gc.callbacks:
            gc.callbacks.remove(self._gc_cb)
        fr = self.frames
        out: dict = {"frames_total": len(fr)}
        prev_size = None
        by_phase: dict[str, list[dict]] = {}
        resize_frames = []
        for f in fr:
            by_phase.setdefault(f["phase"], []).append(f)
            if prev_size is not None and f["size"] != prev_size:
                resize_frames.append(f)
            prev_size = f["size"]
        for name in TIMELINE:                           # 沒有任何幀的時段也要出現（閒置 0 幀就是要看到 0）
            by_phase.setdefault(name, [])
        for name, fs in by_phase.items():
            span = TIMELINE.get(name, (0, 1))
            secs = max(1e-9, span[1] - span[0])
            causes = {c: sum(f["cause"] == c for f in fs) for c in ("key", "resize", "output", "other")}
            if not fs:
                out[name] = {"frames": 0, "fps": 0.0, "causes": causes}
                continue
            out[name] = {"frames": len(fs), "fps": round(len(fs) / secs, 1),
                         "causes": causes,           # 每一幀是誰觸發的（key＞resize＞output＞other）
                         "output_fps": round(causes["output"] / secs, 1), "key_fps": round(causes["key"] / secs, 1),
                         "d_render_flush": summary([f["dur"] for f in fs]),
                         "flush_only": summary([f["flush"] for f in fs]),
                         "view_in_frame": summary([f["view"] for f in fs]),
                         "gc_in_frame_max_ms": round(max(f["gc"] for f in fs) * 1000, 2),
                         "bytes_per_frame": {"p50": statistics.median([f["bytes"] for f in fs]),
                                             "max": max(f["bytes"] for f in fs)}}
        out["resize_frames"] = {"n": len(resize_frames), "d_render_flush": summary([f["dur"] for f in resize_frames]),
                                "transcript_resize_in_frame": summary([f["resize"] for f in resize_frames]),
                                "get_size_in_frame": summary([f["get_size"] for f in resize_frames])}
        out["transcript_resize_calls"] = summary(self.resize_calls)
        out["get_size_calls"] = summary(self.get_size_calls)
        gcs = self.gc_pauses
        out["gc_pauses"] = {**summary(gcs), "over_8ms": sum(g > 0.008 for g in gcs)}
        by: dict[str, list[float]] = {}
        for end, dt in self.gc_events:
            by.setdefault(phase_of(end - self.t0[0]) if end >= self.t0[0] else "before_first_frame", []).append(dt)
        out["gc_pauses_by_phase"] = {k: {**summary(v), "over_8ms": sum(g > 0.008 for g in v)} for k, v in by.items()}
        spikes = sorted(fr, key=lambda f: -f["dur"])[:5]
        out["slowest_frames"] = [{k: (round(v * 1000, 2) if isinstance(v, float) and k not in ("rel",) else v)
                                  for k, v in f.items() if k != "t"} for f in spikes]
        return out


async def drive_app(screen, *, send_key=None, resize=None, status: str = "heavy") -> dict:
    """照 TIMELINE 跑一輪：串流 180 chunk/s、打字 20 字/s、串流中捲動與 Resize、最後閒置 10 秒。
    send_key／resize 是 None 時代表由外面（ConPTY 的父行程）負責。"""
    from rich.text import Text

    from penna.cli.render import status_line
    from penna.cli.tui_state import Activity, idle
    from penna.context.compact import estimate_tokens

    t0 = [0.0]
    probe = FrameProbe(screen, t0)
    loop_t = time.perf_counter

    def rel() -> float:
        return loop_t() - t0[0]

    # 模擬 amain：串流時段「有請求在跑」（records_history 是「沒有請求在跑」），其餘時間閒置。
    # 狀態列函式不再帶「處理中 N…」：請求執行中，目前在做什麼由畫面自己的活動列畫（AppState.activity，約 5 Hz 轉圈與計時），
    # 所以這裡在請求開始時把活動寫進 store、結束時用 idle 清掉，狀態列函式本身整段都回同一行。
    state = {"busy": False}
    screen.records_history = lambda: not state["busy"]
    status_calls: dict[str, int] = {}
    msgs = _fake_messages(200) if status == "heavy" else []
    usage = {"prompt_tokens": 12_400, "completion_tokens": 3_100, "turns": 7}

    def status_text() -> Text | None:
        phase = phase_of(rel())
        status_calls[phase] = status_calls.get(phase, 0) + 1
        line = status_line(screen._status_console, task_bits=None, usage=usage,
                           ctx_tokens=estimate_tokens(msgs) if msgs else 23_000, window=128_000)
        return line

    screen.status_fn = status_text
    run_task = asyncio.create_task(screen.run())
    while probe.first_render is None:
        await asyncio.sleep(0.005)

    chunks = stream_chunks(3000)
    sent = {"chunks": 0, "keys": 0}
    key_sends: list[tuple[float, bool]] = []      # (送出時間, 是不是打字；PageUp／PageDown 也記，配對時才不會搶到別的鍵)

    async def streamer() -> None:
        rate = 180.0
        start = TIMELINE["stream"][0]
        end = TIMELINE["stream_resize"][1]
        while rel() < start:
            await asyncio.sleep(0.002)
        state["busy"] = True
        screen.ui.store.update(lambda s: replace(s, activity=Activity("回覆中"), request_started=time.monotonic()))
        i = 0
        while rel() < end and i < len(chunks):
            due = int((rel() - start) * rate)
            while i < due and i < len(chunks):      # 一次醒來把到期的 chunk 都寫掉（Windows 計時器約 15.6 ms 一跳）
                screen.console.print(Text(chunks[i]), end="", soft_wrap=True)
                i += 1
            await asyncio.sleep(0.002)
        state["busy"] = False
        screen.ui.store.update(idle)
        sent["chunks"] = i

    async def typer() -> None:
        if send_key is None:
            return
        rnd = random.Random(1)
        start, end = TIMELINE["stream"][0], TIMELINE["stream_resize"][1]
        while rel() < start:
            await asyncio.sleep(0.005)
        n = 0
        scrolled = False
        back = False
        while rel() < end:
            if not scrolled and rel() >= SCROLL_AT[0]:
                for _ in range(3):
                    key_sends.append((time.time(), False))
                    send_key("\x1b[5~")
                scrolled = True
            if not back and rel() >= SCROLL_AT[1]:
                for _ in range(3):
                    key_sends.append((time.time(), False))
                    send_key("\x1b[6~")
                back = True
            ch = rnd.choice("abcdefghij 測試") if n % 15 else "\x7f"
            key_sends.append((time.time(), True))
            send_key(ch)
            n += 1
            await asyncio.sleep(0.05)
        sent["keys"] = n

    async def resizer() -> None:
        if resize is None:
            return
        start = TIMELINE["stream_resize"][0]
        for i, cols in enumerate(RESIZE_COLS):
            while rel() < start + i * 0.5:
                await asyncio.sleep(0.005)
            resize(cols)

    sync_state: dict = {}

    async def sync_probe() -> None:
        """第一幀之後 0.8 秒、還沒開始打字：DEC 2026 的偵測回覆早就該到了。記下同步輸出開了沒、輸入框裡有沒有被回覆弄髒。"""
        while rel() < 0.8:
            await asyncio.sleep(0.02)
        sync = getattr(screen, "sync", None)               # 舊版（1-C 之前）沒有 screen.sync
        sync_state.update(enabled=None if sync is None else sync.enabled, input_text=screen.input_area.buffer.text,
                          at_s=round(rel(), 3))

    await asyncio.gather(streamer(), typer(), resizer(), sync_probe())
    while rel() < TIMELINE["idle"][0]:
        await asyncio.sleep(0.05)
    cpu0 = time.process_time()
    while rel() < TIMELINE["idle"][1]:
        await asyncio.sleep(0.1)
    idle_cpu = time.process_time() - cpu0           # 閒置 10 秒整個行程用掉的 CPU 秒數（含這支壓測自己每 0.1 秒醒來一次）
    at_bottom_after = _at_bottom(screen.transcript)
    t_close = time.perf_counter()
    screen.close()
    await run_task
    exit_replay_ms = (time.perf_counter() - t_close) * 1000      # close() 到 run() 結束：最後一幀、還原終端機、重印對話紀錄
    rep = probe.report()
    rep["exit_replay_ms"] = round(exit_replay_ms, 1)
    rep["sync"] = sync_state
    rep["sent"] = sent
    rep["transcript_lines"] = len(screen.transcript.logical_lines())
    rep["idle_after_render_10s"] = rep.get("idle", {}).get("frames", 0)
    rep["idle_cpu_s_10s"] = round(idle_cpu, 4)
    rep["status_fn_calls"] = status_calls
    rep["at_bottom_after"] = at_bottom_after
    rep["t0_perf"] = t0[0]
    rep["key_events"] = probe.keys
    rep["key_sends"] = key_sends
    return rep


def key_latency(rep: dict, sends: list | None = None) -> dict:
    """打字送出到下一幀畫完的延遲。sends 是 (送出時間, 是不是打字)；給了就用它（ConPTY 父行程記的），否則用子行程自己記的。
    每個送出的鍵（含 PageUp／PageDown）依序配上第一個「處理時間 >= 送出時間」的處理事件，只報打字的鍵。"""
    ev = rep.pop("key_events", [])
    own = rep.pop("key_sends", [])
    sends = [tuple(x) for x in (sends if sends is not None else own)]
    lat = []
    j = 0
    for t, typed in sends:
        while j < len(ev) and ev[j]["processed"] < t:
            j += 1
        if j < len(ev):
            if typed:
                lat.append(ev[j]["rendered"] - t)
            j += 1
    return {"n": len(lat), "sent": sum(1 for _, typed in sends if typed), "send_to_frame": summary(lat)}


def preload(screen, lines: int) -> None:
    screen.transcript.max_lines = lines + 10       # 預設 MAX_LINES=5000 會裁掉一半，壓測要真的 10k 行
    for it in corpus(lines):
        screen.console.print(it, soft_wrap=True)


def render_inprocess(lines: int = 10_000, status: str = "heavy", gc_freeze: str = "none", typing: bool = True) -> dict:
    """gc_freeze：none＝不凍結；before_fill＝建好 FullScreen、還沒灌歷史就凍結（等於「啟動後凍結一次」）；
    after_fill＝灌完歷史才凍結（歷史物件也一起移出 GC 掃描範圍）；collect＝灌完歷史後只做一次 gc.collect()；
    tuple＝灌完歷史後把已結束的行與列轉成 tuple（模擬 6.1 的資料形狀），再做一次 gc.collect()。
    typing：False 就不送任何鍵（也沒有 PageUp／PageDown），只剩串流與改寬，用來量「只有輸出觸發」的 fps。"""
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.color_depth import ColorDepth
    from prompt_toolkit.output.vt100 import Vt100_Output

    from penna.cli.screen import FullScreen

    size = [Size(rows=40, columns=120)]
    null = _NullOut()
    out = Vt100_Output(null, lambda: size[0], term="xterm-256color", default_color_depth=ColorDepth.TRUE_COLOR,
                       enable_cpr=False)

    async def main() -> dict:
        with create_pipe_input() as inp, tempfile.TemporaryDirectory() as wd:
            screen = FullScreen(commands=[("help", "說明")], workdir=Path(wd), history=InMemoryHistory(),
                                input=inp, output=out)
            import gc

            if gc_freeze == "before_fill":
                gc.collect()
                gc.freeze()
            preload(screen, lines)
            if gc_freeze == "after_fill":
                gc.collect()
                gc.freeze()
            elif gc_freeze == "collect":
                gc.collect()
            elif gc_freeze == "tuple":
                tuple_shape(screen.transcript)
                gc.collect()

            def do_resize(cols: int) -> None:
                size[0] = Size(rows=40, columns=cols)
                screen.app._on_resize()

            rep = await drive_app(screen, send_key=inp.send_text if typing else None, resize=do_resize, status=status)
            rep["key_latency"] = key_latency(rep)
            rep["bytes_total"] = null.bytes
            rep["gc_freeze"] = gc_freeze
            rep["typing"] = typing
            rep["lines"] = lines
            return rep

    return asyncio.run(main())


def tuple_shape(t) -> bool:
    """舊版 Transcript（5ef5588）專用的實驗：已結束的行與換行後的列改成 tuple；最後一行維持 list。
    只裝字串的 tuple 會被 GC 移出追蹤範圍。新版沒有 _rows（換行快取改成以寬度為鍵），回傳 False 表示不適用。"""
    if not hasattr(t, "_rows") or not isinstance(getattr(t, "lines", None), list):
        return False
    t.lines = [tuple(line) for line in t.lines[:-1]] + [t.lines[-1]]
    t._rows = [tuple(tuple(r) for r in rows) for rows in t._rows]
    return True


def gc_timing(lines: int, reps: int = 2, cases: list[tuple[int, str]] | None = None) -> dict:
    """GC 實驗：in-process、狀態列固定值，各設定交錯跑 reps 次。"""
    cases = cases or [(lines, "none"), (lines, "before_fill"), (lines, "after_fill"), (200, "none"),
                      (200, "before_fill")]
    out: dict = {"reps": reps, "cases": {}}
    for r in range(reps):
        for n, mode in cases:
            rep = render_inprocess(n, "stub", gc_freeze=mode)
            st = rep["stream"]
            out["cases"].setdefault(f"{n}_{mode}", []).append({
                "gc_max_ms": rep["gc_pauses"]["max"] if rep.get("gc_pauses") else None,
                "gc_over_8ms": rep["gc_pauses"].get("over_8ms") if rep.get("gc_pauses") else None,
                "stream_frame_p95": st["d_render_flush"]["p95"], "stream_frame_max": st["d_render_flush"]["max"],
                "stream_gc_max_ms": (rep.get("gc_pauses_by_phase", {}).get("stream") or {}).get("max"),
                "stream_gc_over_8ms": (rep.get("gc_pauses_by_phase", {}).get("stream") or {}).get("over_8ms"),
                "gc_pauses": rep.get("gc_pauses"), "gc_pauses_by_phase": rep.get("gc_pauses_by_phase")})
    return out


def gc_shape(lines: int, reps: int = 5) -> dict:
    """靜止時的完整 GC：空的對話紀錄、行與列都是 list（現況）、已結束的行與列是 tuple。交錯跑 reps 次。"""
    import gc

    from penna.cli.screen import Transcript

    def fill() -> Transcript:
        t = Transcript(max_lines=lines + 10, width=120, height=40)
        con = _console(_TranscriptFile(t))
        for it in corpus(lines):
            con.print(it, soft_wrap=True)
        return t

    def measure(t) -> tuple[int, float]:
        gc.collect()
        gc.collect()                 # 第一次 GC 會把只裝字串的 tuple 移出追蹤範圍
        tracked = len(gc.get_objects())
        ts = []
        for _ in range(5):
            s0 = time.perf_counter()
            gc.collect()
            ts.append((time.perf_counter() - s0) * 1000)
        return tracked, statistics.median(ts)

    res: dict[str, list] = {"empty": [], "list": [], "tuple": []}
    for _ in range(reps):
        res["empty"].append(measure(Transcript()))
        t = fill()
        res["list"].append(measure(t))
        del t
        t = fill()
        tuple_shape(t)
        res["tuple"].append(measure(t))
        del t
    return {"lines": lines, "reps": reps,
            **{k: {"tracked_objects_p50": statistics.median(x[0] for x in v),
                   "full_gc_ms_p50": round(statistics.median(x[1] for x in v), 2),
                   "full_gc_ms_all": [round(x[1], 2) for x in v]} for k, v in res.items()}}


PTK_NEED = ("import prompt_toolkit.application, prompt_toolkit.layout, prompt_toolkit.layout.controls, "
            "prompt_toolkit.layout.menus, prompt_toolkit.buffer, prompt_toolkit.key_binding, prompt_toolkit.document")
PTK_STUB = ("import sys, importlib.util; s = importlib.util.find_spec('prompt_toolkit'); "
            "sys.modules['prompt_toolkit'] = importlib.util.module_from_spec(s); ")


def ptk_init_skip(reps: int = 5) -> dict:
    """跳過 prompt_toolkit/__init__.py（不載入 shortcuts／dialogs／widgets）會少哪些模組、那些模組的自身匯入時間合計多少。
    用 -X importtime 的自身時間估上限，不用牆鐘時間：差異太小，牆鐘時間在負載下量不出來。"""
    dump = "; import sys, json; print(json.dumps(sorted(sys.modules)))"
    normal = set(json.loads(subprocess.run([PY, "-c", PTK_NEED + dump], capture_output=True, text=True,
                                           check=True).stdout))
    skipped = set(json.loads(subprocess.run([PY, "-c", PTK_STUB + PTK_NEED + dump], capture_output=True, text=True,
                                            check=True).stdout))
    dropped = sorted(normal - skipped)
    runs = []
    for _ in range(reps):
        err = subprocess.run([PY, "-X", "importtime", "-c", PTK_NEED], capture_output=True, text=True,
                             check=True).stderr
        self_us = {}
        for line in err.splitlines():
            m = re.match(r"import time:\s+(\d+) \|\s+(\d+) \|\s*(\S+)", line)
            if m:
                self_us[m[3]] = int(m[1])
        runs.append({"dropped_self_ms": round(sum(self_us.get(d, 0) for d in dropped) / 1000, 1),
                     "all_self_ms": round(sum(self_us.values()) / 1000, 1)})
    return {"dropped_modules": dropped, "runs": runs,
            "dropped_self_ms_p50": statistics.median(r["dropped_self_ms"] for r in runs),
            "note": "剖析模式的自身時間，比實際大約 10–30%"}


# ---- ConPTY 子行程 ----


def _child_render(out_path: str, lines: int) -> None:
    """在 ConPTY 裡跑：真的 create_output()／create_input()。鍵盤與 Resize 由父行程送。"""
    from prompt_toolkit.history import InMemoryHistory

    from penna.cli.screen import FullScreen

    async def main() -> None:
        with tempfile.TemporaryDirectory() as wd:
            screen = FullScreen(commands=[("help", "說明")], workdir=Path(wd), history=InMemoryHistory())
            preload(screen, lines)
            ready = Path(out_path + ".ready")

            def mark_ready(_app) -> None:
                if not ready.exists():
                    ready.write_text(str(time.time()), encoding="utf-8")

            screen.app.after_render += mark_ready
            stalls = _watchdog_start()
            rep = await drive_app(screen, status="heavy")
            for st in stalls:                                # 換成「第一幀之後幾秒」與時段名稱
                st["start_rel_s"] = round(st.pop("at") - rep["t0_perf"] - 0.2, 2)
                st["phase"] = phase_of(st["start_rel_s"]) if st["start_rel_s"] < TIMELINE["idle"][1] else "exit_replay"
            rep["stalls"] = stalls
            rep["output_class"] = type(screen.output).__name__
            rep["input_class"] = type(screen.app.input).__name__
            Path(out_path).write_text(json.dumps(rep), encoding="utf-8")

    asyncio.run(main())


def _watchdog_start(threshold: float = 0.2) -> list[dict]:
    """事件迴圈卡住超過 threshold 秒時，抓主執行緒的呼叫堆疊（同一次卡住只抓最後一份）。診斷用。"""
    import traceback

    loop = asyncio.get_running_loop()
    main_id = threading.get_ident()
    beat = [time.perf_counter()]
    stalls: list[dict] = []

    def tick() -> None:
        beat[0] = time.perf_counter()
        loop.call_later(0.02, tick)

    tick()

    def watch() -> None:
        current = None
        while True:
            time.sleep(0.05)
            age = time.perf_counter() - beat[0]
            if age > threshold:
                frame = sys._current_frames().get(main_id)
                stack = traceback.format_stack(frame)[-14:] if frame else []
                if current is None:
                    current = {"at": round(time.perf_counter(), 3), "samples": []}
                    stalls.append(current)
                current["age_s"] = round(age, 3)
                current["samples"].append("".join(stack[-8:]))
                if len(current["samples"]) > 6:              # 留前 3 份與最後 3 份：卡住的起因與結束前在做什麼
                    del current["samples"][3]
            else:
                current = None

    threading.Thread(target=watch, daemon=True).start()
    return stalls


DECRQM_QUERY = "\x1b[?2026$p"          # penna 第一幀之後問「支援 DEC 2026 同步輸出嗎」
DECRQM_REPLY = "\x1b[?2026;2$y"        # VS Code 內建終端機的回覆（2 = 支援、目前關著）


class _Pty:
    """pywinpty 的薄包裝：一條執行緒一直讀（只數位元組，不解析），父行程才不會讓子行程的 flush 塞住。"""

    def __init__(self, argv: list[str], env: dict, cwd: Path, rows: int = 40, cols: int = 120,
                 keep: bool = False) -> None:
        from winpty import PtyProcess

        self.t_spawn = time.time()
        self.proc = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(rows, cols))
        self.bytes = 0
        self.keep = keep
        self.answer_cpr = os.environ.get("BENCH_NO_CPR") != "1"
        self.cpr_replies = 0
        self.answer_decrqm = os.environ.get("BENCH_NO_DECRQM") != "1"    # 像 VS Code 的終端機一樣：回覆「支援 DEC 2026，目前關著」
        self.decrqm_replies = 0
        self._tail = ""                                                  # 上一次讀到的結尾：查詢字串可能被切成兩次讀取
        self.text: list[str] = []
        self.th = threading.Thread(target=self._pump, daemon=True)
        self.th.start()

    def _pump(self) -> None:
        while True:
            try:
                data = self.proc.read(65536)
            except EOFError:
                return
            except Exception:  # noqa: BLE001  程序被結束時 read 可能丟別的例外
                return
            self.bytes += len(data)
            if self.answer_cpr and "\x1b[6n" in data:   # 像真的終端機一樣回答游標位置查詢；不回答的話 conhost 會等它逾時
                self.cpr_replies += data.count("\x1b[6n")
                for _ in range(data.count("\x1b[6n")):
                    self.proc.write("\x1b[1;1R")
            if self.answer_decrqm:
                seen = self._tail + data
                self._tail = seen[-(len(DECRQM_QUERY) - 1):]
                for _ in range(seen.count(DECRQM_QUERY)):
                    self.decrqm_replies += 1
                    self.proc.write(DECRQM_REPLY)
            if self.keep:
                self.text.append(data)

    def send(self, s: str) -> None:
        self.proc.write(s)

    def resize(self, rows: int, cols: int) -> None:
        self.proc.setwinsize(rows, cols)

    def alive(self) -> bool:
        return self.proc.isalive()

    def kill(self) -> None:
        try:
            self.proc.terminate(force=True)
        except Exception:  # noqa: BLE001
            pass


def child_env(home: Path, extra: dict | None = None) -> dict:
    sys.path.insert(0, str(ROOT))
    from tests.terminal.penna_app import penna_env

    env = penna_env(home)
    env.pop("COVERAGE_PROCESS_START", None)
    env.update(extra or {})
    return env


def render_conpty(lines: int = 10_000, sync: str = "auto") -> dict:
    """sync：'auto'＝不設 PENNA_SYNC_OUTPUT（子行程第一幀後問 DECRQM，父行程的 _Pty 回答「支援」）；'0'／'1'＝強制關／開。"""
    if sys.platform != "win32":
        return {"skipped": "只在 Windows 量 ConPTY"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        out = tmp / "render.json"
        pty = _Pty([PY, str(Path(__file__).resolve()), "_child-render", str(out), str(lines)],
                   child_env(tmp, {"PENNA_SYNC_OUTPUT": sync} if sync in ("0", "1") else None), tmp)
        ready = Path(str(out) + ".ready")
        deadline = time.time() + 60
        while not ready.exists():
            if time.time() > deadline or not pty.alive():
                pty.kill()
                return {"error": "子行程沒有畫出第一幀"}
            time.sleep(0.01)
        t0 = float(ready.read_text(encoding="utf-8"))
        rnd = random.Random(1)
        sends: list[tuple[float, bool]] = []

        def at(t: float) -> None:
            while time.time() < t0 + t:
                time.sleep(0.001)

        at(TIMELINE["stream"][0])
        n = 0
        scrolled = back = False
        resized = 0
        end = TIMELINE["stream_resize"][1]
        while time.time() < t0 + end:
            rel = time.time() - t0
            if not scrolled and rel >= SCROLL_AT[0]:
                sends.extend([(time.time(), False)] * 3)
                pty.send("\x1b[5~" * 3)
                scrolled = True
            if not back and rel >= SCROLL_AT[1]:
                sends.extend([(time.time(), False)] * 3)
                pty.send("\x1b[6~" * 3)
                back = True
            while resized < len(RESIZE_COLS) and rel >= TIMELINE["stream_resize"][0] + resized * 0.5:
                pty.resize(40, RESIZE_COLS[resized])
                resized += 1
            ch = rnd.choice("abcdefghij 測試") if n % 15 else "\x7f"
            sends.append((time.time(), True))
            pty.send(ch)
            n += 1
            time.sleep(0.05)
        deadline = time.time() + 40
        while not out.exists():
            if time.time() > deadline:
                pty.kill()
                return {"error": "子行程沒有寫出結果"}
            time.sleep(0.05)
        time.sleep(0.2)
        rep = json.loads(out.read_text(encoding="utf-8"))
        rep["key_latency"] = key_latency(rep, sends)
        rep["pty_bytes_read_by_parent"] = pty.bytes
        rep["parent_answered_cpr"] = pty.answer_cpr
        rep["cpr_queries_seen"] = pty.cpr_replies
        rep["sync_mode"] = sync
        rep["parent_answered_decrqm"] = pty.answer_decrqm
        rep["decrqm_replies_sent"] = pty.decrqm_replies
        # 同步輸出有沒有照預期開／關，而且 DECRQM 的回覆沒有跑進輸入框（回覆在第一幀之後幾毫秒到，打字在 1 秒之後才開始）
        want = {"0": False, "1": True}.get(sync, pty.answer_decrqm)
        got = rep.get("sync", {})
        rep["sync_check"] = {"expected_enabled": want, "enabled": got.get("enabled"),
                             "input_text_after_reply": got.get("input_text"),
                             "ok": got.get("enabled") is want and got.get("input_text") == ""}
        pty.kill()
        return rep


# ---- 啟動到首幀 ----

SITECUSTOMIZE = r'''
import os, sys, time
_T = time.time()
_OUT = os.environ.get("PENNA_BENCH_OUT")
_marks = {"site": _T}
_events = []
if os.environ.get("PENNA_BENCH_SITE_ONLY") == "1" and _OUT:
    open(_OUT, "w", encoding="utf-8").write('{"marks": {"site": %r}}' % _T)
    os._exit(0)
_errf = os.environ.get("PENNA_BENCH_STDERR")
if _errf:
    _ef = open(_errf, "wb", buffering=0)
    os.dup2(_ef.fileno(), 2)
if os.environ.get("PENNA_BENCH_AUDIT") == "1":
    _WATCH = {"subprocess.Popen", "open", "os.scandir", "os.listdir", "socket.connect", "socket.getaddrinfo",
              "glob.glob", "os.walk", "winreg.OpenKey", "_winapi.CreateProcess"}
    def _audit(ev, args):
        if ev in _WATCH and "first_render" not in _marks:
            a = args[0] if args else ""
            _events.append([round(time.time() - _T, 5), ev, str(a)[:200]])
    sys.addaudithook(_audit)

_HEAVY = ("rich", "rich.console", "rich.markdown", "rich.syntax", "pygments", "markdown_it", "httpx",
          "penna.runtime.events", "penna.runtime.loop", "penna.cli.commands", "penna.cli.app", "penna.model.client",
          "penna.tools.mcp", "penna.permission.engine")

def _dump():
    import json
    # modules／heavy_loaded 是首幀那一刻的快照；沒有首幀（例如 build() 失敗）就用寫檔時的值
    data = {"marks": _marks, "events": _events,
            "modules": _at_first.get("modules", len(sys.modules)),
            "heavy_loaded": _at_first.get("heavy_loaded", sorted(m for m in _HEAVY if m in sys.modules)),
            "stall_after_first_frame_ms": _at_first.get("stall_after_first_frame_ms")}
    with open(_OUT, "w", encoding="utf-8") as f:
        json.dump(data, f)

_stall = {"max": 0.0, "last": None}   # 首幀之後事件迴圈的最長停頓：每 5 ms 排一次心跳，量它晚了多久
_at_first = {}                         # 首幀那一刻的模組快照（ready 時才寫檔，那時已經載入更多模組）

def _beat(loop, due):
    now = time.perf_counter()
    _stall["max"] = max(_stall["max"], now - due)
    _stall["last"] = now
    loop.call_at(loop.time() + 0.005, _beat, loop, now + 0.005)

def _finish():
    # 首幀與 ready（build() 完成）都到了才結束；ready 在一段同步工作的尾巴，這段本身的長度也要算進停頓
    if "first_render" not in _marks or ("ready" not in _marks and os.environ.get("PENNA_BENCH_WAIT_READY") == "1"):
        return
    last = _stall["last"]
    if last is not None:
        _stall["max"] = max(_stall["max"], time.perf_counter() - last)
    _at_first["stall_after_first_frame_ms"] = round(_stall["max"] * 1000, 1) if last is not None else 0.0
    if _OUT:
        _dump()
    if os.environ.get("PENNA_BENCH_HOLD") != "1":
        os._exit(0)

def _first(app):
    if "first_render" in _marks:
        return
    _marks["first_render"] = time.time()
    _at_first["modules"] = len(sys.modules)
    _at_first["heavy_loaded"] = sorted(m for m in _HEAVY if m in sys.modules)
    if _errf:
        os.write(2, b"=== FIRST FRAME ===\n")
    if "ready" not in _marks:
        import asyncio
        loop = asyncio.get_running_loop()
        _stall["last"] = time.perf_counter()
        loop.call_at(loop.time() + 0.005, _beat, loop, _stall["last"] + 0.005)
    _finish()

def _wrap(mod, name):
    fn = getattr(mod, name, None)
    if fn is None:
        return
    def w(*a, **k):
        _marks[name + ":start"] = time.time()
        try:
            return fn(*a, **k)
        finally:
            _marks[name + ":end"] = time.time()
            if name == "build":
                _marks["ready"] = time.time()
                _finish()
    setattr(mod, name, w)

def _patch_app(mod):
    A = mod.Application
    init = A.__init__
    def __init__(self, *a, **k):
        init(self, *a, **k)
        if k.get("full_screen"):
            _marks.setdefault("app_init", time.time())
            self.after_render += _first
    A.__init__ = __init__

def _patch_cli(mod):
    _marks["cli_app_imported"] = time.time()
    for n in ("setup_windows_console", "ensure_workspace_trust", "build", "open_screen"):
        _wrap(mod, n)

def _patch_launch(mod):
    # 全螢幕前段（第一幀之前）在 cli/launch.py：信任閘門、.env、開畫面都從這裡量
    _marks["cli_launch_imported"] = time.time()
    for n in ("setup_windows_console", "ensure_workspace_trust", "load_startup_env", "open_screen"):
        _wrap(mod, n)

def _patch_cli_pkg(mod):
    _marks["cli_pkg_imported"] = time.time()

_PATCH = {"prompt_toolkit.application.application": _patch_app, "penna.cli.app": _patch_cli,
          "penna.cli.launch": _patch_launch, "penna.cli": _patch_cli_pkg}

class _Finder:
    def find_spec(self, name, path=None, target=None):
        if name not in _PATCH:
            return None
        for f in sys.meta_path:
            if f is self or not hasattr(f, "find_spec"):
                continue
            spec = f.find_spec(name, path, target)
            if spec is not None:
                break
        else:
            return None
        loader = spec.loader
        orig = loader.exec_module
        def exec_module(module, _o=orig, _n=name):
            _o(module)
            _PATCH[_n](module)
        loader.exec_module = exec_module
        return spec

if _OUT:
    sys.meta_path.insert(0, _Finder())
'''

MIN_APP = r'''
import time
from prompt_toolkit.application import Application
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.widgets import TextArea
area = TextArea(prompt="> ", height=1)
root = HSplit([Window(), Window(FormattedTextControl("─" * 40), height=1), area,
               Window(FormattedTextControl("status"), height=1)])
Application(layout=Layout(root, focused_element=area), full_screen=True).run()
'''


MIN_APP_LEAN = r'''
import time
from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
buf = Buffer(multiline=True)
area = Window(BufferControl(buffer=buf), height=1)
root = HSplit([Window(), Window(FormattedTextControl("─" * 40), height=1), area,
               Window(FormattedTextControl("status"), height=1)])
Application(layout=Layout(root, focused_element=area), full_screen=True).run()
'''

# 量到行程結束（不是第一幀）的變體
EXIT_VARIANTS = {
    "penna.exe --version": lambda hook: [str(PENNA_EXE), "--version"],
    "python -m penna --version": lambda hook: [PY, "-m", "penna", "--version"],
    "python -c import argparse": lambda hook: [PY, "-c", "import argparse"],
    "python -c import penna.permission.engine": lambda hook: [PY, "-c", "import penna.permission.engine"],
    "python -c import penna.cli": lambda hook: [PY, "-c", "import penna.cli"],
    "python -c import prompt_toolkit": lambda hook: [PY, "-c", "import prompt_toolkit"],
}


def _startup_once(variant: str, tmp: Path, hook: Path, *, audit: bool = False, stderr_file: Path | None = None,
                  hold: bool = False, early_keys: str = "") -> dict:
    out = tmp / f"st-{variant}-{time.perf_counter_ns()}.json"
    work = tmp / "work"
    work.mkdir(exist_ok=True)
    extra = {"PYTHONPATH": str(hook), "PENNA_BENCH_OUT": str(out)}
    if audit:
        extra["PENNA_BENCH_AUDIT"] = "1"
    if stderr_file is not None:
        extra["PENNA_BENCH_STDERR"] = str(stderr_file)
        extra["PYTHONPROFILEIMPORTTIME"] = "1"
    if hold:
        extra["PENNA_BENCH_HOLD"] = "1"
    penna_args = ["--trust", "--workdir", str(work)]
    # 使用者平常走的兩條信任路徑（--trust 會跳過信任檢查）：trust.json 已記住這個資料夾；沒記住但掃描後沒有風險
    home = {"penna.exe (trust.json)": tmp / "home-trusted", "penna.exe (scan)": tmp / "home-scan"}.get(variant,
                                                                                                      tmp / "home")
    home.mkdir(exist_ok=True)
    if variant == "penna.exe (trust.json)":
        from penna.permission.trust import TRUST_FILE_NAME, normalize_dir
        (home / TRUST_FILE_NAME).write_text(json.dumps({"version": 1, "trusted": [normalize_dir(work)]}),
                                            encoding="utf-8")
    argv = {"penna.exe": [str(PENNA_EXE), *penna_args],
            "penna.exe (trust.json)": [str(PENNA_EXE), "--workdir", str(work)],
            "penna.exe (scan)": [str(PENNA_EXE), "--workdir", str(work)],
            "python -m penna": [PY, "-m", "penna", *penna_args],
            "min_ptk": [PY, str(hook / "min_app.py")],
            "min_ptk_lean": [PY, str(hook / "min_app_lean.py")],
            "python_pass": [PY, "-c", "pass"],
            **{k: f(hook) for k, f in EXIT_VARIANTS.items()}}[variant]
    if variant == "python_pass":
        extra["PENNA_BENCH_SITE_ONLY"] = "1"
    if variant.startswith(("penna.exe", "python -m penna")) and variant not in EXIT_VARIANTS:
        extra["PENNA_BENCH_WAIT_READY"] = "1"          # penna 要等首幀與 build() 都完成；下限程式沒有 build()
    pty = _Pty(argv, child_env(home, extra), work, keep=hold)
    if variant in EXIT_VARIANTS:                        # 快速路徑與單純匯入：量到行程結束
        deadline = time.time() + 30
        while pty.alive() and time.time() < deadline:
            time.sleep(0.001)
        end = time.time()
        pty.kill()
        return {"variant": variant, "ok": end < deadline, "ttfi_ms": round((end - pty.t_spawn) * 1000, 1),
                "marks_ms": {"exit": round((end - pty.t_spawn) * 1000, 1)}}
    if early_keys:
        time.sleep(0.05)
        pty.send(early_keys)
    deadline = time.time() + 30
    data = None
    while time.time() < deadline:
        if out.exists():
            try:
                data = json.loads(out.read_text(encoding="utf-8"))
                break
            except ValueError:
                pass
        time.sleep(0.002)
    rec: dict = {"variant": variant, "ok": data is not None}
    if data is not None:
        m = data["marks"]
        end = m.get("first_render", m.get("site"))
        rec["ttfi_ms"] = round((end - pty.t_spawn) * 1000, 1)
        rec["marks_ms"] = {k: round((v - pty.t_spawn) * 1000, 1) for k, v in sorted(m.items(), key=lambda kv: kv[1])}
        if "ready" in m:
            rec["ready_ms"] = round((max(m["ready"], end) - pty.t_spawn) * 1000, 1)   # 首幀與 build() 都完成，可以送出第一個請求
        for k in ("events", "modules", "heavy_loaded", "stall_after_first_frame_ms"):
            if k in data:
                rec[k] = data[k]
    if hold:
        time.sleep(1.5)
        rec["screen_tail"] = "".join(pty.text)[-4000:]
    pty.kill()
    return rec


def _hookdir(tmp: Path) -> Path:
    hook = tmp / "hook"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    (hook / "min_app.py").write_text(MIN_APP, encoding="utf-8")
    (hook / "min_app_lean.py").write_text(MIN_APP_LEAN, encoding="utf-8")
    return hook


STARTUP_VARIANTS = ["python_pass", "min_ptk", "min_ptk_lean", "python -m penna", "penna.exe", "penna.exe (trust.json)",
                    "penna.exe (scan)", "penna.exe --version", "python -m penna --version"]


def startup(runs: int = 5, variants: list[str] | None = None, early_check: bool = True) -> dict:
    if sys.platform != "win32":
        return {"skipped": "只在 Windows 量 ConPTY"}
    variants = variants or STARTUP_VARIANTS
    res: dict = {"runs_per_variant": runs, "note": f"每個變體先跑 1 次暖身不計，之後 {runs} 次交錯執行；"
                                                   f"{runs} 次樣本的 P95 等於最大值"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "home").mkdir()
        hook = _hookdir(tmp)
        for v in variants:
            _startup_once(v, tmp, hook)
        recs: dict[str, list[dict]] = {v: [] for v in variants}
        for _ in range(runs):
            for v in variants:
                recs[v].append(_startup_once(v, tmp, hook))
        for v, rs in recs.items():
            ok = [r for r in rs if r["ok"]]
            vals = sorted(r["ttfi_ms"] for r in ok)
            res[v] = {"ok": len(ok), "ttfi_ms": vals, "p50": statistics.median(vals) if vals else None,
                      "max_as_p95": vals[-1] if vals else None,
                      "marks_ms_median": _median_marks([r["marks_ms"] for r in ok])}
            ready = sorted(r["ready_ms"] for r in ok if "ready_ms" in r)
            stalls = sorted(r["stall_after_first_frame_ms"] for r in ok
                            if r.get("stall_after_first_frame_ms") is not None)
            if ready:
                res[v]["ready_ms"] = ready
                res[v]["ready_p50"] = statistics.median(ready)
            if stalls:
                res[v]["stall_after_first_frame_ms"] = stalls
                res[v]["stall_max"] = stalls[-1]
        if "min_ptk" in res and "penna.exe" in res and res["min_ptk"]["p50"] and res["penna.exe"]["p50"]:
            res["penna_minus_min_ptk_p50_ms"] = round(res["penna.exe"]["p50"] - res["min_ptk"]["p50"], 1)
        if not early_check:
            return res
        # 首幀前就打的字有沒有掉：spawn 後 50 ms 就送 "abc"
        early = _startup_once("python -m penna", tmp, hook, hold=True, early_keys="abc")
        tail = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", early.get("screen_tail", ""))
        res["early_typing_abc_visible"] = "abc" in tail
    return res


def _median_marks(ms: list[dict]) -> dict:
    keys = {k for m in ms for k in m}
    out = {k: statistics.median([m[k] for m in ms if k in m]) for k in keys}
    return dict(sorted(out.items(), key=lambda kv: kv[1]))


def importtime_report() -> dict:
    """首幀前的 import 樹（ConPTY 子行程，PYTHONPROFILEIMPORTTIME），加上同步 I/O／子行程事件（另一次執行，audit hook）。
    兩次都是診斷用的執行，它們的耗時不拿來報告（剖析本身會拖慢）。"""
    if sys.platform != "win32":
        return {"skipped": "只在 Windows 量 ConPTY"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "home").mkdir()
        hook = _hookdir(tmp)
        _startup_once("python -m penna", tmp, hook)
        errf = tmp / "imp.txt"
        run = _startup_once("python -m penna", tmp, hook, stderr_file=errf)
        text = errf.read_text(encoding="utf-8", errors="replace")
        pre = text.split("=== FIRST FRAME ===")[0]
        rows = []
        for line in pre.splitlines():
            m = re.match(r"import time:\s+(\d+) \|\s+(\d+) \|(\s*)(\S+)", line)
            if m:
                rows.append((int(m[1]), int(m[2]), len(m[3]) // 2, m[4]))
        audit = _startup_once("python -m penna", tmp, hook, audit=True)
    total_self = sum(r[0] for r in rows)
    top_cum = [{"module": n, "cum_ms": round(c / 1000, 1), "self_ms": round(s / 1000, 1), "depth": d}
               for s, c, d, n in sorted(rows, key=lambda r: -r[1])[:15]]
    top_self = [{"module": n, "self_ms": round(s / 1000, 1)} for s, c, d, n in sorted(rows, key=lambda r: -r[0])[:15]]
    by_pkg: dict[str, int] = {}
    for s, _c, _d, n in rows:
        top = n.split(".")[0]
        if top == "penna" and "." in n:
            top = "penna." + n.split(".")[1]
        by_pkg[top] = by_pkg.get(top, 0) + s
    pkg = sorted(by_pkg.items(), key=lambda kv: -kv[1])[:20]
    events = audit.get("events", [])
    procs = [e for e in events if e[1] in ("subprocess.Popen", "_winapi.CreateProcess")]
    scans = [e for e in events if e[1] in ("os.scandir", "os.listdir", "glob.glob", "os.walk")]
    opens = [e for e in events if e[1] == "open" and not str(e[2]).endswith((".pyc", ".py", ".pth"))
             and "__pycache__" not in str(e[2])]
    nets = [e for e in events if e[1].startswith("socket")]
    return {"modules_before_first_frame": len(rows), "import_self_total_ms_profiled": round(total_self / 1000, 1),
            "top15_cumulative": top_cum, "top15_self": top_self,
            "self_by_package_ms": [{"package": k, "self_ms": round(v / 1000, 1)} for k, v in pkg],
            "first_frame_profiled_ms": run.get("ttfi_ms"), "heavy_loaded_at_first_frame": run.get("heavy_loaded"),
            "subprocesses_before_first_frame": procs, "dir_scans_before_first_frame": scans[:40],
            "dir_scan_count": len(scans), "file_opens_before_first_frame": opens[:60], "file_open_count": len(opens),
            "network_before_first_frame": nets[:10]}


# ---- DEC 2026 探測 ----


def _child_probe(out_path: str) -> None:
    Path(out_path).write_text(json.dumps(probe_sync_output()), encoding="utf-8")   # 寬度探測要真的終端機：壓測替身一律回 1;1


def _term_query(query: str, done: str, timeout: float = 0.5, pre: str = "", settle: float = 0.0) -> str:
    """把終端機切到 raw 模式，先送 pre 並等 settle 秒（讓終端機先畫完），再送出 query，
    讀回覆直到符合正規式 done 或逾時。回傳讀到的原始字串。"""
    got = ""
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        k = ctypes.windll.kernel32
        hin, hout = k.GetStdHandle(-10), k.GetStdHandle(-11)
        old_in, old_out = ctypes.c_uint(), ctypes.c_uint()
        k.GetConsoleMode(hin, ctypes.byref(old_in))
        k.GetConsoleMode(hout, ctypes.byref(old_out))
        k.SetConsoleMode(hin, 0x0200)                     # ENABLE_VIRTUAL_TERMINAL_INPUT，關掉行緩衝與回顯
        k.SetConsoleMode(hout, old_out.value | 0x0004)    # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        try:
            if pre:
                sys.stdout.write(pre)
                sys.stdout.flush()
                time.sleep(settle)
            sys.stdout.write(query)
            sys.stdout.flush()
            end = time.time() + timeout
            while time.time() < end:
                while msvcrt.kbhit():
                    got += msvcrt.getwch()
                if re.search(done, got):
                    break
                time.sleep(0.01)
        finally:
            k.SetConsoleMode(hin, old_in.value)
            k.SetConsoleMode(hout, old_out.value)
    else:
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            if pre:
                os.write(sys.stdout.fileno(), pre.encode())
                time.sleep(settle)
            os.write(sys.stdout.fileno(), query.encode())
            end = time.time() + timeout
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.02)
                if r:
                    got += os.read(fd, 1024).decode(errors="replace")
                    if re.search(done, got):
                        break
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return got


def probe_sync_output(timeout: float = 0.5) -> dict:
    """送 DECRQM（ESC [ ? 2026 $ p），讀終端機的回覆 ESC [ ? 2026 ; N $ y。N=1/2 支援，0/4 或沒回覆不支援。"""
    da1 = r"\x1b\[\?[\d;]*c"
    # 後面接 DA1：任何終端機都會回 DA1，收到 DA1 還沒收到 DECRQM 就是不支援
    got = _term_query("\x1b[?2026$p\x1b[c", da1, timeout)
    m = re.search(r"\x1b\[\?2026;(\d)\$y", got)
    state = int(m[1]) if m else None
    return {"raw_reply": got.encode("unicode_escape").decode(), "decrqm_2026": state,
            "supported": state in (1, 2), "got_da1": bool(re.search(da1, got)),
            "term_program": os.environ.get("TERM_PROGRAM", ""), "wt_session": bool(os.environ.get("WT_SESSION"))}


# Emoji 與寬字元：終端機實際畫幾格，對照 prompt_toolkit（逐 code point 加總）、wcwidth 與 Rich 的算法
WIDTH_SAMPLES = {
    "ascii": "A", "cjk": "中", "emoji": "\U0001F44D", "skin_tone": "\U0001F44D\U0001F3FD",
    "zwj": "\U0001F469‍\U0001F4BB", "flag": "\U0001F1F9\U0001F1FC", "vs16": "⚠️",
    "no_vs16": "⚠", "heart_vs16": "❤️", "keycap": "1️⃣",
    "combining": "é", "halfwidth_kana": "ｱ",
}


def probe_widths(timeout: float = 0.5) -> dict:
    """每個樣本從第 1 欄印出，接著送 CPR（ESC [ 6 n），終端機回報游標欄位，欄位減 1 就是它畫的格數。
    只在真的終端機有意義（probe 子命令）；ConPTY 壓測替身對 CPR 一律回 1;1。"""
    from prompt_toolkit.utils import get_cwidth
    from rich.cells import cell_len
    from wcwidth import wcswidth

    out: dict = {}
    for name, text in WIDTH_SAMPLES.items():
        # 先印、等 30 ms 再問游標位置：Windows 上中間隔著 ConPTY，要讓外層終端機先畫完這個樣本
        got = _term_query("\x1b[6n", r"\x1b\[\d+;\d+R", timeout, pre="\r\x1b[2K" + text, settle=0.03)
        m = re.search(r"\x1b\[\d+;(\d+)R", got)
        out[name] = {"codepoints": " ".join(f"U+{ord(c):04X}" for c in text),
                     "terminal": int(m[1]) - 1 if m else None,
                     "prompt_toolkit": sum(get_cwidth(c) for c in text),
                     "wcwidth": wcswidth(text), "rich": cell_len(text)}
    sys.stdout.write("\r\x1b[2K")
    sys.stdout.flush()
    # 可信的前提：ASCII 量到 1 格、中文量到 2 格。否則回覆不是畫完樣本之後的游標位置（例如中間有人代答）
    out["valid"] = out["ascii"]["terminal"] == 1 and out["cjk"]["terminal"] == 2
    return out


def _child_exit(mode: str) -> None:
    """在 ConPTY 裡跑：真的 create_output()／create_input()，用 mode 指定的方式結束 run()。結束後印一行標記，
    父行程據此確認「還原序列」之後還有重印的對話紀錄與標記（輸出到這裡才算完整）。"""
    from prompt_toolkit.history import InMemoryHistory

    from penna.cli.screen import FullScreen

    async def main() -> None:
        with tempfile.TemporaryDirectory() as wd:
            screen = FullScreen(commands=[("help", "說明")], workdir=Path(wd), history=InMemoryHistory())
            preload(screen, 200)
            task = asyncio.create_task(screen.run())
            while screen.app.renderer.last_rendered_screen is None:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.5)                       # 第一幀之後：DECRQM 的回覆、再畫幾幀
            screen.console.print(EXIT_MARK_TEXT)
            await asyncio.sleep(0.2)
            if mode == "close":
                screen.close()
            elif mode == "cancel":
                task.cancel()
            elif mode == "exception":
                screen.app.exit(exception=RuntimeError("boom"))
            else:
                raise SystemExit(f"unknown mode {mode}")
            try:
                await task
            except (asyncio.CancelledError, RuntimeError):
                pass
            print(f"CHILD-DONE {mode}", flush=True)

    asyncio.run(main())


EXIT_MARK_TEXT = "last line before exit"
EXIT_PATHS = ("close", "cancel", "exception")
# (名稱, 開, 關)：結尾時最後一次「關」要在最後一次「開」之後
EXIT_MODES = [("alternate_screen", "\x1b[?1049h", "\x1b[?1049l"), ("mouse_1000", "\x1b[?1000h", "\x1b[?1000l"),
              ("mouse_1003", "\x1b[?1003h", "\x1b[?1003l"), ("mouse_1006", "\x1b[?1006h", "\x1b[?1006l"),
              ("bracketed_paste", "\x1b[?2004h", "\x1b[?2004l")]


def restored_tail(text: str, sync: str) -> dict:
    """父行程從 ConPTY 讀到的真實主機位元組，檢查結尾是不是還原好了（和 tests/test_screen_term.py 同一組條件）。
    每一項記 (最後一次開, 最後一次關)；ok = 有開過、而且最後一次關在最後一次開之後。"""
    def last(seq: str) -> int:
        return text.rfind(seq)

    checks: dict = {}
    for name, on, off in EXIT_MODES:
        checks[name] = {"last_on": last(on), "last_off": last(off), "ok": 0 <= last(on) < last(off)}
    checks["cursor_shown"] = {"last_hide": last("\x1b[?25l"), "last_show": last("\x1b[?25h"),
                              "ok": last("\x1b[?25l") < last("\x1b[?25h")}
    marks = re.findall(r"\x1b\[\?2026([hl])", text)           # 每個 BSU（h）後面緊接的一定是 ESU（l），而且最後不能停在 BSU
    paired = all(not (a == "h" and b == "h") for a, b in zip(marks, marks[1:])) and (not marks or marks[-1] == "l")
    checks["sync"] = {"bsu": marks.count("h"), "esu": marks.count("l"),
                      "ok": (marks.count("h") > 0 and paired) if sync == "1" else not marks}
    wrap_off, wrap_on = last("\x1b[?7l"), last("\x1b[?7h")
    checks["autowrap_on"] = {"last_off": wrap_off, "last_on": wrap_on, "ok": 0 <= wrap_off < wrap_on}
    off = last("\x1b[?1049l")
    checks["replay_after_leaving_alt_screen"] = {"mark_at": last(EXIT_MARK_TEXT), "left_alt_at": off,
                                                 "ok": last(EXIT_MARK_TEXT) > off >= 0}
    checks["child_finished_after_replay"] = {"ok": last("CHILD-DONE") > last(EXIT_MARK_TEXT) >= 0}
    return checks


def conpty_exit_checks() -> dict:
    """三種結束方式（正常 close、取消 task、app.exit(exception=)）× 同步輸出開／關，在 ConPTY 裡跑 penna 的全螢幕，
    驗證真實主機位元組的結尾。tests/terminal 用 --no-tui 啟動 penna，涵蓋不到這裡。"""
    if sys.platform != "win32":
        return {"skipped": "只在 Windows 量 ConPTY"}
    res: dict = {}
    for sync in ("1", "0"):
        for mode in EXIT_PATHS:
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                pty = _Pty([PY, str(Path(__file__).resolve()), "_child-exit", mode],
                           child_env(tmp, {"PENNA_SYNC_OUTPUT": sync}), tmp, keep=True)
                deadline = time.time() + 40
                while pty.alive() and time.time() < deadline:
                    time.sleep(0.05)
                pty.th.join(5)                              # 讀取執行緒讀到 EOF（子行程結束、ConPTY 關閉）
                finished = not pty.alive()
                text = "".join(pty.text)
                pty.kill()
            checks = restored_tail(text, sync)
            res[f"sync{sync}_{mode}"] = {"child_finished": finished, "bytes": len(text),
                                         "ok": finished and all(c["ok"] for c in checks.values()),
                                         "checks": checks, "tail": text[-160:]}
    res["all_ok"] = all(v["ok"] for k, v in res.items() if k != "all_ok")
    return res


def probe_conpty() -> dict:
    if sys.platform != "win32":
        return {"skipped": "只在 Windows 量 ConPTY"}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        out = tmp / "probe.json"
        pty = _Pty([PY, str(Path(__file__).resolve()), "_child-probe", str(out)], child_env(tmp), tmp, keep=True)
        deadline = time.time() + 15
        while not out.exists() and time.time() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        res = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"error": "沒有結果"}
        seen = "".join(pty.text)
        res["query_passed_through_to_host"] = "2026$p" in seen
        pty.kill()
        return res


# ---- 進入點 ----


def environment() -> dict:
    import platform
    from importlib import metadata

    import prompt_toolkit

    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                                text=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "--", "src"], cwd=ROOT, capture_output=True,
                                    text=True).stdout.strip())
    except OSError:
        commit, dirty = "?", None
    return {"commit": commit, "src_dirty": dirty, "python": sys.version.split()[0], "platform": platform.platform(),
            "prompt_toolkit": prompt_toolkit.__version__, "rich": metadata.version("rich"),
            "wcwidth": metadata.version("wcwidth"),
            "cpus": os.cpu_count(), "when": time.strftime("%Y-%m-%d %H:%M:%S")}


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["micro", "render", "conpty", "startup", "fastpath", "gc", "gc-stream", "gc-shape",
                                    "ptk-init", "importtime", "probe", "all", "conpty-exit", "_child-render", "_child-probe",
                                    "_child-exit"])
    p.add_argument("args", nargs="*")
    p.add_argument("--lines", type=int, default=10_000)
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--out", type=Path)
    p.add_argument("--sync", choices=["auto", "0", "1"], default="auto",
                   help="conpty：子行程的 PENNA_SYNC_OUTPUT（auto＝不設，靠 DECRQM 偵測）")
    a = p.parse_args(argv)
    if a.what == "_child-render":
        _child_render(a.args[0], int(a.args[1]))
        return
    if a.what == "_child-exit":
        _child_exit(a.args[0])
        return
    if a.what == "_child-probe":
        _child_probe(a.args[0])
        return
    if a.what == "probe":
        print(json.dumps({**probe_sync_output(), "widths": probe_widths()}, ensure_ascii=False, indent=2))
        return
    res: dict = {"env": environment()}
    todo = ["micro", "render", "conpty", "probe_conpty", "startup", "importtime"] if a.what == "all" else [a.what]
    for name in todo:
        t = time.perf_counter()
        print(f"== {name} …", file=sys.stderr, flush=True)
        if name == "micro":
            res[name] = micro(a.lines)
        elif name == "render":
            res["render_status_heavy"] = render_inprocess(a.lines, "heavy")
            res["render_status_stub"] = render_inprocess(a.lines, "stub")
            res["render_status_stub_stream_only"] = render_inprocess(a.lines, "stub", typing=False)   # 只串流、不打字：量只有輸出觸發的 fps
            res["render_status_stub_gc_freeze"] = render_inprocess(a.lines, "stub", gc_freeze="after_fill")
        elif name == "conpty":
            res[name] = render_conpty(a.lines, a.sync)
            res["probe_conpty"] = probe_conpty()
        elif name == "probe_conpty":
            continue
        elif name == "conpty-exit":
            res[name] = conpty_exit_checks()
        elif name == "startup":
            res[name] = startup(a.runs)
        elif name == "fastpath":                       # 快速路徑各段匯入成本與框架下限，交錯量
            res[name] = startup(a.runs, ["python_pass", *EXIT_VARIANTS, "min_ptk", "min_ptk_lean"],
                                early_check=False)
        elif name == "gc":
            res[name] = gc_timing(a.lines)
        elif name == "gc-stream":                      # 串流期間的 GC：現況、只 collect、轉 tuple、灌完後凍結
            res[name] = gc_timing(a.lines, cases=[(a.lines, m) for m in ("none", "collect", "tuple", "after_fill")])
        elif name == "gc-shape":
            res[name] = gc_shape(a.lines)
        elif name == "ptk-init":
            res[name] = ptk_init_skip()
        elif name == "importtime":
            res[name] = importtime_report()
        print(f"   {time.perf_counter() - t:.1f}s", file=sys.stderr, flush=True)
    text = json.dumps(res, ensure_ascii=False, indent=1)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(text, encoding="utf-8")
        print(f"寫入 {a.out}", file=sys.stderr)
    else:
        print(text)
    failed = []
    if not res.get("conpty-exit", {}).get("all_ok", True):
        failed.append("conpty-exit：有結束路徑沒還原好")
    if not res.get("conpty", {}).get("sync_check", {}).get("ok", True):
        failed.append("conpty：同步輸出的開關或輸入框不符預期（sync_check）")
    if failed:
        print("失敗：" + "；".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
