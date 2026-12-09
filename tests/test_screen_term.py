"""全螢幕介面的終端機層：同步輸出（DEC 2026）、終端機還原、離開時的重印方式、國旗的寬度。

用 prompt_toolkit 的 pipe input 驅動真的 Application，輸出是一個 Vt100_Output（開著滑鼠追蹤）寫進「錄音終端機」：
每一次 flush 記成一筆，所以能檢查「BSU、整幀、ESU 在同一次寫入裡」，也能檢查整段位元組結尾是不是還原好了。

結束 run() 的路徑：正常 close()、取消執行 run() 的 task（asyncio.run 收到 Ctrl+C 就是取消主 task）、app.exit(exception=)、
最後一幀畫失敗、第一幀畫失敗。畫面途中（第一幀與最後一幀之外）畫失敗不會結束 run()：prompt_toolkit 的重繪是迴圈裡排好的
callback，例外交給事件迴圈的例外處理，程式照常執行，所以那條路只確認「例外去了哪裡」。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from rich.text import Text

from penna.cli.screen import FullScreen
from penna.cli.term import BSU, ESU

from .helpers.screen import until
from .helpers.screen_term import Terminal, assert_restored

@pytest.fixture(autouse=True)
def colors_and_sync_from_the_test_not_the_shell(monkeypatch):
    """NO_COLOR（Rich 就不產生顏色）、PROMPT_TOOLKIT_COLOR_DEPTH、COLORTERM（VS Code 等終端機會設）與 PENNA_SYNC_OUTPUT
    是 shell 的環境，不是這些測試要驗證的東西。要驗證環境變數的測試自己用 monkeypatch.setenv 設。"""
    for name in ("NO_COLOR", "PROMPT_TOOLKIT_COLOR_DEPTH", "COLORTERM", "PENNA_SYNC_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PENNA_KITTY_KEYS", "0")      # 這些測試數的是每一次寫入；kitty 協定的測試自己打開


class Session:
    def __init__(self, tmp_path: Path, *, depth: ColorDepth = ColorDepth.DEPTH_24_BIT) -> None:
        self.term = Terminal()
        self.output = Vt100_Output(self.term, lambda: Size(rows=24, columns=80), term="xterm-256color",
                                   default_color_depth=depth, enable_cpr=False)
        self._pipe = create_pipe_input()
        self.inp = self._pipe.__enter__()
        self.screen = FullScreen(workdir=tmp_path, input=self.inp, output=self.output, mouse=True, guard_s=0)
        self.task: asyncio.Task | None = None

    def begin(self) -> None:
        self.task = asyncio.create_task(self.screen.run())

    async def start(self) -> Session:
        self.begin()
        await until(lambda: self.screen.app.renderer.last_rendered_screen is not None)     # 第一幀畫完
        return self

    async def finish(self, how: str) -> None:
        """用 how 指定的方式結束 run()，等它真的結束。例外照 how 的約定丟出來。"""
        try:
            if how == "close":
                self.screen.close()
                await self.task
            elif how == "cancel":
                self.task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await self.task
            elif how == "exception":
                self.screen.app.exit(exception=RuntimeError("boom"))
                with pytest.raises(RuntimeError, match="boom"):
                    await self.task
            else:
                raise AssertionError(how)
        finally:
            self._pipe.__exit__(None, None, None)

    def failing_status(self) -> dict:
        """狀態列的資料來源：flag['boom'] 為 True 時丟 KeyError（_compute_status 只接 RuntimeError 等，KeyError 會一路丟進 render）。"""
        flag = {"boom": False}

        def status() -> Text:
            if flag["boom"]:
                raise KeyError("boom")
            return Text("ok")

        self.screen.status_fn = status
        return flag

    def rearm_status(self) -> None:
        self.screen._status_cache = (-1e9, -1, [])      # 下一幀一定重算狀態列


# ---- 同步輸出：包裝本身 ----


# ---- 終端機還原：每一條結束路徑 ----

@pytest.mark.asyncio
@pytest.mark.parametrize("sync", ["0", "1"])
@pytest.mark.parametrize("how", ["close", "cancel", "exception"])
async def test_terminal_is_restored_on_every_way_run_ends(tmp_path, monkeypatch, how, sync):
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", sync)
    s = await Session(tmp_path).start()
    s.screen.write("some history\n")
    await until(lambda: s.screen.app.render_counter >= 2)
    await s.finish(how)
    assert_restored(s.term, sync=sync == "1")
    assert s.term.writes[-1].startswith("some history")      # 離開之後把對話紀錄印回主畫面
    assert not s.screen.app.is_running and s.screen.closed


# ---- 同步輸出：偵測與覆寫 ----


# ---- 離開時的重印 ----


# ---- 國旗的寬度 ----


