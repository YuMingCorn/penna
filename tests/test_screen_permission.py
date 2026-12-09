"""全螢幕的權限提示（cli/app.py 的 make_permission_prompt 經由 FullScreen.ask_choice）：
Tab 附上理由的拒絕讓回合繼續，Esc 或 Ctrl-C 拒絕並停止回合。"""

from __future__ import annotations

import asyncio
import io

import pytest
from rich.console import Console

from penna.cli.app import make_permission_prompt
from penna.cli.render import Renderer
from penna.runtime import events as ev

from .helpers.screen import Harness, until

REQ = ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm -rf build"}, reason="x")


def prompt(h: Harness):
    interrupts: list[int] = []
    h.router.on_interrupt = lambda: interrupts.append(1) or True
    console = Console(file=io.StringIO(), width=100)
    return make_permission_prompt(console, Renderer(console), h.router), interrupts


@pytest.mark.asyncio
async def test_tab_opens_a_reason_and_the_deny_carries_it_without_stopping_the_turn(tmp_path):
    async with Harness(tmp_path) as h:
        can_use_tool, interrupts = prompt(h)
        result = asyncio.create_task(can_use_tool(REQ))
        await until(lambda: h.screen.question is not None)
        h.keys("\t")
        await until(lambda: h.screen.question.free_mode)
        h.keys("先跑 make clean\r")
        r = await asyncio.wait_for(result, 5)
        assert not r.allow and r.message == "先跑 make clean"
        assert interrupts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["\x1b", "\x03"])
async def test_esc_or_ctrl_c_at_the_prompt_denies_and_stops_the_turn(tmp_path, key):
    async with Harness(tmp_path) as h:
        can_use_tool, interrupts = prompt(h)
        result = asyncio.create_task(can_use_tool(REQ))
        await until(lambda: h.screen.question is not None)
        h.keys(key)
        r = await asyncio.wait_for(result, 5)
        assert not r.allow and interrupts == [1]


@pytest.mark.asyncio
async def test_esc_in_the_reason_field_goes_back_to_the_menu_and_n_still_denies_at_once(tmp_path):
    async with Harness(tmp_path) as h:
        can_use_tool, interrupts = prompt(h)
        result = asyncio.create_task(can_use_tool(REQ))
        await until(lambda: h.screen.question is not None)
        h.keys("\t")
        await until(lambda: h.screen.question.free_mode)
        h.keys("半句")
        await until(lambda: h.screen.input_area.text == "半句")
        h.keys("\x1b")
        await until(lambda: not h.screen.question.free_mode)
        assert not result.done()
        h.keys("n")
        r = await asyncio.wait_for(result, 5)
        assert not r.allow and r.message == "使用者拒絕" and interrupts == []
