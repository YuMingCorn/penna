"""Helpers moved out of tests/test_screen_launch.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from penna.cli import launch
from penna.cli.bootstrap import BootstrapState
from penna.cli.screen import FullScreen
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev

from tests.agent_factory import make_agent
from tests.helpers.screen import transcript_text


class _Model:
    """回答「reply to <你送出的字>」的假模型：看回覆的先後就知道請求被處理的順序。"""

    name = "local-qwen"
    base_url = "http://127.0.0.1:8080/v1"

    async def resolve_name(self):
        return "local-qwen"

    async def probe_context_window(self):
        return 64_000

    async def stream(self, messages, tools):
        last = next(m for m in reversed(messages) if m.get("role") == "user")
        yield ev.TextDelta(text=f"reply to {last['content']}")
        yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


def fake_agent(work: Path, model=None):
    cfg = Config.from_env()
    cfg.workdir, cfg.browser, cfg.context_tokens = work, False, 64_000
    agent = make_agent(work, model or _Model(), mode="bypassPermissions", session=Session.create(work, persist=False))
    agent.use_project(ProjectContext.load(work))
    return agent, cfg


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """工作資料夾（目前目錄，.env 也從這裡往上找）。stdin 與 stdout 當成終端機，Windows 主控台設定關掉。"""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(launch, "setup_windows_console", lambda: None)
    for name in ("AGENT_TUI", "AGENT_TRUST", "PENNA_SYNC_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


class Launch:
    """一次 launch.main：go() 跑完後，code 是結束碼（SystemExit 帶訊息時是那段訊息），screen 是用過的畫面。
    build() 的假替身在 go() 之前就要換好，它們可以讀 screen、inp、boot（背景執行緒裡讀，所以只讀不改）。"""

    def __init__(self, monkeypatch, work: Path, *, argv: list[str] = (), trust: bool = True, output=None,
                 on_open=None) -> None:
        self.monkeypatch, self.work, self.argv, self.trust, self.output = monkeypatch, work, list(argv), trust, output
        self.on_open = on_open     # 畫面建好之前呼叫（第一幀之前）
        self.boot = BootstrapState.start()
        self.screen: FullScreen | None = None
        self.inp = None
        self.code: object = None

    def go(self, keys: str = "") -> Launch:
        with create_pipe_input() as self.inp:
            def open_screen(workdir, boot=None):
                if self.on_open is not None:
                    self.on_open()
                self.screen = FullScreen(workdir=workdir, input=self.inp, output=self.output or DummyOutput(),
                                         guard_s=0, boot=boot)
                return self.screen

            self.monkeypatch.setattr(launch, "open_screen", open_screen)
            if keys:
                self.inp.send_text(keys)
            argv = ["--workdir", str(self.work), *(["--trust"] if self.trust else []), *self.argv]
            with pytest.raises(SystemExit) as stopped:
                launch.main(argv, boot=self.boot)
        self.code = stopped.value.code
        return self

    @property
    def marks(self) -> list[str]:
        return [name for name, _ in self.boot.marks]

    @property
    def text(self) -> str:
        return transcript_text(self.screen)
