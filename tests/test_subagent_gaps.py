"""SubagentFinished 帶著被停掉的背景任務 id、結束行顯示它；services 關閉時 jobs.shutdown 排第一。"""
from __future__ import annotations

import io

import pytest

from rich.console import Console

from penna.cli.render import Renderer
from penna.runtime import events as ev
from penna.runtime.agent import RuntimeServices


def test_finish_line_names_the_background_jobs_that_were_stopped():
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=200, force_terminal=False))
    renderer.handle(ev.SubagentFinished(name="a", stop_reason="end_turn", turns=1, stopped_jobs=["bg_1", "bg_2"]))
    assert "停掉背景任務 bg_1, bg_2" in buf.getvalue()


def test_finish_line_without_stopped_jobs_has_no_note():
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=200, force_terminal=False))
    renderer.handle(ev.SubagentFinished(name="a", stop_reason="end_turn", turns=1))
    assert "停掉" not in buf.getvalue()


@pytest.mark.asyncio
async def test_jobs_shutdown_is_the_first_closer(monkeypatch, tmp_path):
    import penna.runtime.agent as agent_mod
    seen: list = []

    async def fake(closers, timeout_s=None):
        seen.extend(closers)
    monkeypatch.setattr(agent_mod, "run_all_closers", fake)
    services = RuntimeServices.minimal(tmp_path, model=None)   # type: ignore[arg-type]
    await services.aclose()
    assert seen[0] == services.jobs.shutdown
