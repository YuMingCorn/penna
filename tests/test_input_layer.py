"""互動輸入層（input_layer.py）、權限詢問選單與互動指令（/menu、/mode、/resume、/language、/compact）測試。"""

from __future__ import annotations

import asyncio

import pytest

from penna.runtime import events as ev
from penna.cli.app import make_permission_prompt
from penna.cli.input_layer import Choice, InputRouter
from penna.cli.render import Renderer

from .helpers.input_layer import FakeInputLayer, make_console


# ---- Choice & InputRouter（非 TTY 路徑）-----------------------------------


# ---- prompt_toolkit 缺失時的降級 ------------------------------------------


# ---- make_permission_prompt -----------------------------------------------


@pytest.mark.asyncio
async def test_free_text_at_the_permission_prompt_is_the_deny_reason_and_the_turn_goes_on():
    console, _ = make_console()
    fake = FakeInputLayer(choices=["改用 git diff --stat"])
    interrupts: list[int] = []
    fake.on_interrupt = lambda: interrupts.append(1) or True
    req = ev.PermissionRequest(tool="Bash", tool_call_id="c1", args={"command": "git diff"}, reason="x")
    r = await make_permission_prompt(console, Renderer(console), fake)(req)
    assert r.allow is False and r.message == "改用 git diff --stat" and interrupts == []


# ---- 互動指令（/menu、/mode、/resume、/language、/compact）-----------------


