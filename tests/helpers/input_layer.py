"""Helpers moved out of tests/test_input_layer.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console

from penna.cli.commands import App
from penna.context.project import ProjectContext
from penna.cli.input_layer import Choice
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.task.store import TaskStore

from tests.fake import FakeModel
from tests.agent_factory import make_agent, scoped_engine


class FakeInputLayer:
    """測試用的假輸入層：依序回傳預先排好的選擇或文字。"""

    is_interactive_tty = True

    def __init__(self, *, choices: list[str | BaseException] | None = None, texts: list[str] | None = None) -> None:
        self._choices = list(choices or [])
        self._texts = list(texts or [])
        self.choice_calls: list[tuple[str, list[Choice], str | None, bool]] = []
        self.text_calls: list[tuple[str, str]] = []
        self.eof = False                       # 和 InputRouter 一樣：輸入還沒結束
        self.on_interrupt = None

    async def ask_choice(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None = None,
        allow_free_text: bool = False,
        on_highlight=None,
    ) -> str:
        self.choice_calls.append((prompt, list(choices), default, allow_free_text))
        self.on_highlight = on_highlight
        ans = self._choices.pop(0)
        if isinstance(ans, BaseException):
            raise ans
        return ans

    async def ask_text(self, prompt: str, *, default: str = "") -> str:
        self.text_calls.append((prompt, default))
        return self._texts.pop(0)


def make_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(force_terminal=False, width=120, file=buf), buf


def make_app(tmp_path: Path, *, input_layer=None, model: FakeModel | None = None) -> tuple[App, io.StringIO]:
    model = model or FakeModel()
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    session = ctx.scope.session
    console, buf = make_console()
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=None, input_layer=input_layer)
    return app, buf
