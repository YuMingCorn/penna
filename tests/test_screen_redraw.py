"""全螢幕的重繪節奏（cli/screen.py）：閒置零重繪、輸出觸發的重繪合併成約每 FRAME_S 一次、按鍵立刻重繪、
狀態列不會停在舊值。

用 prompt_toolkit 的 pipe input 與 DummyOutput 驅動真的 Application，在 after_render 數幀，
並從 renderer.last_rendered_screen 讀「真的畫出來的」那一列文字。節拍常數（FRAME_S、TICK_S、IDLE_POLL_S、
BUSY_LINGER_S、STATUS_TTL_S）在呼叫時才讀模組變數，所以測試可以縮短它們；每個測試都在 2 秒內。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.text import Text

import penna.cli.screen as screen_mod
from penna.cli.screen import SPINNER, FullScreen, fmt_elapsed
from penna.cli.tui_state import Activity

from .test_screen import Harness, transcript_text, until


def tune(monkeypatch, **values: float) -> None:
    for name, value in values.items():
        monkeypatch.setattr(screen_mod, name, value, raising=False)


class Frames:
    """數 after_render（每畫完一幀一次）。"""

    def __init__(self, screen: FullScreen) -> None:
        self.times: list[float] = [time.monotonic()]
        screen.app.after_render += lambda _app: self.times.append(time.monotonic())

    def __len__(self) -> int:
        return len(self.times) - 1

    async def settle(self, quiet: float = 0.2, timeout: float = 3.0) -> None:
        """等到至少 quiet 秒沒有新的幀（啟動時的幾幀、歷史載入的重繪）。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if time.monotonic() - self.times[-1] >= quiet:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("frames never settled")


def rows(h: Harness) -> list[str]:
    """最近一幀真的畫在畫面上的每一列文字。"""
    s = h.screen.app.renderer.last_rendered_screen
    return ["".join(r[x].char for x in sorted(r)).rstrip() for _, r in sorted(s.data_buffer.items())]


def bar(h: Harness) -> str:
    """畫面最底下那一列＝狀態列。"""
    return rows(h)[-1]


def ticker_alive(h: Harness) -> bool:
    """FullScreen 自己開的背景工作（狀態計時器）還活著嗎。prompt_toolkit 自己的背景工作不算。"""
    return any("FullScreen" in t.get_coro().__qualname__ for t in h.screen.app._background_tasks)


class Counted:
    """會數自己被呼叫幾次的 status_fn。"""

    def __init__(self, text=lambda: "s") -> None:
        self.calls = 0
        self.text = text

    def __call__(self) -> Text:
        self.calls += 1
        return Text(self.text())


class Busy:
    """模擬 app.py：is_idle 是「沒有請求在跑」。"""

    def __init__(self, h: Harness, on: bool = False) -> None:
        self.on = on
        h.screen.is_idle = lambda: not self.on


# ---- 閒置 ----

@pytest.mark.asyncio
async def test_idle_draws_no_frames_and_does_not_recompute_the_status(tmp_path, monkeypatch):
    tune(monkeypatch, IDLE_POLL_S=0.05, BUSY_LINGER_S=0.2)
    async with Harness(tmp_path) as h:
        Busy(h)
        status = Counted(lambda: "idle status")
        h.screen.status_fn = status
        frames = Frames(h.screen)
        await frames.settle(quiet=0.4)
        before, calls = len(frames), status.calls
        await asyncio.sleep(1.1)                        # 計時器在閒置時醒了約 20 次，只看有沒有變忙
        assert len(frames) == before
        assert status.calls == calls
        assert "idle status" in bar(h)


# ---- 請求執行中：狀態列自己會變，要靠計時器畫出來 ----

@pytest.mark.asyncio
async def test_busy_status_that_changes_keeps_redrawing(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05, STATUS_TTL_S=0.05, BUSY_LINGER_S=0.2)
    n = [0]

    def status() -> Text:
        n[0] += 1
        return Text(f"tick {n[0]}" if busy.on else "idle")

    async with Harness(tmp_path) as h:
        busy = Busy(h)
        h.screen.status_fn = status
        frames = Frames(h.screen)
        await frames.settle()
        before = len(frames)
        busy.on = True
        h.screen.write("> go\n")
        await asyncio.sleep(0.8)
        assert len(frames) - before >= 5
        assert "tick" in bar(h)
        busy.on = False
        await until(lambda: "idle" in bar(h), timeout=0.5)
        await frames.settle()
        before, calls = len(frames), n[0]
        await asyncio.sleep(0.5)                        # 請求結束之後計時器只看有沒有變忙：不算、不畫
        assert len(frames) == before and n[0] == calls


@pytest.mark.asyncio
async def test_busy_with_constant_status_draws_nothing_extra(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05, STATUS_TTL_S=0.05, BUSY_LINGER_S=0.2)
    async with Harness(tmp_path) as h:
        Busy(h, on=True)
        status = Counted(lambda: "constant")
        h.screen.status_fn = status
        frames = Frames(h.screen)
        h.screen.write("> go\n")
        await frames.settle()
        assert "constant" in bar(h)
        before, calls = len(frames), status.calls
        await asyncio.sleep(0.8)
        assert status.calls > calls                     # 請求還在跑：計時器一直在重算
        assert len(frames) == before                    # 但狀態沒變，就一幀也不畫


@pytest.mark.asyncio
async def test_status_shows_busy_when_request_starts_after_the_submit_echo(tmp_path, monkeypatch):
    """run_prompt 在送出之後才設 interrupter.request：計時器要在送出的回顯之後繼續等一陣子。"""
    tune(monkeypatch, TICK_S=0.05, STATUS_TTL_S=0.05, BUSY_LINGER_S=0.6)
    async with Harness(tmp_path) as h:
        busy = Busy(h)
        h.screen.status_fn = lambda: Text("doing…" if busy.on else "idle")
        await until(lambda: "idle" in bar(h))
        h.screen.write("\n> hello\n")
        await asyncio.sleep(0.3)
        busy.on = True
        await until(lambda: "doing…" in bar(h), timeout=0.4)


@pytest.mark.asyncio
async def test_status_shows_busy_when_a_request_starts_long_after_any_output(tmp_path, monkeypatch):
    """斜線指令安靜地做完事才交給模型：請求開始時離最後一次寫入很久，中間也沒有任何輸出或按鍵。"""
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.1, STATUS_TTL_S=0.05, BUSY_LINGER_S=0.2)
    async with Harness(tmp_path) as h:
        busy = Busy(h)
        h.screen.status_fn = lambda: Text("doing…" if busy.on else "idle")
        await until(lambda: "idle" in bar(h))
        h.screen.write("> /slow-command\n")
        await asyncio.sleep(0.6)                        # 超過 BUSY_LINGER_S，計時器回到閒置節奏
        busy.on = True
        await until(lambda: "doing…" in bar(h), timeout=0.5)


@pytest.mark.asyncio
async def test_request_end_forces_a_fresh_status_then_goes_quiet(tmp_path, monkeypatch):
    """TTL 很長：請求一結束，靠忙變閒時那次不看 TTL 的重算才能很快換成閒置的狀態列；之後 0 幀、不再重算。"""
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05, STATUS_TTL_S=1.0, BUSY_LINGER_S=0.2)
    calls = [0]

    def status() -> Text:
        calls[0] += 1
        return Text("doing…" if busy.on else "idle")

    async with Harness(tmp_path) as h:
        busy = Busy(h, on=True)
        h.screen.status_fn = status
        frames = Frames(h.screen)
        h.screen.write("> go\n")
        await until(lambda: "doing…" in bar(h))
        await asyncio.sleep(0.4)                        # 超過寫入後的忙碌窗口：靠「請求在跑」維持忙碌
        busy.on = False
        await until(lambda: "idle" in bar(h), timeout=0.35)
        await frames.settle()
        before, n = len(frames), calls[0]
        await asyncio.sleep(0.6)
        assert len(frames) == before
        assert calls[0] == n


@pytest.mark.asyncio
async def test_ticker_survives_an_unexpected_status_error(tmp_path, monkeypatch):
    """status_fn 拋了沒預料到的例外（KeyError）：這一次放棄，計時器照跑，狀態列恢復後就畫出來。"""
    tune(monkeypatch, TICK_S=0.05, STATUS_TTL_S=0.05, BUSY_LINGER_S=0.2)
    mode = ["ok"]

    def status() -> Text:
        if mode[0] == "boom":
            raise KeyError("boom")
        return Text(f"status {mode[0]}")

    async with Harness(tmp_path) as h:
        Busy(h, on=True)
        h.screen.status_fn = status
        await until(lambda: "status ok" in bar(h))
        h.screen.write("> go\n")
        await asyncio.sleep(0.15)                     # 這一幀畫完之後沒有東西會再重繪，只剩計時器在算
        mode[0] = "boom"
        await asyncio.sleep(0.3)                        # 好幾次計時器重算都拋例外
        assert ticker_alive(h)
        mode[0] = "back"
        await until(lambda: "status back" in bar(h), timeout=0.5)


@pytest.mark.asyncio
async def test_write_during_a_render_keeps_its_frame_timer(tmp_path, monkeypatch):
    """畫的途中來了一塊輸出（run() 期間 stdout 指向對話紀錄，status_fn 裡的 print 或警告就會）：
    這一幀沒畫到它，排好的計時器不能因為這一幀畫完就被取消。"""
    tune(monkeypatch, FRAME_S=0.5)
    fired = [False]

    async with Harness(tmp_path) as h:
        frames = Frames(h.screen)
        await frames.settle()

        def status() -> Text:
            if not fired[0]:
                fired[0] = True
                h.screen.write("late chunk\n")
            return Text("s")

        h.screen.status_fn = status                     # setter 重繪；status_fn 在這一幀裡執行
        await until(lambda: fired[0], timeout=1.0)
        await asyncio.sleep(0.1)
        assert not any("late chunk" in r for r in rows(h))
        await until(lambda: any("late chunk" in r for r in rows(h)), timeout=1.0)


@pytest.mark.asyncio
async def test_assigning_status_fn_draws_it_without_any_other_event(tmp_path):
    """app.py 在畫面開著之後才接上 status_fn，之後不一定還有輸出：接上的那一刻就要畫。"""
    async with Harness(tmp_path) as h:
        Busy(h)
        frames = Frames(h.screen)
        await frames.settle()
        h.screen.status_fn = lambda: Text("hello bar")
        await until(lambda: "hello bar" in bar(h), timeout=0.3)


@pytest.mark.asyncio
async def test_mode_cycle_redraws_the_status_with_a_fresh_compute(tmp_path):
    mode = ["default"]
    async with Harness(tmp_path) as h:
        Busy(h)
        h.screen.status_fn = lambda: Text(f"mode {mode[0]}")
        h.router.on_cycle_mode = lambda: mode.__setitem__(0, "plan") or "plan"
        await until(lambda: "mode default" in bar(h))
        h.keys("\x1b[Z")
        await until(lambda: "mode plan" in bar(h), timeout=0.4)


def test_status_is_not_recomputed_on_every_render_while_nothing_changes(tmp_path, monkeypatch):
    tune(monkeypatch, STATUS_TTL_S=0.05)
    calls = [0]

    def status() -> Text:
        calls[0] += 1
        return Text("s")

    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput())
        screen.status_fn = status
        for _ in range(5):
            screen._status_fragments()
        assert calls[0] == 1                            # 冷快取算一次，之後同一段時間內都讀快取
        time.sleep(0.08)
        screen._status_fragments()
        assert calls[0] == 1                            # 過了 TTL 但沒有新輸出：閒置時最多每 STATUS_IDLE_S 一次
        screen.write("new output\n")
        screen._status_fragments()
        assert calls[0] == 2                            # 有新輸出而且過了 TTL：重算


# ---- 輸出觸發的重繪合併 ----

@pytest.mark.asyncio
async def test_burst_of_writes_is_coalesced_and_the_last_chunk_is_drawn(tmp_path, monkeypatch):
    frame_s = 0.15
    tune(monkeypatch, FRAME_S=frame_s)
    async with Harness(tmp_path) as h:
        frames = Frames(h.screen)
        await frames.settle()
        n_chunks = 40
        start = time.monotonic()
        for i in range(n_chunks):
            h.screen.write(f"chunk {i}\n")
            await asyncio.sleep(0.003)
        burst = time.monotonic() - start
        await until(lambda: any("chunk 39" in r for r in rows(h)), timeout=1.0)    # 最後一塊一定會畫出來
        assert len(frames) <= burst / frame_s + 2
        assert len(frames) <= n_chunks // 3
        await frames.settle()
        before = len(frames)
        await asyncio.sleep(0.4)
        assert len(frames) == before                    # 畫完最後一塊之後沒有多餘的幀


@pytest.mark.asyncio
async def test_key_press_is_drawn_without_waiting_for_the_frame_timer(tmp_path, monkeypatch):
    tune(monkeypatch, FRAME_S=1.0)
    async with Harness(tmp_path) as h:
        frames = Frames(h.screen)
        await frames.settle()
        h.screen.write("pending\n")                     # 距上一幀才 0.2 秒：這一塊要等計時器（約 0.8 秒）
        await asyncio.sleep(0.05)
        assert not any("pending" in r for r in rows(h))
        sent = time.monotonic()
        h.keys("x")
        await until(lambda: any("> x" in r for r in rows(h)), timeout=0.3)
        assert time.monotonic() - sent < 0.3
        assert any("pending" in r for r in rows(h))     # 按鍵這一幀把已寫入的輸出一起畫了
        await frames.settle(quiet=0.1)                  # 補全和自動建議是非同步的，結果晚到會再畫一幀（機器忙時才看得到）
        before = len(frames)
        await asyncio.sleep(1.0)                        # 原本排好的計時器已經沒有事可做：不再多畫一幀
        assert len(frames) == before


@pytest.mark.asyncio
async def test_write_from_another_thread_is_drawn(tmp_path, monkeypatch):
    tune(monkeypatch, FRAME_S=0.05)
    async with Harness(tmp_path) as h:
        await asyncio.to_thread(h.screen.write, "from thread\n")
        await until(lambda: any("from thread" in r for r in rows(h)), timeout=1.0)


# ---- 生命週期 ----

@pytest.mark.asyncio
async def test_write_before_run_and_after_close_leaves_nothing_pending(tmp_path, monkeypatch):
    tune(monkeypatch, FRAME_S=0.5, TICK_S=0.05, BUSY_LINGER_S=0.3)

    def pending(screen: FullScreen) -> tuple:
        return getattr(screen, "_frame_timer", None), getattr(screen, "_ticker", None)

    h = Harness(tmp_path)
    screen = h.screen
    screen.status_fn = lambda: Text("s")
    screen.write("before run\n")
    assert pending(screen) == (None, None)

    await h.__aenter__()
    frames = Frames(screen)
    await frames.settle()
    screen.write("line 0\n")
    await until(lambda: any("line 0" in r for r in rows(h)), timeout=1.0)
    screen.write("line 1\n")                            # 剛畫完：這一塊要等計時器；狀態計時器也在跑
    frame_timer, ticker = pending(screen)
    assert frame_timer is not None and ticker is not None
    await h.__aexit__(None, None, None)                 # 關閉時兩者都還排著：run() 結束要把它們收掉
    assert pending(screen) == (None, None)

    screen.write("after close\n")
    assert pending(screen) == (None, None)
    text = transcript_text(screen)
    assert "before run" in text and "line 1" in text and "after close" in text


# ---- 活動列：請求執行中才有的一列，在分隔線正上方 ----

class FakeClock:
    """FullScreen(clock=...) 的假時鐘：活動列的已經過秒數用它算，不去動 time.monotonic（asyncio 自己也用它）。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def set_activity(h: Harness, label: str, started: float) -> None:
    """started 是整個請求開始的時刻（AppState.request_started），不是這個標籤開始的時刻。"""
    h.screen.ui.store.update(lambda s: replace(s, activity=Activity(label), request_started=started))


def clear_activity(h: Harness) -> None:
    h.screen.ui.store.update(lambda s: replace(s, activity=None, request_started=None))


def activity_row(h: Harness) -> str | None:
    """活動列的文字；輸入框下面的操作提示也寫著「Esc 中斷」，所以認「(秒數 · Esc 中斷)」。"""
    return next((r for r in rows(h) if re.search(r"\(\d+(\.\d)?s · Esc 中斷\)$", r)), None)


def test_elapsed_seconds_read_like_the_done_summary_but_zero_is_shown():
    assert [fmt_elapsed(x) for x in (0, 0.04, 3.2, 9.94, 12.4, 75.0, -1.0)] == [
        "0.0s", "0.0s", "3.2s", "9.9s", "12s", "1m15s", "0.0s"]


@pytest.mark.asyncio
async def test_activity_row_shows_the_label_and_elapsed_time_only_while_a_request_runs(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05)
    clock = FakeClock()
    async with Harness(tmp_path, clock=clock) as h:
        Busy(h)
        frames = Frames(h.screen)
        await frames.settle()
        window = h.screen._output_window
        idle_height = window.render_info.window_height
        assert activity_row(h) is None

        set_activity(h, "思考中", started=clock() - 12.4)
        await until(lambda: activity_row(h) is not None, timeout=1.0)
        row = activity_row(h)
        assert row[0] in SPINNER and row[1] == " "
        assert row.endswith("思考中… (12s · Esc 中斷)")
        assert window.render_info.window_height == idle_height - 1      # 多出來的一列是從對話紀錄讓出來的
        below = rows(h)[rows(h).index(row) + 1]
        assert set(below) == {"─"}                                     # 就在輸入框上方的分隔線正上方

        clock.now += 3.0                                              # 時間只往前走：已經過的秒數畫的時候才算
        await until(lambda: "(15s · Esc 中斷)" in (activity_row(h) or ""), timeout=1.0)

        clear_activity(h)
        await until(lambda: activity_row(h) is None, timeout=1.0)
        await frames.settle()
        assert window.render_info.window_height == idle_height          # 閒置的時候不佔列，版面不會跳


@pytest.mark.asyncio
async def test_activity_row_turns_once_per_tick_and_a_burst_of_output_does_not_spin_it(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05)
    async with Harness(tmp_path) as h:
        Busy(h)
        glyphs: list[str] = []
        h.screen.app.after_render += lambda _app: (
            glyphs.append((activity_row(h) or " ")[0]) if h.screen.app.renderer.last_rendered_screen else None)
        set_activity(h, "回覆中", started=h.screen.clock())
        await asyncio.sleep(0.5)
        assert len(set(glyphs) & set(SPINNER)) >= 4                     # 約 10 個 tick：轉過好幾個字元
        spin = h.screen._spin
        for i in range(30):                                             # 輸出把畫面重繪得很勤，但轉圈只跟計時器
            h.screen.write(f"line {i}\n")
        assert h.screen._spin == spin


def test_activity_row_stays_one_row_and_within_the_width_at_every_width(tmp_path):
    from prompt_toolkit.output import DummyOutput as _Dummy
    from prompt_toolkit.utils import get_cwidth

    clock = FakeClock()
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=_Dummy(), clock=clock)
        long_label = "執行 " + "很長的工具名稱" * 6 + "：" + "進度說明" * 8
        screen.ui.store.update(lambda s: replace(s, activity=Activity(long_label), request_started=clock() - 125.0))
        for width in (120, 60, 40, 30, 20, 12, 8, 4, 2):
            screen.transcript.resize(width, 24)
            text = "".join(t for _, t in screen._activity_fragments())
            assert "\n" not in text and get_cwidth(text) <= width, (width, text)
        screen.transcript.resize(30, 24)
        text = "".join(t for _, t in screen._activity_fragments())
        assert text.startswith("· 執行 很長") and "…" in text and text.endswith("(2m5s)")   # 窄了先丟「Esc 中斷」，標籤縮短，秒數還在
        screen.ui.store.update(lambda s: replace(s, activity=Activity("執行 Read"), request_started=clock() - 125.0))
        screen.transcript.resize(80, 24)
        short = "".join(t for _, t in screen._activity_fragments())
        assert short.endswith("執行 Read… (2m5s · Esc 中斷)")


def test_the_activity_row_shows_the_time_since_the_request_began_across_label_changes(tmp_path):
    from prompt_toolkit.output import DummyOutput as _Dummy

    clock = FakeClock()
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=_Dummy(), clock=clock)
        screen.transcript.resize(80, 24)
        began = clock()
        screen.ui.store.update(lambda s: replace(s, activity=Activity("處理中"), request_started=began))

        def shown() -> str:
            return "".join(t for _, t in screen._activity_fragments())

        clock.now += 7.0
        assert shown().endswith("處理中… (7.0s · Esc 中斷)")
        screen.ui.store.update(lambda s: replace(s, activity=Activity("回覆中")))   # 換階段，計時不歸零
        clock.now += 8.0
        assert shown().endswith("回覆中… (15s · Esc 中斷)")
        screen.ui.store.update(lambda s: replace(s, activity=Activity("執行 Read")))
        clock.now += 30.0
        assert shown().endswith("執行 Read… (45s · Esc 中斷)")


@pytest.mark.asyncio
async def test_an_idle_screen_with_a_status_function_still_draws_no_frames(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05, BUSY_LINGER_S=0.2)
    async with Harness(tmp_path) as h:
        Busy(h)
        status = Counted(lambda: "idle status")
        h.screen.status_fn = status
        frames = Frames(h.screen)
        await frames.settle(quiet=0.4)
        before, calls = len(frames), status.calls
        await asyncio.sleep(1.0)                        # 計時器每 0.05 秒醒一次（約 20 次），一次也沒有重繪、沒有重算
        assert len(frames) == before and status.calls == calls
        assert activity_row(h) is None


@pytest.mark.asyncio
async def test_the_ticker_draws_a_frame_per_tick_while_an_activity_is_set_and_stops_when_it_clears(tmp_path, monkeypatch):
    tune(monkeypatch, TICK_S=0.05, IDLE_POLL_S=0.05, BUSY_LINGER_S=0.2)
    async with Harness(tmp_path) as h:
        Busy(h)
        h.screen.status_fn = Counted(lambda: "idle status")
        frames = Frames(h.screen)
        await frames.settle(quiet=0.4)
        before = len(frames)

        set_activity(h, "思考中", started=h.screen.clock())
        await asyncio.sleep(0.6)
        drawn = len(frames) - before
        assert 6 <= drawn <= 14, drawn                  # 每個 tick（0.05 秒）一幀，約 12 個；不是輸出那種每 1/30 秒一幀

        clear_activity(h)
        await frames.settle()
        before = len(frames)
        await asyncio.sleep(0.6)                        # 活動列收起來之後什麼都不畫
        assert len(frames) == before
        assert activity_row(h) is None
