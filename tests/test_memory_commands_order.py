"""Tests for deterministic /memory topic ordering and MemoryPanel missing-row ordering."""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from penna.cli.commands.memory_cmd import cmd_memory
from penna.cli.commands.registry import App
from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.memory.store import rehash_store
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from tests.memory_helpers import store_at, write_md


def _make_memory_app(tmp_path: Path, store_root: Path, *, input_layer: object = None) -> tuple[App, io.StringIO]:
    store = store_at(store_root, scope="project")
    rehash_store(store)
    agent = Agent.create(
        tmp_path,
        None,
        Session(tmp_path / "session.jsonl"),
        config=RunConfig(mode="default"),
        services=RuntimeServices.minimal(tmp_path),
    )
    proj = ProjectContext.load(tmp_path, memory_stores=[store])
    agent.use_project(proj)
    buf = io.StringIO()
    console = Console(file=buf, width=140, force_terminal=False, no_color=True, highlight=False)
    cfg = Config(
        base_url="http://127.0.0.1:18090/v1",
        api_key="local",
        model="m1",
        temperature=0.0,
        mode="default",
        workdir=tmp_path,
        context_tokens=32_768,
        max_turns=5,
        max_concurrent_model_calls=None,
    )
    app = App(console=console, agent=agent, renderer=Renderer(console, workdir=tmp_path), cfg=cfg, input_layer=input_layer)
    return app, buf


def test_cmd_memory_list_and_panel_order_topics_deterministically_with_equal_and_skewed_mtimes(tmp_path: Path) -> None:
    mem_dir = tmp_path / "mem"
    base_ts = 1_700_000_000.0
    # Simulate Windows NTFS ~1ms rapid-write ticks: newer ticks hold higher numbers,
    # while alpha.md and Beta.md share an identical mtime.
    fixtures: list[tuple[str, float]] = [
        ("Beta.md", base_ts + 0.001),
        ("alpha.md", base_ts + 0.001),
        *[(f"topic_{i:02d}.md", base_ts + 0.010 + ((i - 1) // 2) * 0.001) for i in range(1, 11)],
    ]
    for filename, ts in fixtures:
        path = write_md(mem_dir / filename, f"Body of {filename}", name=Path(filename).stem, type="project", description=filename)
        os.utime(path, (ts, ts))

    expected = ["alpha.md", "Beta.md", *[f"topic_{i:02d}.md" for i in range(1, 11)]]

    # Confirm store.headers() retains newest-first order (unmodified budget contract).
    raw_order = [h.rel for h in store_at(mem_dir, scope="project").headers()]
    assert raw_order[:2] == ["topic_09.md", "topic_10.md"]

    app, buf = _make_memory_app(tmp_path, mem_dir)
    res_list = asyncio.run(cmd_memory(app, "list"))
    assert res_list is not None and not res_list.error
    out = buf.getvalue()
    positions = [out.index(f"({name})") for name in expected]
    assert positions == sorted(positions), f"Expected {expected}, output:\n{out}"

    captured: list[MemoryPanel] = []

    async def _fake_open(panel: MemoryPanel) -> bool:
        captured.append(panel)
        return True

    interactive_layer = SimpleNamespace(is_interactive_tty=True, open_panel=_fake_open)
    panel_app, _ = _make_memory_app(tmp_path, mem_dir, input_layer=interactive_layer)
    res_panel = asyncio.run(cmd_memory(panel_app, ""))
    assert res_panel is not None and not res_panel.error
    assert len(captured) == 1
    assert [entry.rel for entry in captured[0].entries] == expected


def test_memory_panel_sorts_missing_entries_deterministically() -> None:
    snap = MemorySnapshot(
        status=MemoryStatusSummary(recall="auto", read_only=False, extraction_label="停用"),
        entries=(
            MemoryEntry(scope="project", rel="keep.md", name="Keep", type="project", integrity="ok"),
        ),
        missing=(
            ("project", "zeta.md"),
            ("project", "Beta.md"),
            ("project", "alpha.md"),
        ),
    )
    panel = MemoryPanel(lambda: snap)
    expected_missing = (("project", "alpha.md"), ("project", "Beta.md"), ("project", "zeta.md"))
    assert panel.missing == expected_missing
    assert [entry.rel for entry in panel.entries if entry.integrity == "missing"] == [
        "alpha.md",
        "Beta.md",
        "zeta.md",
    ]
