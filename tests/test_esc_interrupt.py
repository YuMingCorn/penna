"""Esc 中斷的完整行為：全螢幕 TUI、輸入框下方的 steering 讀取器、Web UI 三處一致。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from penna.cli.steering import _INTERRUPT, SteerInput

from .helpers.screen import Harness, until


# ---- 全螢幕 TUI（cli/screen.py）：快捷鍵說明 → 補全選單 → 中斷 → 閒置時 Esc Esc 清空 ----------------

class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_esc_closes_the_shortcuts_overlay_before_interrupting(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("?")
        await until(lambda: h.screen.show_shortcuts)
        h.keys("\x1b")
        await until(lambda: not h.screen.show_shortcuts)
        assert calls == []
        h.keys("\x1b")                                                     # 第二次 Esc 才中斷
        await until(lambda: calls == [1])


@pytest.mark.asyncio
async def test_esc_cancels_the_completion_menu_before_interrupting(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("/he")
        await until(lambda: h.screen.input_area.buffer.complete_state is not None)
        h.keys("\x1b")
        await until(lambda: h.screen.input_area.buffer.complete_state is None)
        assert calls == []
        h.keys("\x1b")
        await until(lambda: calls == [1])
        assert h.screen.input_area.text == "/he"


@pytest.mark.asyncio
async def test_esc_interrupts_a_running_request(tmp_path):
    async with Harness(tmp_path) as h:
        calls = []
        h.screen.is_idle = lambda: False
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "已中斷這次請求")
        assert calls == [1]


@pytest.mark.asyncio
async def test_double_esc_clears_the_draft_when_idle(tmp_path):
    clock = Clock()
    async with Harness(tmp_path, clock=clock) as h:
        calls = []
        h.router.on_interrupt = lambda: calls.append(1) or True
        h.keys("草稿")
        await until(lambda: h.screen.input_area.text == "草稿")
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "再按一次 Esc 清空輸入")
        clock.now += 0.3
        h.keys("\x1b")
        await until(lambda: h.screen.input_area.text == "")
        assert calls == []


# ---- steering 讀取器（cli/steering.py）：選單開著先關選單，否則結束並回 _INTERRUPT ----------------------

class FakeBuffer:
    def __init__(self, completions: list[str]) -> None:
        self.complete_state = SimpleNamespace(completions=completions) if completions else None
        self.cancelled = 0

    def cancel_completion(self) -> None:
        self.cancelled += 1
        self.complete_state = None


def press_steering_escape(buf: FakeBuffer) -> list:
    reader = SteerInput(SimpleNamespace(on_cycle_mode=None, on_interrupt=None))
    kb = reader._key_bindings()
    [binding] = [b for b in kb.bindings if b.keys == (Keys.Escape,) and b.handler.__name__ == "_escape"]
    exits: list = []
    event = SimpleNamespace(current_buffer=buf, app=SimpleNamespace(exit=lambda result=None: exits.append(result)))
    binding.handler(event)
    return exits


def test_steering_esc_cancels_an_open_completion_menu():
    buf = FakeBuffer(["/help"])
    assert press_steering_escape(buf) == []
    assert buf.cancelled == 1


def test_steering_esc_without_a_menu_interrupts():
    buf = FakeBuffer([])
    assert press_steering_escape(buf) == [_INTERRUPT]
    assert buf.cancelled == 0
