"""Helpers moved out of tests/test_screen.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import weakref
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.application.current import set_app
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding.key_bindings import _parse_key
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.output import DummyOutput

from penna.cli.input_layer import InputRouter
from penna.cli.screen import FullScreen


def dummy_screen(*, cols: int = 80, rows: int = 24) -> FullScreen:
    out = DummyOutput()
    out.get_size = lambda: SimpleNamespace(columns=cols, rows=rows)
    return FullScreen(output=out, mouse=False)


def dispatch_screen_key(screen: FullScreen, key: str) -> None:
    """Dispatch a key through ``screen.app.key_bindings`` honoring priority and filters."""
    pt_key = _parse_key(key)
    kp = KeyPress(pt_key, key if len(key) == 1 else "")
    with set_app(screen.app):
        for binding in reversed(screen.app.key_bindings.get_bindings_for_keys((pt_key,))):
            if binding.filter():
                event = KeyPressEvent(weakref.ref(screen.app.key_processor), None, [kp], [], False)
                binding.handler(event)
                return
    raise AssertionError(f"No active binding for key {key!r}")


def plain(rows) -> list[str]:
    return ["".join(t for _, t in r) for r in rows]


def transcript_text(screen: FullScreen) -> str:
    return "\n".join(plain(screen.transcript.logical_lines()))


async def until(cond, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


class Harness:
    def __init__(self, tmp_path: Path, **kw):
        self._pipe = create_pipe_input()
        self.inp = self._pipe.__enter__()
        self.screen = FullScreen(commands=[("/help", "說明")], workdir=tmp_path, input=self.inp,
                                 output=kw.pop("output", None) or DummyOutput(), guard_s=kw.pop("guard_s", 0), **kw)
        self.router = InputRouter(None, workdir=tmp_path)
        self.router.attach_screen(self.screen)
        self.task: asyncio.Task | None = None

    async def __aenter__(self) -> Harness:
        self.router.start()
        self.task = asyncio.create_task(self.screen.run())
        await until(lambda: self.screen.app.is_running)
        return self

    async def __aexit__(self, *exc) -> None:
        self.screen.close()
        await self.task
        self._pipe.__exit__(None, None, None)

    def keys(self, text: str) -> None:
        self.inp.send_text(text)


def rule_text(screen: FullScreen) -> str:
    return "".join(t for _, t in screen._rule_fragments())
