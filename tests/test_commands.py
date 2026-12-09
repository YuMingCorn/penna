from __future__ import annotations


import pytest

from penna.cli.commands import COMMANDS, dispatch

from .helpers.commands import make_app, out

pytestmark = pytest.mark.asyncio


async def test_help_lists_every_handler(tmp_path):
    # /help 由 COMMANDS 產生：加了新指令卻忘了列進 /help 時這條會紅
    names = {c.name for c in COMMANDS}
    from penna.cli.commands import ALIASES, HANDLERS
    assert set(HANDLERS) | {"/exit", "/help"} == names
    assert set(ALIASES) <= names | set(ALIASES)
    app, console = make_app(tmp_path)
    await dispatch("/help", app)
    text = out(console)
    for cmd in ("/plan", "/build", "/usage", "/status", "/sessions", "/new", "/resume", "/clear",
                "/permissions", "/allow", "/deny", "/tools", "/model", "/language", "/context",
                "/tasks", "/hooks", "/worktrees", "/mode", "/session"):
        assert cmd in text


