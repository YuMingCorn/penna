"""Helpers moved out of tests/test_prune_characterization_app.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.cli import app as cli_app
from penna.context.config import LoadedEnv

from tests.user_file_helpers import settle_user_file


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """Own home folder, clean AGENT_* and OPENAI_* variables, no .env loading; returns the project folder."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_", "PENNA_")):
            monkeypatch.delenv(var)
    monkeypatch.setenv("PENNA_HOME", str(home / "penna-home"))
    settle_user_file()
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    folder = tmp_path / "repo"
    folder.mkdir()
    return folder


def _session(work: Path, monkeypatch, lines: list[str]):
    from penna.cli.input_layer import InputRouter
    from penna.context.config import Config
    from penna.context.project import ProjectContext
    from penna.context.session import Session

    from tests.agent_factory import make_agent
    from tests.fake import FakeModel, text

    class Model(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self):
            return "fake"

        async def probe_context_window(self):
            return 64_000

    model = Model(text("答覆"))
    cfg = Config.from_env()
    cfg.workdir, cfg.browser, cfg.context_tokens = work, False, 128_000
    agent = make_agent(work, model, mode="default", session=Session.create(work, persist=False))
    agent.use_project(ProjectContext.load(work))
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    scripted = iter(lines)

    class Router(InputRouter):
        def start(self):
            self._started = True

        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

    monkeypatch.setattr(cli_app, "InputRouter", Router)
    return agent, model, scripted
