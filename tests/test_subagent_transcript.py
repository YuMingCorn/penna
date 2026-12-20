"""Behavior tests for structured SubagentTimeline, History Inspector cards, and inline AgentCard expansion."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.config.defaults import int_constant
from penna.cli.panels.activity import ActivityItem, ActivityPanel
from penna.cli.panels.panel import add_panel_bindings
from penna.cli.render import Renderer
from penna.cli.screen import FullScreen
from penna.cli.render.subagent import render_subagent_detail_lines
from penna.runtime import events as ev
from penna.runtime.agent import Agent, RuntimeServices
from penna.runtime.agent_registry import DONE, RUNNING, AgentRegistry
from penna.runtime.subagent import _bg_tool_context
from penna.runtime.subagent_transcript import (
    MAX_TIMELINE_ITEMS,
    NestedAgentItem,
    NoticeItem,
    SubagentTimeline,
    TextItem,
    ThinkingItem,
    ToolItem,
)
from penna.runtime.usage import UsageTracker
from penna.context.session import Session


def _flat_text(frags: list[tuple[str, str]]) -> str:
    return "".join(t for _, t in frags)


def _has_nonempty_style(frags: list[tuple[str, str]]) -> bool:
    return any(bool(style.strip()) and bool(text.strip()) for style, text in frags)


def _dummy_screen(*, cols: int = 100, rows: int = 30) -> FullScreen:
    out = DummyOutput()
    out.get_size = lambda: SimpleNamespace(columns=cols, rows=rows)
    return FullScreen(output=out, mouse=False)


def test_timeline_thinking_and_text_coalescing_and_finalization():
    now = [10.0]
    tl = SubagentTimeline(clock=lambda: now[0])

    tl.observe(ev.ThinkingDelta(text="Let me "))
    now[0] = 10.6
    tl.observe(ev.ThinkingDelta(text="check."))
    snap1 = tl.snapshot()
    assert len(snap1.items) == 1
    think = snap1.items[0]
    assert isinstance(think, ThinkingItem)
    assert think.text == "Let me check."
    assert think.chars == len("Let me check.")
    assert think.done is False
    assert think.duration_s == pytest.approx(0.6)
    v1 = snap1.version

    tl.observe(ev.TextDelta(text="Hello "))
    tl.observe(ev.TextDelta(text="world"))
    snap2 = tl.snapshot()
    assert snap2.version > v1
    assert len(snap2.items) == 2
    assert isinstance(snap2.items[0], ThinkingItem) and snap2.items[0].done is True
    assert isinstance(snap2.items[1], TextItem) and snap2.items[1].text == "Hello world" and snap2.items[1].done is False

    tl.observe(ev.TurnEnd(turn=0, stop_reason="end_turn"))
    snap3 = tl.snapshot()
    assert isinstance(snap3.items[1], TextItem) and snap3.items[1].done is True


def test_timeline_stream_restart_discards_uncommitted_active_items():
    tl = SubagentTimeline()
    tl.observe(ev.TextDelta(text="Committed turn 1"))
    tl.observe(ev.TurnEnd(turn=0, stop_reason="end_turn"))
    tl.observe(ev.ThinkingDelta(text="bad partial thought"))
    tl.observe(ev.StreamRestart(attempt=1, node="n1", reason="timeout"))
    snap = tl.snapshot()
    assert [it.text for it in snap.items if isinstance(it, (ThinkingItem, TextItem))] == ["Committed turn 1"]

    tl.observe(ev.ThinkingDelta(text="stale thought before text"))
    tl.observe(ev.TextDelta(text="partial dup"))
    tl.observe(ev.StreamRestart(attempt=2, node="n1", reason="eof"))
    tl.observe(ev.TextDelta(text="clean retry"))
    snap2 = tl.snapshot()
    assert [it.text for it in snap2.items if isinstance(it, (ThinkingItem, TextItem))] == [
        "Committed turn 1",
        "clean retry",
    ]


def test_timeline_tool_pairing_and_consecutive_read_coalescing():
    tl = SubagentTimeline()
    tl.observe(ev.ToolCall(id="r1", name="Read", args={"file_path": "a.py"}))
    tl.observe(ev.ToolCall(id="r2", name="Read", args={"file_path": "b.py"}))
    tl.observe(ev.ToolCall(id="b1", name="Bash", args={"command": "echo hi"}))
    tl.observe(ev.ToolResult(tool_call_id="r1", name="Read", content="1\talpha\n", duration_s=0.1))
    tl.observe(ev.ToolResult(tool_call_id="r2", name="Read", content="1\tbeta\n", is_error=True, duration_s=0.2))
    tl.observe(ev.ToolResult(tool_call_id="b1", name="Bash", content="hi\n", duration_s=0.5))

    snap = tl.snapshot()
    assert len(snap.items) == 2
    read_group = snap.items[0]
    bash_item = snap.items[1]
    assert isinstance(read_group, ToolItem)
    assert len(read_group.coalesced) == 2
    assert read_group.state == "error"
    assert read_group.is_error is True
    assert read_group.duration_s == pytest.approx(0.3)
    assert read_group.coalesced[0].state == "success"
    assert read_group.coalesced[1].state == "error"
    assert isinstance(bash_item, ToolItem)
    assert bash_item.state == "success"
    assert bash_item.content == "hi\n"
    assert bash_item.duration_s == pytest.approx(0.5)


def test_timeline_nested_agents_and_notices():
    tl = SubagentTimeline()
    tl.observe(ev.CompactionStarted(kind="summary", reason="threshold", tokens_before=40000))
    tl.observe(ev.CompactionDone(kind="summary", tokens_before=40000, tokens_after=12000, detail="ok"))
    tl.observe(ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm x"}, reason="confirm"))
    tl.observe(ev.SubagentSpawned(name="sub1.sub2", title="Explore", description="scan", model="fast-1", background=True))
    tl.observe(
        ev.SubagentFinished(
            name="sub1.sub2",
            title="Explore",
            stop_reason="end_turn",
            turns=2,
            tool_calls=3,
            prompt_tokens=1000,
            completion_tokens=200,
            duration_s=5.0,
            result_preview="found 3 files",
        )
    )

    snap = tl.snapshot()
    notices = [it for it in snap.items if isinstance(it, NoticeItem)]
    assert [n.kind for n in notices] == ["compaction", "compaction", "permission"]
    assert "40.0k → 12.0k" in notices[1].text
    assert "等待核准 Bash" in notices[2].text

    nested = [it for it in snap.items if isinstance(it, NestedAgentItem)]
    assert len(nested) == 1
    assert nested[0].status == "done"
    assert nested[0].label == "完成"
    assert "3 次工具" in nested[0].summary
    assert nested[0].result == "found 3 files"


def test_timeline_caps_items_and_tracks_dropped_count():
    tl = SubagentTimeline()
    total = MAX_TIMELINE_ITEMS + 15
    for i in range(total):
        tl.observe(ev.ToolCall(id=f"c{i}", name="Bash", args={"command": f"echo {i}"}))
    snap = tl.snapshot()
    assert len(snap.items) == MAX_TIMELINE_ITEMS
    assert snap.dropped_count == 15
    first = snap.items[0]
    assert isinstance(first, ToolItem) and first.call_id == "c15"


def test_timeline_finish_cancels_running_tools_and_keeps_full_result():
    tl = SubagentTimeline()
    tl.observe(ev.ThinkingDelta(text="working"))
    tl.observe(ev.ToolCall(id="r1", name="Read", args={"file_path": "a.py"}))
    tl.observe(ev.ToolCall(id="r2", name="Read", args={"file_path": "b.py"}))
    tl.observe(ev.ToolResult(tool_call_id="r1", name="Read", content="1\tok\n"))

    full_report = "FULL-REPORT-" + ("x" * 1000)
    tl.finish("done", stop_reason="end_turn", final_result=full_report)
    snap = tl.snapshot()
    assert isinstance(snap.items[0], ThinkingItem) and snap.items[0].done is True
    group = snap.items[1]
    assert isinstance(group, ToolItem)
    assert group.coalesced[0].state == "success"
    assert group.coalesced[1].state == "canceled"
    assert snap.final_stop == "end_turn"
    assert snap.final_result == full_report

    later_report = "LATER-" + ("y" * 600)
    tl.record_result("end_turn", later_report)
    snap2 = tl.snapshot()
    assert snap2.version > snap.version
    assert snap2.final_result == later_report


def test_timeline_thread_safe_observe_and_snapshot():
    tl = SubagentTimeline()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(150):
                tl.observe(ev.ToolCall(id=f"t{i}", name="Bash", args={"command": f"echo {i}"}))
                tl.observe(ev.ToolResult(tool_call_id=f"t{i}", name="Bash", content="ok"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            prev_v = -1
            for _ in range(150):
                snap = tl.snapshot()
                assert snap.version >= prev_v
                prev_v = snap.version
                assert len(snap.items) <= MAX_TIMELINE_ITEMS
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []


def test_bg_tool_context_forwards_nested_subagent_events_to_parent_timeline(tmp_path: Path):
    services = RuntimeServices.minimal(tmp_path)
    parent = Agent.create(tmp_path, None, Session(tmp_path / "session.jsonl"), services=services, name="sub1")
    services.agent_registry.start("sub1", title="General", description="parent", usage=UsageTracker())
    services.agent_registry.observe(
        "sub1",
        ev.SubagentSpawned(name="sub1.sub2", title="Explore", description="child", model="m1", background=True),
    )

    bg_tctx = _bg_tool_context(parent, "call-nested")
    bg_tctx.send(
        ev.SubagentFinished(
            name="sub1.sub2",
            title="Explore",
            stop_reason="end_turn",
            turns=1,
            tool_calls=2,
            result_preview="nested done",
        )
    )
    snap = services.agent_registry.timeline_snapshot("sub1")
    assert snap is not None
    nested = [it for it in snap.items if isinstance(it, NestedAgentItem)]
    assert len(nested) == 1
    assert nested[0].status == "done"
    assert nested[0].result == "nested done"


def test_activity_panel_subagent_renders_styled_cards_toggle_and_preserves_shell_plain_text(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", description="scan repo", model="fast-1", background=True, usage=UsageTracker())
    reg.observe("sub1", ev.ThinkingDelta(text="Deep reasoning line 1\nDeep reasoning line 2"))
    reg.observe("sub1", ev.TextDelta(text="Plain **not bold** output"))
    reg.observe("sub1", ev.ToolCall(id="t1", name="Read", args={"file_path": "alpha.py"}))
    reg.observe("sub1", ev.ToolResult(tool_call_id="t1", name="Read", content="1\tSECRET_READ_LINE\n", duration_s=0.2))
    reg.observe("sub1", ev.CompactionDone(kind="summary", tokens_before=10000, tokens_after=2500))
    reg.finish("sub1", DONE)
    long_report = "REPORT-HEAD-" + ("Z" * 400) + "-REPORT-TAIL"
    reg.record_result("sub1", "end_turn", long_report)

    items = [
        ActivityItem(id="sub1", kind="agent", title="Explore", description="scan repo", model="fast-1", status=DONE),
        ActivityItem(id="bg_1", kind="shell", title="bg_1", description="echo test", status=RUNNING, activity="running"),
    ]
    panel = ActivityPanel(
        fetch_items=lambda: list(items),
        fetch_log=lambda item_id: ["plain shell line 1", "plain shell line 2"] if item_id == "bg_1" else [],
        fetch_timeline=reg.timeline_snapshot,
    )

    panel.handle("enter")
    assert panel.subview == "detail"

    collapsed_frags = panel.render(100, 32)
    collapsed_txt = _flat_text(collapsed_frags)
    assert _has_nonempty_style(collapsed_frags)
    assert "Plain **not bold** output" in collapsed_txt
    assert "Read(alpha.py)" in collapsed_txt
    assert "REPORT-TAIL" in collapsed_txt
    assert "Deep reasoning line 1" not in collapsed_txt
    assert "SECRET_READ_LINE" not in collapsed_txt
    assert "o/Ctrl+O 展開/收合" in collapsed_txt

    panel.insert("o")
    expanded_frags = panel.render(100, 40)
    expanded_txt = _flat_text(expanded_frags)
    assert "Deep reasoning line 1" in expanded_txt
    assert "SECRET_READ_LINE" in expanded_txt

    panel.handle("c-o")
    recollapsed_txt = _flat_text(panel.render(100, 40))
    assert "SECRET_READ_LINE" not in recollapsed_txt

    panel.handle("right")
    assert panel.selected_item().id == "bg_1"
    shell_frags = panel.render(100, 20)
    shell_txt = _flat_text(shell_frags)
    assert "plain shell line 1" in shell_txt
    assert "plain shell line 2" in shell_txt
    body_frags = [f for f in shell_frags if "plain shell line 1" in f[1]]
    assert body_frags and all(style == "" for style, _ in body_frags)


def test_activity_panel_shows_dropped_banner_and_scrolls_styled_lines():
    tl = SubagentTimeline()
    for i in range(MAX_TIMELINE_ITEMS + 7):
        tl.observe(ev.ToolCall(id=f"c{i}", name="Bash", args={"command": f"echo item-{i}"}))
        tl.observe(ev.ToolResult(tool_call_id=f"c{i}", name="Bash", content=f"out-{i}\n"))
    snap = tl.snapshot()
    items = [ActivityItem(id="sub_big", kind="agent", title="General", status=DONE)]
    panel = ActivityPanel(
        fetch_items=lambda: items,
        fetch_timeline=lambda _id: snap,
        initial_id="sub_big",
        initial_subview="detail",
    )

    bottom_txt = _flat_text(panel.render(90, 18))
    assert f"item-{MAX_TIMELINE_ITEMS + 6}" in bottom_txt

    panel.insert("g")
    top_txt = _flat_text(panel.render(90, 18))
    assert "已省略前 7 個早期項目" in top_txt


def test_render_subagent_detail_reuses_spill_cache(tmp_path: Path):
    big_content = "\n".join(f"line {i}" for i in range(int_constant("CARD_EXPANDED_LINES") + 30))
    tl = SubagentTimeline()
    tl.observe(ev.ToolCall(id="big1", name="Bash", args={"command": "cat huge"}))
    tl.observe(ev.ToolResult(tool_call_id="big1", name="Bash", content=big_content))
    snap = tl.snapshot()
    spill_cache: dict[tuple[str, str, int], str] = {}
    console = Console(highlight=False)

    render_subagent_detail_lines(
        snap, 90, expanded=True, console=console, agent_id="sub_s", workdir=tmp_path, spill_cache=spill_cache
    )
    assert len(spill_cache) == 1
    first_path = next(iter(spill_cache.values()))
    assert first_path and Path(first_path).is_file()

    render_subagent_detail_lines(
        snap, 90, expanded=True, console=console, agent_id="sub_s", workdir=tmp_path, spill_cache=spill_cache
    )
    assert len(spill_cache) == 1
    assert next(iter(spill_cache.values())) == first_path
    Path(first_path).unlink(missing_ok=True)


def test_add_panel_bindings_routes_ctrl_o_to_panel_handle():
    kb = KeyBindings()
    seen: list[str] = []

    class _StubPanel:
        editing = False
        closed = False

        def handle(self, key: str) -> None:
            seen.append(key)

        def insert(self, text: str, *, pasted: bool = False) -> None:
            seen.append(f"ins:{text}")

    panel = _StubPanel()
    add_panel_bindings(kb, lambda: panel, lambda _event: None)
    co_bindings = [b for b in kb.bindings if b.keys == ("c-o",)]
    assert co_bindings, "c-o must be registered in add_panel_bindings"
    co_bindings[-1].handler(SimpleNamespace())
    assert seen == ["c-o"]


def test_inline_agent_card_expands_background_subagent_from_timeline_with_full_report():
    screen = _dummy_screen()
    reg = AgentRegistry()
    reg.start("sub_bg", title="Explore", description="audit code", model="fast-1", background=True, usage=UsageTracker())
    reg.observe("sub_bg", ev.ToolCall(id="r1", name="Read", args={"file_path": "src/app.py"}))
    reg.observe("sub_bg", ev.ToolResult(tool_call_id="r1", name="Read", content="1\tFOUND_TARGET\n", duration_s=0.3))
    reg.finish("sub_bg", DONE)
    full_report = "BG-FULL-" + ("Q" * 350) + "-END-MARKER"
    reg.record_result("sub_bg", "end_turn", full_report)

    renderer = Renderer(screen.console, ui_store=screen.ui.store)
    captured: dict[str, object] = {}
    renderer.card_sink = lambda cid, txt: captured.__setitem__(cid, txt)
    renderer.agent_timeline_fn = reg.timeline_snapshot
    renderer.agent_log_fn = lambda _name: ["PLAIN LOG SHOULD NOT BE USED"]

    renderer.handle(
        ev.SubagentSpawned(
            name="sub_bg", title="Explore", description="audit code", model="fast-1", background=True, tool_call_id="call1"
        )
    )
    renderer.handle(
        ev.SubagentFinished(
            name="sub_bg",
            title="Explore",
            stop_reason="end_turn",
            turns=1,
            tool_calls=1,
            result_preview=full_report[:200],
            background=True,
        )
    )
    card_id = next(iter(captured))
    assert "FOUND_TARGET" not in captured[card_id].plain

    assert renderer.toggle_all_cards() is True
    expanded_plain = captured[card_id].plain
    assert "Read(src/app.py)" in expanded_plain
    assert "FOUND_TARGET" in expanded_plain
    assert "-END-MARKER" in expanded_plain
    assert "PLAIN LOG SHOULD NOT BE USED" not in expanded_plain
