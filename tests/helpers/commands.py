"""Helpers moved out of tests/test_commands.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.context.project import ProjectContext
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.task.store import TaskStore

from tests.fake import FakeModel
from tests.agent_factory import make_agent, scoped_engine


class Cfg:
    context_tokens = 100_000
    base_url = "http://x/v1"


def make_app(tmp_path: Path, model: FakeModel | None = None, *, encoding: str | None = None):
    """encoding 給定時換成聲明該編碼的 StringIO（Console.encoding 讀 file.encoding），
    藉此模擬印不出方塊字元的終端機（cp950 / ascii 的 bar 降級）。"""
    model = model or FakeModel()
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    if encoding is None:
        buf = io.StringIO()
    else:
        buf = type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    console = Console(force_terminal=False, width=120, file=buf)
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=Cfg())
    return app, console


async def run(app: App, line: str):
    return await dispatch(line, app)


def out(console: Console) -> str:
    return console.file.getvalue()


# Rich 會依終端機寬度換行、並用框線字元包住區塊：比對長文字時先壓扁掉空白與框線。
_BOX_CHARS = set("│─═┌┐└┘├┤╭╮╰╯")


def squash(text: str) -> str:
    return "".join(ch for ch in text if not ch.isspace() and ch not in _BOX_CHARS)
