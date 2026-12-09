"""Helpers moved out of tests/test_steer_input.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import io

from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.input_layer import InputRouter

from tests.helpers.screen import until


GUARD_S = 0.3


class FakeTTY:
    def isatty(self) -> bool:
        return True


class NeverSession:
    """主提示的 PromptSession 替身：這些測試不該走到它。"""

    def prompt(self, *args, **kwargs):
        raise AssertionError("主提示不該在請求執行中被讀")


def tty_router(pipe, *, console: Console | None = None) -> InputRouter:
    console = console or Console(file=io.StringIO(), width=100, highlight=False)
    router = InputRouter(console, stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput())
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = NeverSession()
    router._steer.guard_s = GUARD_S
    assert router.is_interactive_tty
    return router


async def live(router: InputRouter) -> None:
    await until(lambda: router.steer_live)


def keys(pipe, text_: str) -> None:
    pipe.send_text(text_)
