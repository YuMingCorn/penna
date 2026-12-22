"""VT 路徑的測試輔助：prompt_toolkit 的管線輸入加 DummyOutput，不需要真的終端機，各平台都能跑。

管線輸入吃的就是終端機會送來的 VT 序列，所以走的解析與按鍵綁定和真的 Linux／Windows Terminal 相同。
這裡的測試入口都是 penna 自己的程式（InputRouter 的主提示工廠、InputRouter.open_panel），
不是另外組一份：之後改了那兩個地方，這些測試會跟著量到。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from penna.cli.input_layer import InputRouter
from penna.cli.panels.panel import HINT_EDIT

from ..helpers.settings_panel import make_panel, text
from .keys import DOWN, ENTER, ESC


class HarnessError(RuntimeError):
    """測試輔助本身出了問題（頁面沒打開、預備的按鍵沒有生效）。不是 AssertionError，
    所以標了 xfail(raises=AssertionError) 的測試不會把它當成「預期中的失敗」吞掉。"""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise HarnessError(message)


async def wait_until(predicate: Callable[[], bool], timeout: float = 1.5) -> bool:
    """每 10 ms 檢查一次；回傳最後的結果而不是丟例外，讓呼叫端用 assert 顯示量到的值。"""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() >= end:
            return False
        await asyncio.sleep(0.01)
    return True


# ---- 主提示 ----

class MainPrompt:
    """penna 的主提示（InputRouter._build_prompt_session 建的 PromptSession），輸入來自管線。"""

    def __init__(self, session: Any, pipe: Any, task: asyncio.Task) -> None:
        self.session, self.pipe, self.task = session, pipe, task

    @property
    def text(self) -> str:
        return self.session.default_buffer.text

    @property
    def cursor(self) -> int:
        return self.session.default_buffer.cursor_position

    @property
    def submitted(self) -> bool:
        return self.task.done()

    async def send(self, data: str) -> None:
        self.pipe.send_text(data)

    async def wait(self, predicate: Callable[[], bool], timeout: float = 1.5) -> bool:
        return await wait_until(predicate, timeout)

    async def type(self, data: str) -> None:
        """打一段文字，等它全部進了輸入框。"""
        await self.send(data)
        require(await self.wait(lambda: self.text == data), f"打進去的文字沒有全部出現：{self.text!r}")


@contextlib.asynccontextmanager
async def main_prompt(workdir: Path, history: tuple[str, ...] = ()) -> AsyncIterator[MainPrompt]:
    """history：提示開起來之前，先以主提示送出的方式記進輸入歷史的字串（舊的在前）。"""
    prev_term = os.environ.get("TERM")
    if not prev_term or prev_term.lower() == "dumb":
        os.environ["TERM"] = "xterm-256color"
    try:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = InputRouter(None, workdir=workdir)._build_prompt_session()
            for entry in history:
                session.history.record(entry)
            task = asyncio.create_task(session.prompt_async("> "))
            try:
                require(await wait_until(lambda: session.app.is_running, 5), "主提示沒有啟動")
                yield MainPrompt(session, pipe, task)
            finally:
                if not task.done():
                    session.app.exit(result="")
                with contextlib.suppress(BaseException):
                    await task
    finally:
        if prev_term is None:
            os.environ.pop("TERM", None)
        else:
            os.environ["TERM"] = prev_term


# ---- Settings 頁 ----

class PanelHarness:
    """開著的 Settings 頁（Config 分頁）。畫面文字取自 panel.render()，就是 prompt_toolkit 每一幀畫出的內容。"""

    def __init__(self, panel: Any, pipe: Any, opened: asyncio.Task) -> None:
        self.panel, self.pipe, self.opened = panel, pipe, opened

    def screen(self) -> str:
        return text(self.panel.render(100, 30))

    @property
    def editing(self) -> bool:
        """畫面上是不是還在編輯（編輯中的提示列是「輸入新值後按 Enter 儲存…」）。"""
        return HINT_EDIT in self.screen()

    def field(self, key: str = "model") -> str | None:
        """key 那一列的值（拿掉指標、欄位名稱與右邊的範圍欄；空白也拿掉，免得游標方塊的空格干擾）。"""
        for line in self.screen().splitlines():
            if line.startswith("❯ " + key):
                value = line[2:].removeprefix(key).rstrip().removesuffix("user（自動產生）").rstrip().removesuffix("—")
                return "".join(value.split())
        return None

    async def send(self, data: str) -> None:
        self.pipe.send_text(data)

    async def wait(self, predicate: Callable[[], bool], timeout: float = 1.5) -> bool:
        return await wait_until(predicate, timeout)

    async def edit_model_field(self) -> None:
        """移到 model 那一列、按 Enter 進入編輯：欄位預填目前的值 a。"""
        await self.send(DOWN * 3)
        require(await self.wait(lambda: self.field() is not None), "游標沒有移到 model 列")
        await self.send(ENTER)
        require(await self.wait(lambda: self.editing), "沒有進入編輯")
        require(self.field() == "a", f"編輯欄位沒有預填目前的值：{self.field()!r}")

    async def close(self) -> None:
        """用 Esc 關掉頁面（編輯中的第一下只取消編輯，所以最多按三下）。"""
        for _ in range(3):
            if self.opened.done():
                break
            was_editing = self.editing
            await self.send(ESC)
            if was_editing:        # 這一下 Esc 只取消編輯，頁面還開著；等編輯結束再按下一下，免得兩個 Esc 黏成 Alt+Esc
                await self.wait(lambda: not self.editing, 3)
            else:
                await asyncio.wait({self.opened}, timeout=3)
        require(await asyncio.wait_for(self.opened, 5) is True, "Settings 頁沒有正常關閉")


@contextlib.asynccontextmanager
async def settings_panel(workdir: Path) -> AsyncIterator[PanelHarness]:
    """用 InputRouter.open_panel 開 Settings 頁，輸入換成管線。寫法同 tests/test_settings_panel.py 的一般 TTY 測試。"""
    with create_pipe_input() as pipe:
        class PipeRouter(InputRouter):
            is_interactive_tty = True

            def _tty_panel_sync(self, panel):
                with create_app_session(input=pipe, output=DummyOutput()):
                    return super()._tty_panel_sync(panel)

        router = PipeRouter(None, workdir=workdir)
        router._loop, router._started = asyncio.get_running_loop(), True
        router._tty_session = object()                    # 不建真的 PromptSession（它要真的主控台）
        panel, _ = make_panel(tab="Config")
        opened = asyncio.create_task(router.open_panel(panel))
        harness = PanelHarness(panel, pipe, opened)
        try:
            yield harness
        finally:
            await harness.close()
