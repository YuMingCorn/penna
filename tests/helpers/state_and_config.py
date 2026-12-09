"""Helpers moved out of tests/test_state_and_config.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.cli.views import effective_window
from penna.context.config import Config, compaction_for
from penna.context.session import Session

from tests.fake import FakeModel
from tests.agent_factory import make_agent


def make_app(workdir: Path, model=None, **cfg_over) -> App:
    cfg = Config.from_env()
    cfg.workdir = workdir
    for key, value in cfg_over.items():
        setattr(cfg, key, value)
    ctx = make_agent(workdir, model if model is not None else FakeModel(), mode="default", max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language, session=Session.create(workdir, persist=False))
    console = Console(force_terminal=False, width=220, file=io.StringIO())
    # 和 app.py 一樣傳函式：視窗會隨設定與模型節點而變，不能是建立時的快照
    return App(console=console, agent=ctx, renderer=Renderer(console, window=lambda: effective_window(ctx, cfg)), cfg=cfg)


async def run(app: App, line: str) -> str:
    """清空主控台緩衝、執行一行指令，回傳這行指令的輸出。"""
    buf = app.console.file
    buf.seek(0)
    buf.truncate()
    await dispatch(line, app)
    return buf.getvalue()
