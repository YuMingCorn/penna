"""Helpers moved out of tests/test_ask_form.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import io

from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.input_layer import InputRouter
from penna.runtime import events as ev
from penna.tools.ask_user import parse_questions


# 送進管線的原始位元組（模擬終端機收到的按鍵）
RAW = {"up": "\x1b[A", "down": "\x1b[B", "left": "\x1b[D", "right": "\x1b[C", "enter": "\r", "esc": "\x1b",
       "c-d": "\x04", "c-c": "\x03"}


def questions(*raw: dict) -> list[ev.Question]:
    parsed = parse_questions({"questions": list(raw)})
    assert not isinstance(parsed, str), parsed
    return parsed


def brief(answers: list[ev.QuestionAnswer]) -> list[tuple]:
    return [(a.header, a.selected, a.text, a.skipped) for a in answers]


class FakeTTY:
    def isatty(self) -> bool:
        return True


class DeadSession:
    """逐行輸入的 PromptSession 替身：一讀就是 Ctrl-D。"""

    def prompt(self, *args, **kwargs):
        raise EOFError


def tty_router(pipe) -> InputRouter:
    router = InputRouter(Console(file=io.StringIO(), width=100), stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput())
    router._loop = asyncio.get_running_loop()
    router._started = True
    router._tty_session = DeadSession()
    router._ask_session = DeadSession()           # 詢問用不接輸入歷史的另一個提示（InputRouter._ask_prompt_session）
    assert router.is_interactive_tty
    return router
