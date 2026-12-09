"""全螢幕在第一幀之前只載入 prompt_toolkit 和幾個很小的模組（cli/screen.py），其餘的事等用到才做。

- 在全新的直譯器裡匯入、建構、畫出第一幀：Rich、httpx、runtime、render、input_layer、panel 都還沒載入；
- 斜線指令與輸入歷史可以事後接上（set_commands、set_history），接上之後補全、↑、Ctrl-R 都照常；
- Settings 頁的按鍵在第一次開頁面時才加進去，仍然優先於一般按鍵。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from penna.cli.input_layer import InputRouter
from penna.cli.screen import FullScreen

from .helpers.screen import transcript_text, until


@asynccontextmanager
async def running(tmp_path: Path, **kw):
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=DummyOutput(), guard_s=0, **kw)
        task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.is_running)
        try:
            yield screen, inp
        finally:
            screen.close()
            await task


# ---- 啟動期間打的字：輸入層還沒接上，行要留著，接上之後照順序交出去 ----

def attach_router(screen: FullScreen, tmp_path: Path) -> InputRouter:
    router = InputRouter(None, workdir=tmp_path)
    router.attach_screen(screen)
    router.start()
    return router


@pytest.mark.asyncio
async def test_lines_sent_before_the_input_layer_attached_are_echoed_and_handled_in_order_afterwards(tmp_path):
    async with running(tmp_path) as (screen, inp):
        inp.send_text("first question\r")
        inp.send_text("/help\r")
        await until(lambda: "> /help" in transcript_text(screen))
        assert "> first question" in transcript_text(screen)         # 當下就看得到自己送出的字
        router = attach_router(screen, tmp_path)
        assert await asyncio.wait_for(router.next_prompt(), 5) == "first question"
        assert await asyncio.wait_for(router.next_prompt(), 5) == "/help"
        inp.send_text("typed afterwards\r")
        assert await asyncio.wait_for(router.next_prompt(), 5) == "typed afterwards"


