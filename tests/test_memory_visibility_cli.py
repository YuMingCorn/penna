"""Unit tests for TUI memory visibility, transient activity line, and headless stream-json output."""

from __future__ import annotations

import io
import json
import time

from rich.console import Console
from rich.text import Text

from penna.cli.interactive import build_memory_activity_fragments
from penna.cli.panels.agent import FooterHysteresis
from penna.cli.render import JsonOutput, Renderer
from penna.runtime.subagent.registry import (
    DONE,
    FAILED,
    RUNNING,
    STOPPED,
    AgentRegistry,
    AgentRow,
)
from penna.utils import events as ev


def _make_renderer(*, capture_cards: bool = False) -> tuple[Renderer, io.StringIO, dict[str, Text]]:
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120, color_system=None)
    renderer = Renderer(con)
    cards: dict[str, Text] = {}
    if capture_cards:
        renderer.card_sink = lambda key, text: cards.__setitem__(key, text)
    return renderer, buf, cards


# ── 1. TUI Renderer: MemorySelected / MemoryExtracted / MemoryConsolidated ───


def test_renderer_memory_selected_formats_compact_and_truncates() -> None:
    renderer, buf, cards = _make_renderer(capture_cards=True)

    renderer.handle(
        ev.MemorySelected(
            memories=[
                {"scope": "project", "slug": "deployment.md", "name": "Deploy", "path": "/repo/deployment.md"},
                {"scope": "project", "slug": "testing.md", "name": "Testing", "path": "/repo/testing.md"},
            ],
            candidates=6,
            method="model",
        )
    )
    renderer.handle(
        ev.MemorySelected(
            memories=[{"scope": "project", "slug": f"topic_{i}.md", "name": f"T{i}", "path": f"/p/{i}"} for i in range(1, 6)],
            candidates=10,
            method="keyword",
        )
    )
    renderer.handle(
        ev.MemorySelected(
            memories=[{"scope": "project", "slug": "", "name": "ReleaseChecklist", "path": "/repo/rel.md"}],
            candidates=2,
            method="model",
        )
    )

    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines == [
        "· MemoryRecall(2 則: deployment.md, testing.md · model)",
        "· MemoryRecall(5 則: topic_1.md, topic_2.md, topic_3.md +2 · keyword)",
        "· MemoryRecall(1 則: ReleaseChecklist · model)",
    ]
    assert cards == {}
    assert renderer.ui_store.get().cards == ()


def test_renderer_memory_selected_quiet_on_zero_hits_and_subagent() -> None:
    renderer, buf, cards = _make_renderer(capture_cards=True)

    renderer.handle(ev.MemorySelected(memories=[], candidates=5, method="model"))
    renderer.handle(ev.MemorySelected(memories=[], candidates=0, method="keyword"))
    renderer.handle(
        ev.MemorySelected(
            memories=[{"scope": "project", "slug": "testing.md", "name": "Testing", "path": "/p/testing.md"}],
            candidates=3,
            method="model",
            agent="sub1",
        )
    )

    assert buf.getvalue() == ""
    assert cards == {}


def test_renderer_memory_extracted_formats_compact_counts_and_quiet_on_noop() -> None:
    renderer, buf, cards = _make_renderer(capture_cards=True)

    # No-op / skipped / non-lead must stay silent
    renderer.handle(ev.MemoryExtracted(created=(), updated=(), deleted=(), boundary="turn_batch"))
    renderer.handle(
        ev.MemoryExtracted(
            created=(),
            updated=(),
            deleted=(),
            boundary="turn_batch",
            skipped_reason="below_watermark",
        )
    )
    renderer.handle(
        ev.MemoryExtracted(
            created=("a.md",),
            updated=(),
            deleted=(),
            boundary="turn_batch",
            agent="sub1",
        )
    )
    assert buf.getvalue() == ""

    # Compact (<= 3 mutated files): list filenames
    renderer.handle(
        ev.MemoryExtracted(
            created=("a.md",),
            updated=("testing.md",),
            deleted=(),
            boundary="turn_batch",
            skipped_reason=None,
            model="qwen3",
        )
    )
    renderer.handle(
        ev.MemoryExtracted(
            created=(),
            updated=("testing.md",),
            deleted=(),
            boundary="pre_compact",
            skipped_reason=None,
            model="qwen3",
        )
    )
    # > 3 mutated files: concise counts
    renderer.handle(
        ev.MemoryExtracted(
            created=("a.md", "b.md"),
            updated=("c.md", "d.md"),
            deleted=("e.md",),
            boundary="idle",
            skipped_reason=None,
            model="qwen3",
        )
    )

    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines == [
        "· MemoryExtract(新增 a.md、更新 testing.md)",
        "· MemoryExtract(更新 testing.md)",
        "· MemoryExtract(新增 2 則、更新 2 則、刪除 1 則)",
    ]
    assert cards == {}
    assert renderer.ui_store.get().cards == ()


def test_renderer_memory_consolidated_formats_compact_counts_and_quiet_on_noop() -> None:
    renderer, buf, cards = _make_renderer(capture_cards=True)

    # No-op / non-lead must stay silent
    renderer.handle(ev.MemoryConsolidated(updated=(), deleted=(), trigger="auto", model="qwen3"))
    renderer.handle(
        ev.MemoryConsolidated(
            updated=("merged.md",),
            deleted=(),
            trigger="manual",
            model="qwen3",
            agent="sub1",
        )
    )
    assert buf.getvalue() == ""

    # Compact (<= 3 mutated files)
    renderer.handle(
        ev.MemoryConsolidated(
            updated=("testing.md",),
            deleted=("stale.md",),
            trigger="manual",
            model="qwen3",
        )
    )
    # > 3 mutated files -> concise counts
    renderer.handle(
        ev.MemoryConsolidated(
            updated=("a.md", "b.md", "c.md"),
            deleted=("d.md",),
            trigger="auto",
            model="qwen3",
        )
    )

    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    assert lines == [
        "· MemoryConsolidate(更新 testing.md、刪除 stale.md)",
        "· MemoryConsolidate(更新 3 則、刪除 1 則)",
    ]
    assert cards == {}
    assert renderer.ui_store.get().cards == ()


# ── 2. Transient In-flight Activity Line & Live Task Dock Exclusion ──────────


def test_transient_memory_activity_line_and_live_task_dock_exclusion() -> None:
    registry = AgentRegistry()
    now = time.monotonic()

    recall_id = registry.register_activity("recall-1", kind="recall", model="fast", summary="記憶召回 (4 則候選)")
    extract_id = registry.register_activity("memory-1", kind="memory", model="fast", summary="記憶萃取 (turn_batch)")
    consolidate_id = registry.register_activity("memory-2", kind="memory", model="fast", summary="記憶整合")

    rows = registry.snapshot(now + 2.2, pause_eviction=True)
    frags = build_memory_activity_fragments(rows)
    rendered = "".join(text for _, text in frags)

    assert rendered == "  ◆ 記憶召回 (4 則候選) (2s) · 記憶萃取 (turn_batch) (2s) · 記憶整合 (2s)"
    assert "\n" not in rendered
    assert "◦" not in rendered
    assert all("class:dim" not in style for style, _ in frags)

    # None of these transient activities may ever enter Live Task Dock.
    dock = FooterHysteresis()
    assert dock.render(rows, width=100, now=now + 2.2) == []
    assert dock.selectable_rows(rows, now=now + 2.2) == []

    # Finishing all 3 immediately clears the transient activity line.
    registry.finish_activity(recall_id, status=DONE, summary="召回 2 則記憶")
    registry.finish_activity(extract_id, status=STOPPED, summary="已取消")
    registry.finish_activity(consolidate_id, status=FAILED, summary="model_error")
    done_rows = registry.snapshot(now + 2.5, pause_eviction=True)
    assert build_memory_activity_fragments(done_rows) == []
    assert dock.render(done_rows, width=100, now=now + 2.5) == []


def test_memory_activity_fallback_labels_and_ignores_long_lived_rows() -> None:
    rows = [
        AgentRow(
            id="recall-1",
            name="recall-1",
            title="recall",
            description="",
            model="m",
            background=True,
            status=RUNNING,
            activity="",
            since_wall=0.0,
            elapsed_s=0.2,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=False,
            kind="recall",
            long_lived=False,
        ),
        AgentRow(
            id="memory-1",
            name="memory-1",
            title="memory",
            description="",
            model="m",
            background=True,
            status=RUNNING,
            activity="",
            since_wall=0.0,
            elapsed_s=1.4,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=False,
            kind="memory",
            long_lived=False,
        ),
        AgentRow(
            id="sub1",
            name="sub1",
            title="explorer",
            description="scan",
            model="m",
            background=True,
            status=RUNNING,
            activity="執行 Grep",
            since_wall=0.0,
            elapsed_s=3.0,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=True,
            kind="agent",
            long_lived=True,
        ),
    ]

    from penna.cli.theme import current_theme

    t = current_theme()
    frags = build_memory_activity_fragments(rows)
    assert frags == [
        (f"bold fg:{t.accent_soft}", "  ◆ "),
        ("", "記憶召回"),
        (f"fg:{t.fg_secondary}", " · "),
        ("", "記憶處理中"),
        (f"fg:{t.fg_secondary}", " (1s)"),
    ]


# ── 3. Headless stream-json & json Output ────────────────────────────────────


def test_json_output_stream_serializes_all_memory_events() -> None:
    emitted: list[dict[str, object]] = []
    out = JsonOutput(stream=True, session_id="sess-mem-1", write=lambda line: emitted.append(json.loads(line)))

    out.handle(
        ev.MemorySelected(
            memories=[
                {"scope": "project", "slug": "deployment.md", "name": "Deploy", "path": "/repo/deployment.md"},
            ],
            candidates=4,
            method="model",
        )
    )
    out.handle(
        ev.MemoryExtracted(
            created=("a.md",),
            updated=("testing.md",),
            deleted=(),
            boundary="turn_batch",
            skipped_reason=None,
            model="qwen3",
        )
    )
    out.handle(
        ev.MemoryConsolidated(
            updated=("testing.md",),
            deleted=("stale.md",),
            trigger="manual",
            model="qwen3",
        )
    )

    assert emitted == [
        {
            "type": "memory_selected",
            "agent": "lead",
            "memories": [
                {"scope": "project", "slug": "deployment.md", "name": "Deploy", "path": "/repo/deployment.md"},
            ],
            "candidates": 4,
            "method": "model",
        },
        {
            "type": "memory_extracted",
            "agent": "lead",
            "created": ["a.md"],
            "updated": ["testing.md"],
            "deleted": [],
            "boundary": "turn_batch",
            "skipped_reason": None,
            "model": "qwen3",
        },
        {
            "type": "memory_consolidated",
            "agent": "lead",
            "updated": ["testing.md"],
            "deleted": ["stale.md"],
            "trigger": "manual",
            "model": "qwen3",
        },
    ]


def test_json_output_non_stream_ignores_intermediate_memory_events() -> None:
    emitted: list[dict[str, object]] = []
    out = JsonOutput(stream=False, session_id="sess-mem-2", write=lambda line: emitted.append(json.loads(line)))

    out.begin_request()
    out.handle(ev.MemorySelected(memories=[{"slug": "a.md"}], candidates=2, method="keyword"))
    out.handle(ev.MemoryExtracted(created=("a.md",), boundary="turn_batch"))
    out.handle(ev.MemoryConsolidated(updated=("a.md",), trigger="auto"))
    assert emitted == []

    out.handle(ev.Done(final_text="ok", stop_reason="end_turn", turns=1))
    assert len(emitted) == 1
    assert emitted[0]["type"] == "result"
    assert emitted[0]["ok"] is True
