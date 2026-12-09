"""Helpers moved out of tests/test_screen_redraw.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import time

from penna.cli.screen import FullScreen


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
