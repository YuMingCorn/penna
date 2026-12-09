"""/clear empties what is on screen as well as the conversation context, and says so in one short line."""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from penna.cli import app as cli_app
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer

from .agent_factory import make_agent
from .fake import FakeModel
from .helpers.cov_cli_commands import make_app, out
from .helpers.screen import Harness, transcript_text
from .helpers.screen_cards import calls, done, wire
from .helpers.screen_launch import Launch, fake_agent, work  # noqa: F401  (work is a fixture)


def test_clear_in_the_fullscreen_removes_the_old_transcript_and_keeps_one_confirmation_line(work, monkeypatch):  # noqa: F811
    agent, cfg = fake_agent(work)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    run = Launch(monkeypatch, work, argv=["--tui"]).go("hello\r/clear\rafter\r\x04\x04")

    assert run.code == 0
    assert agent.scope.session.messages[0]["content"] == "after"           # the context really was cleared
    assert "hello" not in run.text and "reply to hello" not in run.text      # the old exchange is off the screen
    assert "已清空" in run.text
    assert run.text.startswith("已清空") and "reply to after" in run.text           # what came before is gone, what follows stays
    assert run.screen.transcript.dropped == 0


@pytest.mark.asyncio
async def test_ctrl_o_after_clear_does_not_bring_the_old_cards_back(tmp_path):
    async with Harness(tmp_path) as h:
        r = wire(h)
        r.handle(calls("a")[0])
        r.handle(done("a", "".join(f"第 {i} 行\n" for i in range(1, 12))))
        assert "Read(a.py)" in transcript_text(h.screen)
        agent = make_agent(tmp_path, FakeModel())
        app = App(console=h.screen.console, agent=agent, renderer=r, input_layer=h.router)

        await dispatch("/clear", app)
        text = transcript_text(h.screen)
        assert "Read(a.py)" not in text and "已清空" in text
        h.screen.on_toggle_expand()
        text = transcript_text(h.screen)
        assert "Read(a.py)" not in text and "第 11 行" not in text


@pytest.mark.asyncio
async def test_clear_resets_the_skipped_line_count(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.transcript.max_lines = 10
        h.screen.write("".join(f"n{i}\n" for i in range(30)))
        assert h.screen.transcript.dropped > 0
        agent = make_agent(tmp_path, FakeModel())
        await dispatch("/clear", App(console=h.screen.console, agent=agent, renderer=Renderer(h.screen.console),
                                     input_layer=h.router))
        assert h.screen.transcript.dropped == 0 and h.screen.transcript.replay_text().count("\n") == 1


@pytest.mark.asyncio
async def test_clear_without_the_fullscreen_prints_a_plain_separator_and_the_confirmation(tmp_path):
    app = make_app(tmp_path)
    app.agent.scope.session.append({"role": "user", "content": "x"})
    app.console = Console(file=io.StringIO(), force_terminal=False, width=40)
    await dispatch("/clear", app)
    text = out(app)
    assert app.agent.scope.session.messages == []
    assert "─" * 10 in text.splitlines()[0] and "已清空" in text
