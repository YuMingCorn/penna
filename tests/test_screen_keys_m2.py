"""中斷與離開的按鍵（cli/screen.py 的 _bindings）：Esc 中斷、Ctrl-C 與 Ctrl-D 按兩次才離開、Esc Esc 清空、Ctrl-X Ctrl-S。"""

from __future__ import annotations

import asyncio

import pytest

from .helpers.screen import Harness, until


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def quits(h: Harness) -> bool:
    try:
        await asyncio.wait_for(h.router.next_prompt(), 1)
    except EOFError:
        return True
    except TimeoutError:
        return False
    return False


@pytest.mark.asyncio
async def test_esc_while_running_interrupts_once_and_keeps_the_draft(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "已中斷這次請求")
        assert calls == [1] and h.screen.input_area.text == "草稿"


@pytest.mark.asyncio
async def test_esc_closes_the_completion_menu_without_interrupting(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("/he")
        await until(lambda: h.screen.input_area.buffer.complete_state is not None)
        h.keys("\x1b")
        await until(lambda: h.screen.input_area.buffer.complete_state is None)
        assert calls == [] and h.screen.input_area.text == "/he"


@pytest.mark.asyncio
async def test_esc_esc_clears_the_draft_into_history(tmp_path):
    clock = Clock()
    async with Harness(tmp_path, clock=clock) as h:
        h.keys("寫一半")
        await until(lambda: h.screen.input_area.text == "寫一半")
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "再按一次 Esc 清空輸入")
        assert h.screen.input_area.text == "寫一半"
        clock.now += 0.5
        h.keys("\x1b")
        await until(lambda: h.screen.input_area.text == "")
        h.keys("\x1b[A")                                                   # ↑ 找回剛清掉的草稿
        await until(lambda: h.screen.input_area.text == "寫一半")


@pytest.mark.asyncio
async def test_a_slow_second_esc_starts_over(tmp_path):
    clock = Clock()
    async with Harness(tmp_path, clock=clock) as h:
        h.keys("寫一半")
        await until(lambda: h.screen.input_area.text == "寫一半")
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "再按一次 Esc 清空輸入")
        h.screen.notice = ""
        clock.now += 2
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "再按一次 Esc 清空輸入")
        assert h.screen.input_area.text == "寫一半"


@pytest.mark.asyncio
async def test_ctrl_c_while_running_clears_the_draft_first_then_interrupts(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys("\x03")
        await until(lambda: h.screen.notice == "再按一次 Ctrl-C 中斷")
        assert calls == [] and h.screen.input_area.text == ""
        h.keys("\x03")
        await until(lambda: h.screen.notice == "已中斷這次請求")
        assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("key, window", [("\x03", 2.0), ("\x04", 0.8)])
async def test_quitting_takes_a_second_press_within_the_window(tmp_path, key, window):
    clock = Clock()
    async with Harness(tmp_path, clock=clock) as h:
        h.keys(key)
        await until(lambda: h.screen.notice.startswith("再按一次"))
        clock.now += window + 0.1
        h.keys(key)                                                        # 太慢：只是重新提示
        assert not await quits(h)
        clock.now += window - 0.1
        h.keys(key)
        assert await quits(h)


@pytest.mark.asyncio
async def test_ctrl_x_ctrl_s_interrupts_only_when_something_is_queued(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("\x18\x13")
        await until(lambda: h.screen.notice == "沒有排隊的訊息")
        assert calls == []
        h.keys("下一步\r")
        await until(lambda: any(h.screen.waiting()))
        h.keys("\x18\x13")
        await until(lambda: h.screen.notice == "已中斷，接著送出排隊的訊息")
        assert calls == [1]
        h.keys("\x13")                                                     # 單按 Ctrl-S 不算
        await asyncio.sleep(0.2)
        assert calls == [1]


@pytest.mark.asyncio
async def test_typing_between_ctrl_x_and_ctrl_s_cancels_it(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("下一步\r")
        await until(lambda: any(h.screen.waiting()))
        h.keys("\x18")
        await asyncio.sleep(0.15)
        h.keys("hi")
        await until(lambda: h.screen.input_area.text == "hi")
        h.keys("\x13")
        await asyncio.sleep(0.2)
        assert calls == []


@pytest.mark.asyncio
async def test_an_unbound_alt_key_does_not_interrupt(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("\x1bx")                                                    # Alt+x：沒有綁定
        h.keys("a\x1b\rb")                                                 # Alt+Enter 照舊換行
        await until(lambda: h.screen.input_area.text == "a\nb")
        assert calls == []


@pytest.mark.asyncio
async def test_a_lone_ctrl_s_still_starts_a_forward_search(tmp_path):
    async with Harness(tmp_path) as h:
        h.keys(chr(0x13))
        await until(lambda: h.screen.app.layout.is_searching)
