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
from penna.cli.screen.overlays import activity_fragments
from penna.cli.spinner import THINKING_VERBS, SpinnerSpec
from penna.cli.tui_state import Activity, AgentCard, ThinkingCard, ToolCard
from penna.utils import events as ev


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
    # Card sink mode across collapsed / summary / full -> live progress stays in activity bar,
    # and end_stream commits a single non-collapsible done card.
    for mode in ("collapsed", "summary", "full"):
        con, _ = _make_console()
        blocks: dict[str, Text] = {}
        clock = _ManualClock(50.0)
        r = Renderer(con, clock=clock, thinking_display=mode)
        r.card_sink = lambda k, t: blocks.__setitem__(k, t)

        r.handle(ev.ThinkingDelta(text="", omitted=True))
        assert blocks == {}
        assert r.ui_store.get().cards == ()
        act = r.ui_store.get().activity
        assert act is not None
        assert act.label == "思考中"
        assert act.thinking_chars == 0
        assert act.thinking_started == 50.0
        assert act.thinking_omitted is True

        clock.advance(1.2)
        r.handle(ev.ThinkingDelta(text="", omitted=True))
        assert blocks == {}
        frags = activity_fragments(
            80,
            activity=r.ui_store.get().activity,
            tools=(),
            request_started=r.ui_store.get().request_started,
            spin=1,
            spec=SpinnerSpec(reduced_motion=True),
            encoding="utf-8",
            now=clock(),
            interruptible=True,
            interrupt_hint="Esc 中斷",
        )
        plain = "".join(txt for _, txt in frags)
        assert "思考中…" in plain
        assert "已省略" in plain
        assert "0 字" not in plain
        assert "(1.2s · Esc 中斷)" in plain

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

        done_plain = blocks[card.id].plain
        assert "思考完成 (3.2s)" in done_plain
        assert "Ctrl+O" not in done_plain

    # Hidden mode suppresses omitted thinking card as well, while keeping activity label
    con_h, _ = _make_console()
    blocks_h: dict[str, Text] = {}
    clock_h = _ManualClock(60.0)
    r_h = Renderer(con_h, clock=clock_h, thinking_display="hidden")
    r_h.card_sink = lambda k, t: blocks_h.__setitem__(k, t)
    r_h.handle(ev.ThinkingDelta(text="", omitted=True))
    act_h = r_h.ui_store.get().activity
    assert act_h is not None and act_h.label == "思考中" and act_h.thinking_chars == 0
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


# ---- 6. F12: Thinking progress merged into single activity bar & Option A done summary dedup -----------------------


def test_f12_thinking_streams_only_in_activity_bar_and_commits_card_on_end():
    con, _ = _make_console()
    blocks: dict[str, Text] = {}
    clock = _ManualClock(100.0)
    r = Renderer(con, clock=clock, thinking_display="collapsed")
    r.card_sink = lambda k, t: blocks.__setitem__(k, t)
    r.begin_request()

    # Simulate an earlier 10s tool turn so request_started != thinking_started.
    clock.advance(10.0)
    r.handle(ev.ThinkingDelta(text="a" * 120))
    assert blocks == {}
    assert r.ui_store.get().cards == ()
    act = r.ui_store.get().activity
    assert act is not None
    assert act.label == "思考中"
    assert act.thinking_chars == 120
    assert act.thinking_started == 110.0

    # Within THINKING_PUT_INTERVAL_S (0.1s), ui_store update is throttled.
    clock.advance(0.05)
    r.handle(ev.ThinkingDelta(text="b" * 80))
    assert r.ui_store.get().activity is not None
    assert r.ui_store.get().activity.thinking_chars == 120

    # Once throttle window elapses, ui_store activity reflects accumulated chars.
    clock.advance(27.95)  # total thinking elapsed = 28.0s (request elapsed = 38.0s)
    r.handle(ev.ThinkingDelta(text="c" * 4105))
    act2 = r.ui_store.get().activity
    assert act2 is not None
    assert act2.thinking_chars == 4305
    assert act2.thinking_started == 110.0
    assert blocks == {}
    assert r.ui_store.get().cards == ()

    # Activity bar uses phase-scoped timer (28s, not 38s), rotating spinner verb, and shimmer.
    frags = activity_fragments(
        100,
        activity=act2,
        tools=(),
        request_started=r.ui_store.get().request_started,
        spin=2,
        spec=SpinnerSpec(preset="nib", shimmer=True, spinner_verbs=True),
        encoding="utf-8",
        now=clock(),
        interruptible=True,
        interrupt_hint="Esc 中斷",
    )
    plain = "".join(txt for _, txt in frags)
    assert any(f"{verb}… 4305 字 (28s · Esc 中斷)" in plain for verb in THINKING_VERBS), plain
    assert len(frags) > 3  # shimmer splits label into multiple fragments

    # Transitioning to text commits a single collapsible done ThinkingCard whose duration matches 28s.
    r.handle(ev.TextDelta(text="Final answer."))
    cards = r.ui_store.get().cards
    assert len(cards) == 1
    card = cards[0]
    assert isinstance(card, ThinkingCard)
    assert card.done is True
    assert card.chars == 4305
    assert abs(card.duration_s - 28.0) < 1e-6
    assert "❖ 思考 4305 字 (28s)（Ctrl+O 展開）" in blocks[card.id].plain
    assert r.ui_store.get().activity is not None
    assert r.ui_store.get().activity.label == "回覆中"
    assert r.ui_store.get().activity.thinking_chars == 0


def test_f12_activity_fragments_narrow_shedding_reduced_motion_and_ascii(monkeypatch):
    from prompt_toolkit.utils import get_cwidth

    monkeypatch.delenv("NO_COLOR", raising=False)
    act = Activity(label="思考中", thinking_chars=4305, thinking_started=10.0)

    # 1. Narrow width sheds cancel hint first, then truncates verb while preserving count + elapsed.
    for width in (34, 24, 16, 8):
        frags = activity_fragments(
            width,
            activity=act,
            tools=(),
            request_started=0.0,
            spin=1,
            spec=SpinnerSpec(preset="nib", shimmer=False, spinner_verbs=True),
            encoding="utf-8",
            now=38.0,
            interruptible=True,
            interrupt_hint="Esc 中斷",
        )
        plain = "".join(txt for _, txt in frags)
        assert get_cwidth(plain) <= width, (width, plain)
        if width == 24:
            assert "4305 字" in plain
            assert "(28s)" in plain
            assert "Esc 中斷" not in plain

    # 2. reduced_motion & minimal freeze frame, disable shimmer/verbs, keep Chinese label + count + timer.
    for spec in (SpinnerSpec(preset="nib", reduced_motion=True), SpinnerSpec(preset="nib", visual="minimal")):
        frags = activity_fragments(
            80,
            activity=act,
            tools=(),
            request_started=0.0,
            spin=5,
            spec=spec,
            encoding="utf-8",
            now=38.0,
            interruptible=True,
            interrupt_hint="Esc 中斷",
        )
        plain = "".join(txt for _, txt in frags)
        assert plain == "· 思考中… 4305 字 (28s · Esc 中斷)"
        assert len(frags) == 3  # head, flat label (no shimmer), tail

    # 3. ASCII encoding degrades spinner frame safely.
    ascii_frags = activity_fragments(
        80,
        activity=act,
        tools=(),
        request_started=0.0,
        spin=1,
        spec=SpinnerSpec(preset="nib", reduced_motion=True),
        encoding="ascii",
        now=38.0,
        interruptible=False,
        interrupt_hint="Esc 中斷",
    )
    assert "".join(txt for _, txt in ascii_frags).startswith("- 思考中… 4305 字 (28s)")


def test_activity_fragments_thinking_omitted_indicator_and_narrow_width():
    from prompt_toolkit.utils import get_cwidth

    for chars in (0, 120):
        act = Activity(label="思考中", thinking_chars=chars, thinking_started=10.0, thinking_omitted=True)
        wide = "".join(
            txt for _, txt in activity_fragments(
                80,
                activity=act,
                tools=(),
                request_started=0.0,
                spin=1,
                spec=SpinnerSpec(reduced_motion=True),
                encoding="utf-8",
                now=15.0,
                interruptible=True,
                interrupt_hint="Esc 中斷",
            )
        )
        assert wide == "· 思考中… 已省略 (5.0s · Esc 中斷)"
        assert f"{chars} 字" not in wide

    act_zero = Activity(label="思考中", thinking_chars=0, thinking_started=10.0, thinking_omitted=True)
    for width in (30, 24, 14, 8):
        plain = "".join(
            txt for _, txt in activity_fragments(
                width,
                activity=act_zero,
                tools=(),
                request_started=0.0,
                spin=1,
                spec=SpinnerSpec(reduced_motion=True),
                encoding="utf-8",
                now=15.0,
                interruptible=True,
                interrupt_hint="Esc 中斷",
            )
        )
        assert get_cwidth(plain) <= width, (width, plain)
        if width == 24:
            assert "已省略" in plain
            assert "(5.0s)" in plain
            assert "Esc 中斷" not in plain


def test_done_summary_compact_in_fullscreen_and_full_in_headless_or_verbose():
    done_normal = ev.Done(
        final_text="ok",
        stop_reason="end_turn",
        turns=1,
        duration_s=17.0,
        usage={"prompt_tokens": 6800, "completion_tokens": 218},
    )
    done_interrupted = ev.Done(
        final_text="",
        stop_reason="interrupted",
        turns=2,
        duration_s=12.0,
        usage={"prompt_tokens": 6800, "completion_tokens": 218},
    )
    done_zero_dur = ev.Done(final_text="ok", stop_reason="end_turn", turns=1, duration_s=0.0)

    # 1. FullScreen default (card_sink attached, show_turn_telemetry=False): compact, no duplicate ctx/tokens.
    con_fs, buf_fs = _make_console()
    r_fs = Renderer(con_fs, window=32800, context_fn=lambda: 6800, show_turn_telemetry=False)
    r_fs.card_sink = lambda _k, _t: None
    r_fs.handle(done_normal)
    out_fs = buf_fs.getvalue()
    assert "完成 · 17s" in out_fs
    assert "上下文" not in out_fs
    assert "6.8k in" not in out_fs
    assert "1 輪" not in out_fs

    # Zero-duration end_turn still keeps "完成 ·" marker for E2E wait helpers.
    con_z, buf_z = _make_console()
    r_z = Renderer(con_z, window=32800, context_fn=lambda: 6800, show_turn_telemetry=False)
    r_z.card_sink = lambda _k, _t: None
    r_z.handle(done_zero_dur)
    assert "完成 · 1 輪" in buf_z.getvalue()

    # Abnormal stop keeps reason + turns + duration, still omits duplicate ctx bar.
    con_int, buf_int = _make_console()
    r_int = Renderer(con_int, window=32800, context_fn=lambda: 6800, show_turn_telemetry=False)
    r_int.card_sink = lambda _k, _t: None
    r_int.handle(done_interrupted)
    out_int = buf_int.getvalue()
    assert "已中斷" in out_int
    assert "2 輪" in out_int
    assert "12s" in out_int
    assert "上下文" not in out_int

    # 2. Non-fullscreen / headless (card_sink is None) keeps full summary.
    con_hl, buf_hl = _make_console()
    r_hl = Renderer(con_hl, window=32800, context_fn=lambda: 6800, show_turn_telemetry=False)
    r_hl.handle(done_normal)
    out_hl = buf_hl.getvalue()
    assert "完成 · 1 輪 · 6.8k in / 218 out · 17s · 上下文 6.8k/32.8k" in out_hl

    # 3. Verbose show_turn_telemetry=True in FullScreen keeps full summary.
    con_v, buf_v = _make_console()
    r_v = Renderer(con_v, window=32800, context_fn=lambda: 6800, show_turn_telemetry=True)
    r_v.card_sink = lambda _k, _t: None
    r_v.handle(done_normal)
    assert "上下文 6.8k/32.8k" in buf_v.getvalue()


def test_build_status_line_omits_last_request_s_in_fullscreen_to_avoid_done_summary_dup(tmp_path: Path):
    from types import SimpleNamespace

    from penna.cli.interactive import build_status_line
    from penna.context.session import Session

    con, _ = _make_console(width=140)
    snap = {"prompt_tokens": 6800, "completion_tokens": 218, "turns": 1, "last_request_s": 17.0}
    fake_agent = SimpleNamespace(
        effective_compaction=lambda: SimpleNamespace(clear_at=20000, summarize_at=28000),
        services=SimpleNamespace(jobs=SimpleNamespace(live_count=lambda: 0), remote=None),
        scope=SimpleNamespace(
            usage=SimpleNamespace(snapshot=lambda: dict(snap), last_prompt_tokens=6800),
            session=Session(tmp_path / "sess.jsonl"),
            model=None,
        ),
        config=SimpleNamespace(mode="default"),
        sidecar=None,
        system_prompt=lambda: "",
        window_tokens=lambda: 32800,
    )
    cfg = SimpleNamespace(context_tokens=32800)
    interrupter = SimpleNamespace(request=None)
    fake_screen = SimpleNamespace(status_reserved_cells=0)

    fs_bar = build_status_line(con, cfg, fake_agent, interrupter, fake_screen, [], [])
    assert fs_bar is not None
    assert "上次 17s" not in fs_bar.plain
    assert "↑6.8k ↓218" in fs_bar.plain
    assert "1 輪" in fs_bar.plain

    plain_bar = build_status_line(con, cfg, fake_agent, interrupter, None, [], [])
    assert plain_bar is not None
    assert "上次 17s" in plain_bar.plain
