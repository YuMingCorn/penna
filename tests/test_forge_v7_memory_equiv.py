"""Equivalence and bounded-memory regression tests for Forge v7 Stage 6."""

from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from rich.console import Console

from penna.cli.commands.session_cmd import _snapshot_prefix_messages
from penna.cli.render.cards import agent_text, card_text
from penna.cli.render.renderer import _MAX_AGENT_SPILL_CACHE, Renderer
from penna.cli.tui_state import MAX_CARDS, AgentCard, ToolCard
from penna.context.compact import KeptItem
from penna.context.memory.store import MemoryHeader
from penna.context.rehydration import RehydratedFile
from penna.context.session import Orphan, Recovery, UnfinishedTool
from penna.permission.engine import CheckScope, Decision
from penna.runtime.subagent.transcript import (
    MAX_COALESCED_ITEMS,
    MAX_TOOL_ITEM_CONTENT_CHARS,
    SubagentTimeline,
    ToolItem,
)
from penna.task.store import Task
from penna.trace.recorder import _MAX_KNOWN_FILES, _MAX_OUTPUT_PATHS, Trace, _read_from
from penna.utils import events as ev


def _cleanup_path(path_str: str) -> None:
    if path_str:
        Path(path_str).unlink(missing_ok=True)


def test_spilled_tool_card_keeps_bounded_preview_and_reads_disk_on_expand() -> None:
    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    renderer = Renderer(con)
    renderer.card_sink = lambda _cid, _txt: None

    lines = [f"2026-12-25 [INFO] row={i:04d} payload={'x' * 80}" for i in range(600)]
    payload = "\n".join(lines) + "\n"
    renderer.handle(ev.ToolCall(id="c1", name="Bash", args={"command": "cat big.log"}))
    renderer.handle(ev.ToolResult(tool_call_id="c1", name="Bash", content=payload))

    card = renderer.ui_store.get().cards[-1]
    assert isinstance(card, ToolCard)
    assert card.spill_path and Path(card.spill_path).is_file()
    try:
        # Full content persisted byte-for-byte on disk, NOT retained in card.content.
        assert Path(card.spill_path).read_text(encoding="utf-8") == payload
        assert len(card.content) <= 2048
        assert card.total_chars == len(payload)
        assert card.total_lines == 600

        # Collapsed card shows preview and exact totals.
        collapsed = card_text(con, card, expanded=False).plain
        assert "row=0000" in collapsed
        assert "Ctrl+O" in collapsed

        # Expanded card lazily reads past the 16-line in-memory preview from disk.
        expanded = card_text(con, card, expanded=True).plain
        assert "row=0050" in expanded
        assert "row=0200" in expanded
        assert card.spill_path in expanded
    finally:
        _cleanup_path(card.spill_path)


def test_spilled_read_card_preserves_semantic_summary() -> None:
    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    renderer = Renderer(con)
    renderer.card_sink = lambda _cid, _txt: None

    lines = [f"{i + 1}\tline_{i:04d} = {'a' * 60}" for i in range(500)]
    payload = "\n".join(lines)
    renderer.handle(ev.ToolCall(id="r1", name="Read", args={"path": "big.py"}))
    renderer.handle(ev.ToolResult(tool_call_id="r1", name="Read", content=payload))

    card = renderer.ui_store.get().cards[-1]
    assert isinstance(card, ToolCard)
    assert card.spill_path
    try:
        assert len(card.content) <= 2048
        assert card.summary != ""
        collapsed = card_text(con, card, expanded=False).plain
        assert card.summary in collapsed
    finally:
        _cleanup_path(card.spill_path)


def test_spilled_agent_card_keeps_bounded_head_tail_and_evicts_stale_caches() -> None:
    con = Console(file=io.StringIO(), force_terminal=False, width=120)
    renderer = Renderer(con)
    renderer.card_sink = lambda _cid, _txt: None

    report_lines = [f"finding line {i:04d} {'z' * 80}" for i in range(500)]
    report = "\n".join(report_lines)
    renderer.handle(ev.ToolCall(id="sp0", name="Agent", args={"description": "scan", "prompt": "go"}))
    renderer.handle(ev.SubagentSpawned(name="sub_0", title="Explore", description="scan", tool_call_id="sp0"))
    renderer.handle(ev.SubagentFinished(name="sub_0", title="Explore", stop_reason="end_turn", turns=1, result_preview=report[:120]))
    renderer.handle(ev.ToolResult(tool_call_id="sp0", name="Agent", content=report))

    card = renderer.ui_store.get().cards[-1]
    assert isinstance(card, AgentCard)
    assert card.spill_path and Path(card.spill_path).is_file()
    try:
        assert len(card.result) <= 2048
        assert "finding line 0499" in card.result
        assert card.result_total_chars == len(report)
        assert card.result_total_lines == 500
        expanded = agent_text(con, card, expanded=True).plain
        assert "finding line 0025" in expanded
        assert card.spill_path in expanded
    finally:
        _cleanup_path(card.spill_path)

    # Seed spill cache for sub_0 and push MAX_CARDS new tool cards to force eviction.
    renderer._agent_spill_cache[("sub_0", "call_x", 1234)] = "/tmp/fake"
    for i in range(MAX_CARDS + 10):
        renderer.handle(ev.ToolCall(id=f"fill_{i}", name="Bash", args={"command": f"echo {i}"}))
        renderer.handle(ev.ToolResult(tool_call_id=f"fill_{i}", name="Bash", content="ok"))
    assert "sub_0" not in renderer._agent_cards
    assert all(k[0] != "sub_0" for k in renderer._agent_spill_cache)
    assert len(renderer._agent_spill_cache) <= _MAX_AGENT_SPILL_CACHE


def test_subagent_timeline_bounds_coalesced_reads_and_tool_content() -> None:
    tl = SubagentTimeline()
    huge = "X" * (MAX_TOOL_ITEM_CONTENT_CHARS * 4)
    for i in range(120):
        cid = f"r_{i:03d}"
        tl.observe(ev.ToolCall(id=cid, name="Read", args={"path": f"f_{i:03d}.py"}))
        tl.observe(ev.ToolResult(tool_call_id=cid, name="Read", content=huge, duration_s=0.01))

    snap = tl.snapshot()
    assert len(snap.items) == 1
    group = snap.items[0]
    assert isinstance(group, ToolItem)
    assert len(group.coalesced) == MAX_COALESCED_ITEMS
    assert group.coalesced_total == 120
    for sub in group.coalesced:
        assert len(sub.content) <= MAX_TOOL_ITEM_CONTENT_CHARS + 64
        assert "truncated" in sub.content

    con = Console(file=io.StringIO(), force_terminal=False, width=100)
    card = ToolCard(
        id=group.id,
        name="Read",
        agent="lead",
        args_summary="",
        state="success",
        coalesced=tuple(
            ToolCard(id=s.id, name="Read", agent="lead", args_summary=f"f_{i}.py", state="success", content="ok")
            for i, s in enumerate(group.coalesced)
        ),
        coalesced_total=group.coalesced_total,
    )
    rendered = card_text(con, card, expanded=False).plain
    assert "120 files" in rendered


def test_trace_read_from_streams_and_messages_uses_compact_digests() -> None:
    with tempfile.TemporaryDirectory(prefix="penna-v7-trace-") as td:
        root = Path(td)
        events_path = root / "events.jsonl"
        rows = []
        for seq in range(1, 501):
            if seq % 50 == 0:
                rows.append(json.dumps({"seq": seq, "ts": 1.0, "type": "tool_output", "agent": "lead", "tool_call_id": f"c{seq}", "file": f"outputs/{seq}.txt"}))
            else:
                rows.append(json.dumps({"seq": seq, "ts": 1.0, "type": "notice", "agent": "lead", "text": "p" * 200}))
        events_path.write_text("\n".join(rows) + '\n{"seq": 501, "type": "part', encoding="utf-8")

        res = _read_from(events_path, row_types=frozenset({"tool_output"}))
        assert res.seq == 501  # top valid 500 + partial trailing line
        assert len(res.rows) == 10

        tr = Trace(root / "trace")
        try:
            blob = "M" * 8192
            msgs = [
                {"role": "user", "content": "start"},
                {"role": "assistant", "content": "plan", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "Read", "arguments": '{"path":"a"}'}}]},
                {"role": "tool", "tool_call_id": "t1", "content": blob},
            ]
            shas1 = tr.messages(msgs, owner="lead")
            prev_digests, _ = tr._last_messages["lead"]
            assert all(isinstance(d, int) for d in prev_digests)

            # Equal fresh copies match identically and preserve digest list object identity.
            copies = [
                {"role": "user", "content": "start"},
                {"role": "assistant", "content": "plan", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "Read", "arguments": '{"path":"a"}'}}]},
                {"role": "tool", "tool_call_id": "t1", "content": blob},
            ]
            assert tr.messages(copies, owner="lead") == shas1
            assert tr._last_messages["lead"][0] is prev_digests

            # In-place mutation of nested tool_calls is detected.
            msgs[1]["tool_calls"][0]["function"]["name"] = "Write"
            shas2 = tr.messages(msgs, owner="lead")
            assert shas2[0] == shas1[0]
            assert shas2[1] != shas1[1]

            # In-place mutation of tool content is detected.
            msgs[2]["content"] = "M" * 8191 + "Z"
            shas3 = tr.messages(msgs, owner="lead")
            assert shas3[2] != shas2[2]

            # Internal lookup caches remain bounded.
            for i in range(_MAX_KNOWN_FILES + 25):
                tr._mark_file_known(f"messages/{i}.json")
            assert len(tr._files_known_to_exist) <= _MAX_KNOWN_FILES

            for i in range(_MAX_OUTPUT_PATHS + 25):
                tr._remember("lead", f"call_{i}", f"/tmp/out_{i}.txt")
            assert len(tr._output_paths) <= _MAX_OUTPUT_PATHS
        finally:
            tr.close(timeout=2.0)


def test_btw_snapshot_isolates_nested_containers_without_copying_strings() -> None:
    big = "S" * 16384
    source = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "calling",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": '{"path":"a.py"}'}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": big},
    ]
    snap = _snapshot_prefix_messages("SYS", source, "question?")
    assert len(snap) == 5
    # Immutable string payload is shared (zero copy of 16KB string).
    assert snap[3]["content"] is big

    # Mutating top-level list, message dict, and nested tool_calls leaves source untouched.
    snap[3]["content"] = "changed"
    snap[2]["tool_calls"][0]["function"]["name"] = "Mutated"
    snap.append({"role": "assistant", "content": "extra"})
    assert len(source) == 3
    assert source[2]["content"] is big
    assert source[1]["tool_calls"][0]["function"]["name"] == "Read"


def test_hot_dataclasses_use_slots() -> None:
    for cls in (
        MemoryHeader,
        KeptItem,
        RehydratedFile,
        UnfinishedTool,
        Orphan,
        Recovery,
        Decision,
        CheckScope,
        Task,
    ):
        assert hasattr(cls, "__slots__"), f"{cls.__name__} missing __slots__"
        assert "__dict__" not in cls.__slots__, f"{cls.__name__} should not expose __dict__"
