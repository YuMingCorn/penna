from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console
from rich.text import Text

from penna.cli.render import (
    Renderer,
    agent_status_text,
    agent_text,
    card_text,
    fmt_tool_args,
    glyph,
    is_collapsible,
    short_model_label,
    shorten_path,
    thinking_text,
)
from penna.cli.tui_state import AgentCard, ThinkingCard, ToolCard
from penna.runtime import events as ev


class _EncodedStringIO(io.StringIO):
    def __init__(self, enc: str) -> None:
        super().__init__()
        self._enc = enc

    @property
    def encoding(self) -> str:
        return self._enc


def _make_console(*, encoding: str = "utf-8", force_terminal: bool = False, width: int = 120) -> tuple[Console, io.StringIO]:
    buf: io.StringIO = _EncodedStringIO(encoding) if encoding != "utf-8" else io.StringIO()
    con = Console(file=buf, force_terminal=force_terminal, width=width, highlight=False)
    return con, buf


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


# ---- 1. TurnEnd per-turn telemetry visibility ----------------------------------------------------------------------


def test_turn_end_header_hidden_by_default_and_shown_when_enabled():
    con_default, buf_default = _make_console()
    r_default = Renderer(con_default)
    r_default.handle(ev.TurnEnd(turn=0, stop_reason="tool_use", prompt_tokens=12000, completion_tokens=450,
                                tool_calls=2, duration_s=1.4))
    assert "第 1 輪" not in buf_default.getvalue()

    con_verbose, buf_verbose = _make_console()
    r_verbose = Renderer(con_verbose, show_turn_telemetry=True)
    r_verbose.handle(ev.TurnEnd(turn=2, stop_reason="tool_use", prompt_tokens=12000, completion_tokens=450,
                                tool_calls=2, duration_s=1.4))
    out = buf_verbose.getvalue()
    assert "第 3 輪" in out
    assert "12.0k in / 450 out" in out
    assert "2 次工具" in out
    assert "1.4s" in out


def test_turn_end_still_refreshes_status_bar_when_telemetry_hidden():
    con, _ = _make_console(force_terminal=True)
    status_calls = 0

    def status_fn() -> Text:
        nonlocal status_calls
        status_calls += 1
        return Text("status")

    r = Renderer(con, status_fn=status_fn, show_turn_telemetry=False)
    r.draw_status_elsewhere = lambda _bar: True
    r.handle(ev.TurnEnd(turn=0, stop_reason="end_turn", prompt_tokens=100, completion_tokens=20, duration_s=0.5))
    assert status_calls == 1


# ---- 2. Path shortening & fmt_tool_args ----------------------------------------------------------------------------


def test_shorten_path_workdir_home_and_external(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_user"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    work = fake_home / "projects" / "demo"
    work.mkdir(parents=True)
    in_work = work / "src" / "penna" / "render.py"
    in_home = fake_home / ".penna" / "plugins" / "pstack" / "doc.md"
    outside = tmp_path / "other_root" / "external.txt"

    assert shorten_path(str(in_work), work) == "src/penna/render.py"
    assert shorten_path(str(work), work) == "."
    assert shorten_path(str(in_home), work) == "~/.penna/plugins/pstack/doc.md"
    assert shorten_path(str(fake_home), work) == "~"
    assert shorten_path(str(outside), work) == str(outside)
    assert shorten_path("relative/notes.txt", work) == "relative/notes.txt"


def test_fmt_tool_args_shortens_paths_for_file_tools(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_user"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    work = fake_home / "repo"
    work.mkdir()
    inside = work / "src" / "app.py"
    in_home = fake_home / ".penna" / "config.json"

    assert fmt_tool_args("Read", {"file_path": str(inside), "offset": 10, "limit": 20}, workdir=work) == "src/app.py:10-29"
    assert fmt_tool_args("Read", {"file_path": str(in_home)}, workdir=work) == "~/.penna/config.json"
    assert fmt_tool_args("Glob", {"pattern": "*.py", "path": str(work / "src")}, workdir=work) == "*.py in src"
    assert fmt_tool_args("Glob", {"pattern": "*.py", "path": str(work)}, workdir=work) == "*.py"
    assert fmt_tool_args("Grep", {"pattern": "TODO", "path": str(work / "src"), "glob": "*.py"}, workdir=work) == "TODO in src (*.py)"
    assert fmt_tool_args("Write", {"file_path": str(inside), "content": "x = 1"}, workdir=work) == "src/app.py"
    assert fmt_tool_args("Edit", {"file_path": str(in_home), "old_string": "a", "new_string": "b"}, workdir=work) == "~/.penna/config.json"


# ---- 3. Short model labels & separated diagnostic warning sub-line -------------------------------------------------


def test_short_model_label_rules():
    assert short_model_label("m1") == "m1"
    assert short_model_label("fast-1") == "fast-1"
    assert short_model_label("claude-opus-5-5-high") == "claude-opus-5-5-high"
    assert short_model_label("qwen4-35b-a3b-ukisai-gsq-rco-iq3_s") == "qwen4-35b-a3b-ukisai-gsq-rco"
    assert short_model_label("unsloth/Qwen3-32B-Instruct-Q4_K_M-GGUF") == "Qwen3-32B-Instruct"

    overlong = "org/this-is-an-extremely-long-custom-model-identifier-v99"
    shortened = short_model_label(overlong)
    assert len(shortened) <= 28
    assert shortened.endswith("…")
    assert "/" not in shortened


def test_agent_text_shortens_model_collapsed_and_separates_meta_note():
    con, _ = _make_console()
    long_model = "unsloth/qwen4-35b-a3b-ukisai-gsq-rco-iq3_s"
    note = "model 'claude-opus-5-5-xhigh-fast' is not a model node; using default"
    card = AgentCard(
        id="agent1",
        name="sub1",
        title="pstack:poteto-agent",
        description="measure memory",
        model=long_model,
        background=True,
        status="running",
        activity="思考中",
        compaction_note="壓縮 50.0k → 12.0k",
        meta_note=note,
    )

    status = agent_status_text(card)
    assert "背景執行中 · 思考中" in status
    assert "壓縮 50.0k → 12.0k" in status
    assert note not in status

    collapsed_lines = agent_text(con, card, expanded=False).plain.splitlines()
    assert len(collapsed_lines) == 3
    assert long_model not in collapsed_lines[0]
    assert "qwen4-35b-a3b-ukisai-gsq-rco" in collapsed_lines[0]
    assert "⎿" in collapsed_lines[1]
    assert note not in collapsed_lines[1]
    assert collapsed_lines[2].strip().startswith("⚠ ")
    assert note in collapsed_lines[2]

    expanded_lines = agent_text(con, card, expanded=True).plain.splitlines()
    assert long_model in expanded_lines[0]
    assert note in expanded_lines[2]

    # ASCII and cp950 consoles degrade warning glyph cleanly to "!"
    ascii_con, _ = _make_console(encoding="ascii")
    assert glyph(ascii_con, "⚠") == "!"
    assert glyph("cp950", "⚠") == "!"
    ascii_lines = agent_text(ascii_con, card, expanded=False).plain.splitlines()
    assert ascii_lines[2].strip().startswith("! ")


# ---- 4. Consecutive Read coalescing --------------------------------------------------------------------------------


def test_consecutive_reads_coalesce_and_expand_on_ctrl_o(tmp_path):
    con, _ = _make_console()
    blocks: dict[str, Text] = {}
    renderer = Renderer(con, workdir=tmp_path)
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)

    files = [tmp_path / "a.py", tmp_path / "sub" / "b.py", tmp_path / "c.py", tmp_path / "d.py"]
    for i, path in enumerate(files, start=1):
        renderer.handle(ev.ToolCall(id=f"r{i}", name="Read", args={"file_path": str(path)}))
        renderer.handle(ev.ToolResult(
            tool_call_id=f"r{i}",
            name="Read",
            content=f"   1\tline from file {i}",
            duration_s=0.1,
        ))

    cards = renderer.ui_store.get().cards
    assert len(cards) == 1
    assert len(blocks) == 1
    group = cards[0]
    assert isinstance(group, ToolCard)
    assert len(group.coalesced) == 4
    assert group.state == "success"
    assert abs((group.duration_s or 0.0) - 0.4) < 1e-6
    assert is_collapsible(group) is True

    collapsed = blocks[group.id].plain
    assert "Read 4 files" in collapsed
    assert "(0.4s)" in collapsed
    assert "a.py, sub/b.py, c.py +1" in collapsed
    assert "Ctrl+O 展開" in collapsed

    assert renderer.toggle_all_cards() is True
    expanded = blocks[group.id].plain
    assert "Read(a.py)" in expanded
    assert "Read(sub/b.py)" in expanded
    assert "Read(d.py)" in expanded
    assert "line from file 4" in expanded
    assert "Ctrl+O 收合" in expanded


def test_parallel_reads_coalesce_and_track_running_and_error_states(tmp_path):
    con, _ = _make_console()
    blocks: dict[str, Text] = {}
    renderer = Renderer(con, workdir=tmp_path)
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)

    renderer.handle(ev.ToolCall(id="p1", name="Read", args={"file_path": str(tmp_path / "one.py")}))
    renderer.handle(ev.ToolCall(id="p2", name="Read", args={"file_path": str(tmp_path / "two.py")}))

    assert len(blocks) == 1
    group = renderer.ui_store.get().cards[0]
    assert isinstance(group, ToolCard) and group.state == "running"
    assert "執行中 2/2" in blocks[group.id].plain

    renderer.handle(ev.ToolResult(tool_call_id="p1", name="Read", content="   1\tok", duration_s=0.2))
    group = renderer.ui_store.get().cards[0]
    assert isinstance(group, ToolCard) and group.state == "running"
    assert "執行中 1/2" in blocks[group.id].plain

    renderer.handle(ev.ToolResult(tool_call_id="p2", name="Read", content="Error: not found", is_error=True, duration_s=0.1))
    group = renderer.ui_store.get().cards[0]
    assert isinstance(group, ToolCard) and group.state == "error"
    assert "1 個失敗" in blocks[group.id].plain


def test_read_coalescing_breaks_on_intervening_text_or_non_read_tool(tmp_path):
    con, _ = _make_console()
    blocks: dict[str, Text] = {}
    renderer = Renderer(con, workdir=tmp_path)
    renderer.card_sink = lambda key, text: blocks.__setitem__(key, text)

    # First Read
    renderer.handle(ev.ToolCall(id="r1", name="Read", args={"file_path": str(tmp_path / "a.py")}))
    renderer.handle(ev.ToolResult(tool_call_id="r1", name="Read", content="   1\ta", duration_s=0.1))
    # Interrupted by TextDelta
    renderer.handle(ev.TextDelta(text="Checking next file."))
    # Second Read -> must be a fresh card
    renderer.handle(ev.ToolCall(id="r2", name="Read", args={"file_path": str(tmp_path / "b.py")}))
    renderer.handle(ev.ToolResult(tool_call_id="r2", name="Read", content="   1\tb", duration_s=0.1))
    # Interrupted by non-Read ToolCall
    renderer.handle(ev.ToolCall(id="g1", name="Grep", args={"pattern": "foo"}))
    renderer.handle(ev.ToolResult(tool_call_id="g1", name="Grep", content="(no matches)", duration_s=0.1))
    # Third Read -> must be another fresh card
    renderer.handle(ev.ToolCall(id="r3", name="Read", args={"file_path": str(tmp_path / "c.py")}))
    renderer.handle(ev.ToolResult(tool_call_id="r3", name="Read", content="   1\tc", duration_s=0.1))

    cards = renderer.ui_store.get().cards
    assert len(cards) == 4
    assert all(isinstance(c, ToolCard) and len(c.coalesced) == 0 for c in cards)


# ---- 5. Four-mode thinking_display & cloud omitted degradation -----------------------------------------------------


def test_thinking_display_four_modes_for_local_raw_thinking():
    raw_thought = "First reasoning step about architecture.\nSecond line checking edge cases.\nThird hidden detail."

    # 1. hidden: no card emitted, but ui_store activity still marks 思考中
    con_h, buf_h = _make_console()
    blocks_h: dict[str, Text] = {}
    clock = _ManualClock(10.0)
    r_hidden = Renderer(con_h, clock=clock, thinking_display="hidden")
    r_hidden.card_sink = lambda k, t: blocks_h.__setitem__(k, t)
    r_hidden.handle(ev.ThinkingDelta(text=raw_thought))
    assert r_hidden.ui_store.get().activity is not None
    assert r_hidden.ui_store.get().activity.label == "思考中"
    clock.advance(2.0)
    r_hidden.end_stream()
    assert blocks_h == {}
    assert r_hidden.ui_store.get().cards == ()
    assert buf_h.getvalue() == ""

    # 2. collapsed: single line with char count + duration + Ctrl+O hint; expands on Ctrl+O
    con_c, _ = _make_console()
    blocks_c: dict[str, Text] = {}
    clock = _ManualClock(20.0)
    r_collapsed = Renderer(con_c, clock=clock, thinking_display="collapsed")
    r_collapsed.card_sink = lambda k, t: blocks_c.__setitem__(k, t)
    r_collapsed.handle(ev.ThinkingDelta(text=raw_thought))
    clock.advance(1.5)
    r_collapsed.end_stream()
    card = r_collapsed.ui_store.get().cards[0]
    assert isinstance(card, ThinkingCard) and card.done and not card.omitted
    assert is_collapsible(card) is True
    collapsed_plain = blocks_c[card.id].plain
    assert f"思考 {len(raw_thought)} 字 (1.5s)（Ctrl+O 展開）" in collapsed_plain
    assert "First reasoning step" not in collapsed_plain
    assert r_collapsed.toggle_all_cards() is True
    expanded_plain = blocks_c[card.id].plain
    assert "Ctrl+O 收合" in expanded_plain
    assert "Third hidden detail." in expanded_plain

    # 3. summary: header + 1-2 line trimmed excerpt + ellipsis for extra lines
    con_s, _ = _make_console()
    blocks_s: dict[str, Text] = {}
    clock = _ManualClock(30.0)
    r_summary = Renderer(con_s, clock=clock, thinking_display="summary")
    r_summary.card_sink = lambda k, t: blocks_s.__setitem__(k, t)
    r_summary.handle(ev.ThinkingDelta(text=raw_thought))
    clock.advance(2.3)
    r_summary.end_stream()
    s_plain = next(iter(blocks_s.values())).plain
    assert f"思考 {len(raw_thought)} 字 (2.3s)（Ctrl+O 展開）" in s_plain
    assert "First reasoning step about architecture." in s_plain
    assert "Second line checking edge cases.…" in s_plain
    assert "Third hidden detail." not in s_plain

    # 4. full: renders all lines immediately without requiring Ctrl+O
    con_f, _ = _make_console()
    blocks_f: dict[str, Text] = {}
    clock = _ManualClock(40.0)
    r_full = Renderer(con_f, clock=clock, thinking_display="full")
    r_full.card_sink = lambda k, t: blocks_f.__setitem__(k, t)
    r_full.handle(ev.ThinkingDelta(text=raw_thought))
    clock.advance(0.8)
    r_full.end_stream()
    f_plain = next(iter(blocks_f.values())).plain
    assert f"思考 {len(raw_thought)} 字 (0.8s)" in f_plain
    assert "Ctrl+O" not in f_plain
    assert "Third hidden detail." in f_plain


def test_thinking_display_cloud_omitted_graceful_degradation_and_clock():
    # Card sink mode across collapsed / summary / full -> single-line status with duration, not collapsible
    for mode in ("collapsed", "summary", "full"):
        con, _ = _make_console()
        blocks: dict[str, Text] = {}
        clock = _ManualClock(50.0)
        r = Renderer(con, clock=clock, thinking_display=mode)
        r.card_sink = lambda k, t: blocks.__setitem__(k, t)

        r.handle(ev.ThinkingDelta(text="", omitted=True))
        card_id = next(iter(blocks.keys()))
        assert "思考中…" in blocks[card_id].plain

        clock.advance(1.2)
        r.handle(ev.ThinkingDelta(text="", omitted=True))
        assert "思考中… (1.2s)" in blocks[card_id].plain

        clock.advance(2.0)  # total elapsed = 3.2s
        r.end_stream()

        cards = r.ui_store.get().cards
        assert len(cards) == 1
        card = cards[0]
        assert isinstance(card, ThinkingCard)
        assert card.done is True
        assert card.omitted is True
        assert card.chars == 0
        assert is_collapsible(card) is False
        assert r.toggle_all_cards() is False

        done_plain = blocks[card_id].plain
        assert "思考完成 (3.2s)" in done_plain
        assert "Ctrl+O" not in done_plain

    # Hidden mode suppresses omitted thinking card as well, while keeping activity label
    con_h, _ = _make_console()
    blocks_h: dict[str, Text] = {}
    clock_h = _ManualClock(60.0)
    r_h = Renderer(con_h, clock=clock_h, thinking_display="hidden")
    r_h.card_sink = lambda k, t: blocks_h.__setitem__(k, t)
    r_h.handle(ev.ThinkingDelta(text="", omitted=True))
    assert r_h.ui_store.get().activity is not None and r_h.ui_store.get().activity.label == "思考中"
    clock_h.advance(3.2)
    r_h.end_stream()
    assert blocks_h == {}
    assert r_h.ui_store.get().cards == ()

    # Inline mode (no card_sink) respects omitted degradation and duration
    con_in, buf_in = _make_console()
    clock_in = _ManualClock(70.0)
    r_in = Renderer(con_in, clock=clock_in, thinking_display="summary")
    r_in.handle(ev.ThinkingDelta(text="", omitted=True))
    clock_in.advance(3.2)
    r_in.end_stream()
    assert "思考完成 (3.2s)" in buf_in.getvalue()
    assert "Ctrl+O" not in buf_in.getvalue()

    # Direct thinking_text check for hidden mode and Penna nib-diamond glyph
    assert thinking_text(con_in, ThinkingCard("t1", 10, "hi", done=True, duration_s=1.0), False, mode="hidden").plain == ""
    assert thinking_text(con_in, ThinkingCard("t1", 10, "hi", done=False), False).plain.startswith("❖ 思考中")
    assert thinking_text("ascii", ThinkingCard("t1", 10, "hi", done=False), False).plain.startswith("* 思考中")  # type: ignore[arg-type]
