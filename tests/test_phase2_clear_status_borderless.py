"""Behavioral tests for Phase 2:
1. /clear Optimistic clear (< 100ms TTFP, deferred sidecar & memory hash verify)
2. Segmented Status Bar P0-P3 shedding, fixed 12-cell Inline Gauge, thresholds, SI tokens
3. Borderless hierarchy, /context ▸/▾ folding, and Diagnostic Warning Sub-row
"""

from __future__ import annotations

import gc
import io
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text

from penna.cli.banner import _fmt_tokens as banner_fmt_tokens
from penna.cli.banner import clear_welcome_cache, print_welcome
from penna.cli.commands import App, cmd_clear, cmd_context
from penna.cli.render import (
    Renderer,
    diagnostic_warning,
    section,
    status_line,
    task_status_bits,
)
from penna.cli.views import context_estimate
from penna.cli.views import fmt_tokens as views_fmt_tokens
from penna.context import precompute as precompute_mod
from penna.context.memory import store as memory_mod
from penna.context.memory.store import FileMemoryStore, rehash_store
from penna.context.precompute import Sidecar, SidecarState, prefix_hash, text_hash
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.task.store import TaskStore
from penna.trace.recorder import Trace
from penna.utils import events as ev
from tests.agent_factory import make_agent, scoped_engine
from tests.fake import FakeModel
from tests.helpers.commands import Cfg, out

_FORBIDDEN_BOX_CHARS = set("╭╮╰╯┌┐└┘│")


def _extract_gauge(plain: str) -> str | None:
    m = re.search(r"[█·#\.]{2,}", plain)
    # Distinguish Inline Gauge from single middle-dot separators
    for match in re.finditer(r"[█·]+", plain):
        tok = match.group(0)
        if len(tok) >= 2 and ("█" in tok or set(tok) == {"·"}):
            return tok
    return m.group(0) if m else None


# ===========================================================================
# Test 1: /clear Optimistic clear (< 100ms TTFP) with READY sidecar + 20 memory files
# ===========================================================================


@pytest.mark.asyncio
async def test_phase2_clear_optimistic_ttfp_under_100ms_defers_sidecar_and_memory_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)

    # Create 20 memory files on disk with valid hashes.
    mem_dir = workdir / ".penna" / "memory"
    store = FileMemoryStore(mem_dir, "project")
    mem_dir.mkdir(parents=True, exist_ok=True)
    index_lines = ["# Memory Index"]
    for i in range(20):
        rel = f"topic_{i:02d}.md"
        content = f"# Topic {i}\nImportant project detail #{i}\n" * 10
        (mem_dir / rel).write_text(content, encoding="utf-8")
        index_lines.append(f"- [{rel}]({rel}) - topic {i}")
    (mem_dir / "MEMORY.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
    rehash_store(store)

    session = Session.create(workdir, persist=True, trace_enabled=True)
    try:
        trace = Trace.for_session(session)
        assert trace is not None
        session.append({"role": "user", "content": "remember deployment details"})
        session.append({"role": "assistant", "content": "noted"})

        model = FakeModel()
        agent = make_agent(
            workdir,
            model,
            mode="auto",
            permissions=scoped_engine(workdir, "auto"),
            session=session,
        )
        project = ProjectContext.load(
            workdir,
            home=home,
            memory_stores=[store],
            include_bundled=False,
            include_plugins=False,
        )
        agent.use_project(project)
        agent.use_tasks(TaskStore.for_workdir(workdir, "test"), 0)
        # Warm cached frozen prompt as in an active live session.
        _ = agent.system_prompt()

        # Attach a READY sidecar wired to agent.sidecar_changed.
        view = session.model_messages()
        sc = Sidecar(
            snapshot=2,
            prefix_hash=prefix_hash(view, 2),
            system_hash=text_hash(agent.system_prompt_without_mode()),
            on_change=agent.sidecar_changed,
            model="fast-model",
        )
        sc.ready("## Summary\nready summary")
        agent.sidecar = sc

        # Instrument verify_memory_hashes and write_sidecar_json to simulate slow disk I/O
        # and track whether either ran before flush_now().
        flush_completed = False
        verify_calls_before_flush: list[float] = []
        verify_calls_after_flush: list[float] = []
        sidecar_writes_before_flush: list[float] = []
        sidecar_writes_after_flush: list[float] = []

        orig_verify = memory_mod.verify_memory_hashes
        orig_write_sidecar = precompute_mod.write_sidecar_json

        def _spy_verify(st: FileMemoryStore):
            if not flush_completed:
                verify_calls_before_flush.append(time.perf_counter())
                time.sleep(0.02)
            else:
                verify_calls_after_flush.append(time.perf_counter())
            return orig_verify(st)

        def _spy_write_sidecar(trace_root: Path | str, s: Sidecar):
            if not flush_completed:
                sidecar_writes_before_flush.append(time.perf_counter())
                time.sleep(0.05)
            else:
                sidecar_writes_after_flush.append(time.perf_counter())
            return orig_write_sidecar(trace_root, s)

        monkeypatch.setattr(memory_mod, "verify_memory_hashes", _spy_verify)
        monkeypatch.setattr(precompute_mod, "write_sidecar_json", _spy_write_sidecar)

        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, width=100)
        dirty_marks: list[tuple[str, ...]] = []
        clear_welcome_cache()

        class _OptimisticScreen:
            def clear_transcript(self) -> None:
                buf.seek(0)
                buf.truncate(0)
                # Simulate status bar repaint triggered inside clear_transcript().
                _ = status_line(
                    console,
                    task_bits=task_status_bits(console, []),
                    usage=agent.scope.usage.snapshot(),
                    ctx_tokens=context_estimate(agent),
                    window=131_100,
                    mode=agent.config.mode,
                )

            def flush_now(self) -> None:
                nonlocal flush_completed
                # Simulate final first-frame status bar repaint at flush_now().
                _ = status_line(
                    console,
                    task_bits=task_status_bits(console, []),
                    usage=agent.scope.usage.snapshot(),
                    ctx_tokens=context_estimate(agent),
                    window=131_100,
                    mode=agent.config.mode,
                )
                flush_completed = True

            def mark_dirty(self, *regions: str) -> None:
                dirty_marks.append(regions)

        app = App(
            console=console,
            agent=agent,
            renderer=Renderer(console),
            cfg=SimpleNamespace(model="fast-model", base_url="http://localhost:8000", restrict_project=False),
            input_layer=SimpleNamespace(screen=_OptimisticScreen()),
        )
        # Prime welcome cache just like startup.
        print_welcome(
            console,
            version="0.0.0",
            model="fast-model",
            base_url="http://localhost:8000",
            context_tokens=131_100,
            workdir=str(workdir),
            mode="auto",
            session_id=session.id,
            shell="pwsh",
            model_configured=True,
            restricted=False,
        )
        buf.seek(0)
        buf.truncate(0)

        wal_bytes_before = session.path.read_bytes()
        sidecar_dir = trace.root / "sidecar"
        sidecar_files_before = list(sidecar_dir.glob("sidecar-*.json")) if sidecar_dir.exists() else []

        gc.collect()
        t0 = time.perf_counter()
        c0 = time.thread_time()
        await cmd_clear(app, "")
        ttfp_ms = (time.perf_counter() - t0) * 1000.0
        cpu_ms = (time.thread_time() - c0) * 1000.0
        print(f"[PHASE2_CLEAR_TTFP] ttfp_ms={ttfp_ms:.2f} cpu_ms={cpu_ms:.2f}")

        assert flush_completed is True
        assert verify_calls_before_flush == [], "verify_memory_hashes must NOT run synchronously before flush_now()"
        assert sidecar_writes_before_flush == [], "write_sidecar_json must NOT run synchronously before flush_now()"
        assert session.path.read_bytes() == wal_bytes_before, "WAL must NOT flush synchronously before flush_now()"
        sidecar_files_mid = list(sidecar_dir.glob("sidecar-*.json")) if sidecar_dir.exists() else []
        assert sidecar_files_mid == sidecar_files_before, "sidecar JSON must NOT write synchronously before flush_now()"
        # Thread CPU time excludes OS deschedule stalls, but virtualized CI xdist
        # runners still add KVM steal and cache-contention overhead.
        cpu_budget_ms = 250.0 if os.environ.get("CI") else 100.0
        assert cpu_ms < cpu_budget_ms, f"/clear CPU time {cpu_ms:.2f}ms exceeded {cpu_budget_ms:g}ms budget"
        if not os.environ.get("PYTEST_XDIST_WORKER"):
            assert ttfp_ms < 100.0, f"/clear TTFP {ttfp_ms:.2f}ms exceeded 100ms budget"
        assert agent.sidecar is None
        assert sc.state is SidecarState.DISCARDED
        assert session.messages == []

        # Drain background teardown and verify async completion.
        await app.drain_background_tasks()
        trace.close(timeout=5.0)

        assert len(sidecar_writes_after_flush) == 1
        assert len(verify_calls_after_flush) >= 1
        assert ("status",) in dirty_marks
    finally:
        session.close()

    wal_records = [json.loads(ln) for ln in session.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    kinds = [r["kind"] for r in wal_records]
    assert "compact" in kinds
    assert any(r["kind"] == "sidecar" and r["state"] == "discarded" for r in wal_records)
    sidecar_files = list((trace.root / "sidecar").glob("sidecar-*.json"))
    assert len(sidecar_files) >= 1
    assert any(json.loads(p.read_text(encoding="utf-8"))["state"] == "discarded" for p in sidecar_files)


# ===========================================================================
# Test 2: Segmented Status Bar (120 / 80 / 60 / 45 cols, 12-cell gauge, P0-P3, SI)
# ===========================================================================


def _render_status(width: int, *, ctx_tokens: int = 69_500, window: int = 131_100, mode: str = "auto",
                   agents: int = 0, shells: int = 0, activities: int = 0, panel_rows: int = 0,
                   activity_tags: tuple[str, ...] = (),
                   background: str | None = None, keybind_hint: str | None = None,
                   task_bits: list[Text] | None = None,
                   usage: dict[str, Any] | None = None) -> Text:
    con = Console(file=io.StringIO(), force_terminal=False, width=width)
    return status_line(
        con,
        task_bits=task_bits if task_bits is not None else task_status_bits(con, []),
        usage=usage or {
            "prompt_tokens": 7_296_000,
            "completion_tokens": 75_300,
            "turns": 213,
            "last_request_s": 5.6,
        },
        ctx_tokens=ctx_tokens,
        window=window,
        mode=mode,
        agents=agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        background=background,
        keybind_hint=keybind_hint,
    )


@pytest.mark.parametrize("width", [120, 80, 60, 45])
def test_phase2_status_bar_no_wrap_idle_label_p0_preserved_and_fixed_12_cell_gauge(width: int) -> None:
    line = _render_status(width, keybind_hint="Ctrl+G")
    assert line.no_wrap is True
    assert "\n" not in line.plain
    assert line.cell_len <= width

    # Idle label is always Chinese 閒置, never English idle.
    assert "閒置" in line.plain
    assert "idle" not in line.plain.lower()

    # P0 segments (task, ctx %, mode) preserved at every width including 45 cols.
    assert "ctx 53%" in line.plain
    assert "⏵⏵ auto" in line.plain

    # Inline Gauge is either strictly 12 cells or completely absent (0 cells), never 4..11 cells.
    gauge = _extract_gauge(line.plain)
    if gauge is not None:
        assert len(gauge) == 12, f"Expected fixed 12-cell gauge at width={width}, got {len(gauge)} ({gauge!r})"


def test_phase2_status_bar_strict_p3_p2_p1_p0_shedding_order() -> None:
    # 120 cols: P0..P3 all visible.
    w120 = _render_status(120, keybind_hint="Ctrl+G").plain
    assert "213 輪" in w120
    assert "上次 5.6s" in w120
    assert "Ctrl+G" in w120
    assert "↑7.3m ↓75.3k" in w120
    assert "69.5k/131.1k" in w120
    assert len(_extract_gauge(w120) or "") == 12
    assert "⏵⏵ auto（Shift+Tab 切換）" in w120

    # When width forces P3 to shed, P2 (tokens + budget ratio) stays intact!
    w80 = _render_status(80, keybind_hint="Ctrl+G").plain
    assert "上次 5.6s" not in w80
    assert "213 輪" not in w80
    assert "Ctrl+G" not in w80
    assert "69.5k/131.1k" in w80
    assert len(_extract_gauge(w80) or "") == 12

    # 60 cols: P2 sheds ratio before P1 12-cell gauge sheds.
    w60 = _render_status(60, keybind_hint="Ctrl+G").plain
    assert "↑7.3m ↓75.3k" not in w60
    assert "69.5k/131.1k" not in w60
    assert "ctx 53%" in w60
    assert "⏵⏵ auto" in w60

    # With long task + agents at 60/45 cols: P1 sheds whole 12-cell gauge (0) before compacting P0 mode suffix.
    w45 = _render_status(45, task_bits=[Text("處理中")], mode="auto").plain
    assert "處理中" in w45
    assert "ctx 53%" in w45
    assert "⏵⏵ auto" in w45
    assert "Shift+Tab" not in w45
    assert _extract_gauge(w45) is None

    # Compact agents badge retains ADR 0018 transient system activity tag inline at 80 cols.
    w80_agents = _render_status(80, agents=1, shells=1, activity_tags=("memory",), mode="acceptEdits").plain
    assert "1a 1s" in w80_agents
    assert "memory" in w80_agents
    assert "Alt+J" not in w80_agents
    assert _extract_gauge(w80_agents) is not None


def test_phase2_status_bar_warning_thresholds_and_unified_si_rounding() -> None:
    def _ctx_pct_style(pct_tokens: int) -> str:
        line = _render_status(120, ctx_tokens=pct_tokens, window=100_000)
        start = line.plain.index(f"{pct_tokens // 1000}%")
        for sp in line.spans:
            if sp.start <= start < sp.end:
                return str(sp.style)
        raise AssertionError("ctx % span not found")

    assert _ctx_pct_style(69_000) == "green"
    assert _ctx_pct_style(70_000) == "yellow"
    assert _ctx_pct_style(84_000) == "yellow"
    assert _ctx_pct_style(85_000) == "red"
    assert _ctx_pct_style(95_000) == "red"

    # Unified SI formatting for 999,950 -> 1.0m across status bar, views.fmt_tokens, banner._fmt_tokens.
    si_line = _render_status(
        140,
        ctx_tokens=69_500,
        window=999_950,
        usage={"prompt_tokens": 999_950, "completion_tokens": 999_949, "turns": 1},
    ).plain
    assert "↑1.0m ↓999.9k" in si_line
    assert "69.5k/1.0m" in si_line
    assert "1000.0k" not in si_line
    assert views_fmt_tokens(999_950) == "1.0m"
    assert banner_fmt_tokens(999_950) == "1.0m"


def test_phase2_status_bar_background_badge_uses_readable_label() -> None:
    single = _render_status(120, activities=1).plain
    assert "1 Background" in single
    assert "1bg" not in single

    multi = _render_status(120, activities=3).plain
    assert "3 Background" in multi
    assert "3bg" not in multi

    # Panel rows fallback also renders readable label at both wide and compact widths.
    panel_wide = _render_status(120, panel_rows=1).plain
    assert "1 Background" in panel_wide
    assert "1bg" not in panel_wide

    panel_compact = _render_status(72, panel_rows=2).plain
    assert "2bg" not in panel_compact
    if "Background" in panel_compact:
        assert "2 Background" in panel_compact

    # Narrow terminal fits cleanly without wrapping or overflowing.
    narrow = _render_status(45, activities=1)
    assert narrow.no_wrap is True
    assert narrow.cell_len <= 45
    assert "1bg" not in narrow.plain


# ===========================================================================
# Test 3: Borderless Hierarchy, /context ▸/▾, & Diagnostic Warning Sub-row
# ===========================================================================


def test_phase2_borderless_hierarchy_context_arrows_and_diagnostic_warning(tmp_path: Path) -> None:
    # 1. section() and print_welcome() contain ZERO rounded/square box characters.
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=100)
    print_welcome(
        con,
        version="1.2.3",
        model="qwen-test",
        base_url="http://localhost:8000",
        context_tokens=131_072,
        workdir="/repo",
        mode="default",
        session_id="sess-1",
        shell="bash",
        model_configured=True,
    )
    con.print(section(con, "測試區段", Text("內容一\n內容二"), subtitle="補充說明"))
    rendered = buf.getvalue()
    assert "Welcome to penna" in rendered
    assert "131.1k tokens" in rendered
    assert "測試區段" in rendered
    assert "  內容一" in rendered
    assert not any(ch in _FORBIDDEN_BOX_CHARS for ch in rendered), f"Found box chars in {rendered!r}"

    # 2. /context output is borderless and uses ▸ in compact mode and ▾ in --all mode.
    workdir = tmp_path / "ctx_repo"
    home = tmp_path / "ctx_home"
    workdir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    for name in ("pstack:a", "pstack:b", "pstack:c", "pstack:d", "local-skill"):
        if ":" in name:
            p, leaf = name.split(":", 1)
            sdir = workdir / ".penna" / "skills" / p / leaf
        else:
            sdir = workdir / ".penna" / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: desc\n---\n", encoding="utf-8")

    agent = make_agent(
        workdir,
        FakeModel(),
        mode="default",
        permissions=scoped_engine(workdir, "default"),
        session=Session.create(workdir, persist=False),
    )
    agent.use_project(ProjectContext.load(workdir, home=home, memory_stores=[], include_bundled=False, include_plugins=False))
    agent.use_tasks(TaskStore.for_workdir(workdir, "test"), 0)

    c_compact = Console(file=io.StringIO(), force_terminal=False, width=120)
    cmd_context(App(console=c_compact, agent=agent, renderer=Renderer(c_compact), cfg=Cfg()), "")
    out_compact = out(c_compact)
    assert "▸ pstack (4 skills)" in out_compact
    assert not any(ch in _FORBIDDEN_BOX_CHARS for ch in out_compact)

    c_all = Console(file=io.StringIO(), force_terminal=False, width=120)
    cmd_context(App(console=c_all, agent=agent, renderer=Renderer(c_all), cfg=Cfg()), "--all")
    out_all = out(c_all)
    assert "▾ pstack (4 skills)" in out_all
    assert not any(ch in _FORBIDDEN_BOX_CHARS for ch in out_all)

    # 3. diagnostic_warning() and fallback/warning ev.Notice render as standalone "  ⚠ ..." sub-row.
    dw = diagnostic_warning("模型節點暫不可用")
    assert dw.plain == "  ⚠ 模型節點暫不可用"
    assert dw.style == "yellow"

    notice_buf = io.StringIO()
    notice_con = Console(file=notice_buf, force_terminal=False, width=120)
    renderer = Renderer(notice_con)
    renderer.handle(ev.Notice(text="節點 primary 連線異常，自動切換至備援節點 fallback"))
    renderer.handle(ev.Notice(text="一般背景通知"))
    lines = notice_buf.getvalue().splitlines()
    assert lines[0] == "  ⚠ 節點 primary 連線異常，自動切換至備援節點 fallback"
    assert lines[1] == "· 一般背景通知"
