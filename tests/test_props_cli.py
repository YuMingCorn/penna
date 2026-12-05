from __future__ import annotations

import asyncio
import contextlib
import io
import sys
from pathlib import PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from prompt_toolkit.layout.screen import _CHAR_CACHE
from prompt_toolkit.utils import get_cwidth
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from penna.cli import commands, launch, render, tui_state
from penna.cli import term, views
from penna.cli.shortcut import ShortcutError, shortcut_command, shortcut_name
from penna.cli.tui_state import AppState, AppStateStore, ToolCard
from penna.runtime import events as ev

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


def make_console(encoding: str = "utf-8", width: int = 100) -> Console:
    stream = type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    return Console(file=stream, width=width)


COLORS = {"green", "yellow", "red"}
RANK = {"green": 0, "yellow": 1, "red": 2}

DISPLAY_TEXT = st.text(
    alphabet=st.one_of(st.characters(blacklist_categories=("Cs", "Cc")),
                       st.sampled_from(list("中文字全形😀🇹🇼é\u0301ｱ… "))),
    max_size=40)
WIDE_TEXT = st.text(alphabet=st.sampled_from(list("ab 中文字全形😀🇹🇼é\u0301…")), max_size=30)


def longest_prefix_fitting(text: str, cells: int) -> str:
    best = ""
    for i in range(len(text) + 1):
        if cell_len(text[:i]) <= cells:
            best = text[:i]
    return best


thresholds = st.one_of(
    st.just((0, 0)),
    st.tuples(st.integers(1, 200_000), st.integers(1, 200_000)).map(lambda p: tuple(sorted(p))))


@props()
@given(window=st.integers(-5, 1_000_000), limits=thresholds,
       tokens=st.lists(st.integers(0, 1_200_000), min_size=2, max_size=12))
def test_context_level_is_a_monotone_step_function_of_tokens(window, limits, tokens):
    clear_at, summarize_at = limits
    levels = [render.context_level(t, window, clear_at, summarize_at) for t in sorted(tokens)]
    if window <= 0:
        assert set(levels) == {"dim"}
        return
    assert set(levels) <= COLORS
    assert [RANK[x] for x in levels] == sorted(RANK[x] for x in levels)
    for t, level in zip(sorted(tokens), levels):
        if clear_at > 0 and summarize_at > 0:
            expected = "red" if t >= summarize_at else "yellow" if t >= clear_at else "green"
        else:
            expected = "red" if t / window >= 0.8 else "yellow" if t / window >= 0.5 else "green"
        assert level == expected


@props()
@given(tokens=st.integers(0, 600_000), window=st.integers(1, 1_000_000), limits=thresholds,
       width=st.integers(60, 200))
def test_status_row_colors_the_context_percent_with_context_level(tokens, window, limits, width):
    clear_at, summarize_at = limits
    console = make_console(width=width)
    line = render.status_line(console, task_bits=None, usage={}, ctx_tokens=tokens, window=window,
                              clear_at=clear_at, summarize_at=summarize_at)
    colors = {span.style for span in line.spans if span.style in COLORS}
    assert colors == {render.context_level(tokens, window, clear_at, summarize_at)}


@props()
@given(tokens=st.integers(0, 600_000), window=st.integers(0, 1_000_000), limits=thresholds,
       bar_width=st.integers(0, 40))
def test_usage_and_status_context_head_uses_the_status_row_level(tokens, window, limits, bar_width):
    clear_at, summarize_at = limits
    head = views._context_head(make_console(), tokens, window, bar_width,
                               SimpleNamespace(clear_at=clear_at, summarize_at=summarize_at))
    colors = {span.style for span in head.spans if span.style in COLORS}
    level = render.context_level(tokens, window, clear_at, summarize_at)
    assert colors == ({level} & COLORS)


@st.composite
def clip_cases(draw):
    text = draw(st.one_of(WIDE_TEXT.filter(lambda s: len(s) >= 2), DISPLAY_TEXT))
    return text, draw(st.integers(1, cell_len(text) + 1))


@props(150)
@given(case=clip_cases(), encoding=st.sampled_from(["utf-8", "ascii"]))
def test_clip_keeps_the_longest_fitting_prefix_then_the_ellipsis_and_is_idempotent(case, encoding):
    text, width = case
    console = make_console(encoding)
    line = Text(text)
    original = line.plain
    render._clip(console, line, width)
    if cell_len(original) <= width:
        assert line.plain == original
        return
    if encoding == "utf-8":
        expected = longest_prefix_fitting(original, width - 1) + "…"
    elif width >= 3:
        expected = longest_prefix_fitting(original, width - 3) + "..."
    else:
        expected = longest_prefix_fitting(original, width)
    assert line.plain == expected
    assert cell_len(line.plain) <= width
    again = Text(line.plain)
    render._clip(console, again, width)
    assert again.plain == line.plain


bit_text = st.text(alphabet=st.sampled_from(list("ab 中文字全形😀é\u0301…")), min_size=1, max_size=40)


@props(120)
@given(width=st.integers(1, 90), subjects=st.lists(bit_text, min_size=0, max_size=3),
       tokens=st.integers(0, 300_000), window=st.integers(0, 300_000),
       mode=st.sampled_from([None, "default", "plan", "acceptEdits"]),
       turns=st.integers(0, 50), last=st.one_of(st.none(), st.floats(0, 500)),
       encoding=st.sampled_from(["utf-8", "ascii"]))
def test_status_row_is_one_row_within_the_console_width(width, subjects, tokens, window, mode, turns, last,
                                                         encoding):
    console = make_console(encoding, width=width)
    tasks = [SimpleNamespace(id=str(i + 1), subject=s, status="in_progress", owner="") for i, s in enumerate(subjects)]
    bits = render.task_status_bits(console, tasks) if tasks else None
    usage = {"prompt_tokens": tokens, "completion_tokens": tokens // 3, "turns": turns, "last_request_s": last}
    line = render.status_line(console, task_bits=bits, usage=usage, ctx_tokens=tokens, window=window, mode=mode)
    assert "\n" not in line.plain
    assert line.cell_len <= width


ENCODINGS = ["utf-8", "ascii", "cp950", "cp437", "latin-1"]


def encodable(ch: str, encoding: str) -> bool:
    try:
        ch.encode(encoding)
        return True
    except UnicodeEncodeError:
        return False


@props()
@given(queries=st.lists(st.tuples(st.sampled_from(ENCODINGS), DISPLAY_TEXT), min_size=1, max_size=8))
def test_safe_matches_a_per_character_oracle_on_every_fresh_console(queries):
    for encoding, text in queries:
        console = make_console(encoding)
        expected = "".join(ch if encodable(ch, encoding) else render._GLYPH_FALLBACK.get(ch, "?") for ch in text)
        assert render.safe(console, text) == expected
        del console


@props()
@given(override=st.sampled_from([None, "", "2", "4", " 2 ", "3", "x", "0", "24"]),
       program=st.sampled_from([None, "", "vscode", "iTerm.app", "VSCode"]),
       platform=st.sampled_from(["win32", "linux", "darwin"]))
def test_flag_cells_follows_the_override_else_windows_vscode_only(override, program, platform):
    env = {}
    if override is not None:
        env["PENNA_FLAG_WIDTH"] = override
    if program is not None:
        env["TERM_PROGRAM"] = program
    got = term.flag_cells(env, platform)
    if (override or "").strip() in ("2", "4"):
        assert got == int((override or "").strip())
    elif platform == "win32" and program == "vscode":
        assert got == 2
    else:
        assert got is None


FLAG = "\U0001F1F9\U0001F1FC"


@props(40)
@given(sequence=st.lists(st.sampled_from([2, 4]), min_size=1, max_size=6), prefix=st.text("abc中", max_size=3))
def test_set_flag_cells_resizes_the_text_width_and_the_screen_char_in_any_switching_order(sequence, prefix):
    original = get_cwidth("\U0001F1F9") * 2
    try:
        for cells in sequence:
            text = prefix + FLAG + prefix
            get_cwidth(text)
            get_cwidth(FLAG)
            _CHAR_CACHE["\U0001F1F9", ""]
            term.set_flag_cells(cells)
            assert get_cwidth(FLAG) == cells
            assert get_cwidth(text) == get_cwidth(prefix) * 2 + cells
            assert _CHAR_CACHE["\U0001F1F9", ""].width == cells // 2
            assert _CHAR_CACHE["\U0001F1FC", ""].width == cells // 2
    finally:
        term.set_flag_cells(original)


def parse_windows_command_line(text: str) -> list[str]:
    args: list[str] = []
    current: list[str] = []
    in_quotes = False
    started = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            run = 0
            while i < len(text) and text[i] == "\\":
                run += 1
                i += 1
            started = True
            if i < len(text) and text[i] == '"':
                current.append("\\" * (run // 2))
                if run % 2:
                    current.append('"')
                    i += 1
            else:
                current.append("\\" * run)
            continue
        if ch == '"':
            in_quotes = not in_quotes
            started = True
        elif ch in " \t" and not in_quotes:
            if started:
                args.append("".join(current))
                current, started = [], False
        else:
            current.append(ch)
            started = True
        i += 1
    if started:
        args.append("".join(current))
    return args


segment = st.text(alphabet=st.sampled_from(list("abcXYZ09 月結共用資料_-.")), min_size=1, max_size=8).filter(
    lambda s: s.strip() and not s.endswith((" ", ".")))
windows_roots = st.one_of(
    st.sampled_from(["C:\\", "D:\\", "Z:\\"]),
    st.tuples(st.sampled_from(["srv", "NAS01"]), st.sampled_from(["share", "共用"])).map(lambda p: f"\\\\{p[0]}\\{p[1]}\\"))
windows_dirs = st.tuples(windows_roots, st.lists(segment, max_size=3)).map(
    lambda p: PureWindowsPath(p[0], *p[1]))
python_paths = st.tuples(st.sampled_from(["C:\\Program Files\\penna", "C:\\py", "D:\\工具\\python"]),
                         st.sampled_from(["python.exe", "penna.exe"])).map(lambda p: p[0] + "\\" + p[1])


@props(100)
@given(workdir=windows_dirs, python=python_paths, frozen=st.booleans())
def test_shortcut_command_line_parses_back_to_the_launcher_and_the_folder(workdir, python, frozen):
    with mock.patch.object(sys, "frozen", frozen, create=True):
        _, arguments = shortcut_command(workdir, python=python)
    assert arguments.startswith('/c "') and arguments.endswith(' || pause"')
    inner = arguments[len('/c "'):-len(' || pause"')]
    folder = str(workdir)
    folder = folder + "." if folder.endswith("\\") else folder
    expected = [python] + ([] if frozen else ["-m", "penna"]) + ["web", "--workdir", folder]
    assert parse_windows_command_line(inner) == expected


@props()
@given(workdir=windows_dirs, python=python_paths, percent=st.sampled_from(["workdir", "python", None]))
def test_shortcut_command_refuses_exactly_the_paths_that_cmd_would_expand(workdir, python, percent):
    if percent == "workdir":
        workdir = type(workdir)(str(workdir) + "%x")
    if percent == "python":
        python = python + "%x"
    if percent is None:
        shortcut_command(workdir, python=python)
    else:
        with pytest.raises(ShortcutError):
            shortcut_command(workdir, python=python)


folder_names = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters="/\x00"),
                       min_size=0, max_size=12)


@props()
@given(parent=folder_names, name=folder_names, with_parent=st.booleans())
def test_shortcut_names_are_valid_windows_file_names(parent, name, with_parent):
    workdir = PurePosixPath("/") / parent / name if parent else PurePosixPath("/") / name
    label = shortcut_name(workdir, with_parent)
    assert label.startswith("penna（") and label.endswith("）.lnk")
    assert not (set(label[len("penna（"):-len("）.lnk")]) & set('\\/:*?"<>|'))
    assert len(label) > len("penna（）.lnk")


card_ids = st.sampled_from([f"c{i}" for i in range(9)])
card_ops = st.lists(st.one_of(
    st.tuples(st.just("put"), card_ids, st.integers(0, 9)),
    st.tuples(st.just("toggle"), card_ids, st.just(0))), max_size=40)


@props()
@given(ops=card_ops, cap=st.integers(1, 6))
def test_put_card_matches_an_ordered_list_model_bounded_by_the_cap(ops, cap):
    with mock.patch.object(tui_state, "MAX_CARDS", cap):
        state = AppState()
        model: list[tuple[str, int]] = []
        expanded: set[str] = set()
        for op, card_id, payload in ops:
            if op == "put":
                state = tui_state.put_card(ToolCard(card_id, "Read", "lead", str(payload)))(state)
                at = next((i for i in range(len(model) - 1, -1, -1) if model[i][0] == card_id), None)
                if at is not None:
                    model[at] = (card_id, payload)
                else:
                    model = (model + [(card_id, payload)])[-cap:]
                    expanded &= {c for c, _ in model}
            else:
                state = tui_state.toggle_expanded(card_id)(state)
                expanded ^= {card_id}
            assert [(c.id, int(c.args_summary)) for c in state.cards] == model
            assert set(state.expanded) == expanded
            assert len(state.cards) <= cap
            assert len({c.id for c in state.cards}) == len(state.cards)


store_updates = st.lists(st.sampled_from(["put_a", "put_b", "toggle_a", "idle", "cancel", "seen", "unseen"]), max_size=30)


def update_fn(name: str):
    return {
        "put_a": tui_state.put_card(ToolCard("a", "Read", "lead", "x")),
        "put_b": tui_state.put_card(ToolCard("b", "Bash", "lead", "y", state="running")),
        "toggle_a": tui_state.toggle_expanded("a"),
        "idle": tui_state.idle,
        "cancel": tui_state.cancel_running,
        "seen": tui_state.unseen(True),
        "unseen": tui_state.unseen(False),
    }[name]


@props()
@given(names=store_updates)
def test_store_notifies_exactly_once_per_real_change_and_keeps_cards_through_idle(names):
    store = AppStateStore()
    calls: list[int] = []
    store.listen(lambda: calls.append(1))
    reference = AppState()
    expected_changes = 0
    for name in names:
        fn = update_fn(name)
        after = fn(reference)
        expected_changes += after != reference
        before_cards = store.get().cards
        reference = after
        store.update(fn)
        assert store.get() == reference
        if name == "idle":
            assert store.get().cards == before_cards
    assert len(calls) == expected_changes
    assert not any(isinstance(c, ToolCard) and c.state == "running"
                   for c in tui_state.cancel_running(store.get()).cards)


def event_builders():
    return [
        lambda n: ev.ThinkingDelta(text="t"),
        lambda n: ev.TextDelta(text="x"),
        lambda n: ev.TextDelta(text="line\n"),
        lambda n: ev.ToolCall(id=f"id{n}", name="Read", args={}),
        lambda n: ev.ToolResult(tool_call_id=f"id{n - 1}", name="Read", content="ok"),
        lambda n: ev.TurnStart(turn=n),
        lambda n: ev.TurnEnd(turn=n, stop_reason="end_turn"),
        lambda n: ev.Notice(text="note"),
        lambda n: ev.Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    ]


requests = st.lists(st.tuples(st.booleans(), st.lists(st.integers(0, 8), max_size=12),
                              st.sampled_from(["done", "end"])), min_size=1, max_size=4)


@props(60)
@given(plan=requests, card_mode=st.booleans())
def test_request_clock_stays_fixed_through_every_label_change_until_the_request_ends(plan, card_mode):
    ticks = iter(range(1000, 100000))
    with mock.patch.object(render.time, "monotonic", lambda: float(next(ticks))):
        renderer = render.Renderer(Console(file=io.StringIO(), width=80, highlight=False))
        if card_mode:
            renderer.card_sink = lambda card_id, text: None
        builders = event_builders()
        n = 0
        for begin, picks, finish in plan:
            started = None
            if begin:
                renderer.begin_request()
                started = renderer.ui_store.get().request_started
                assert started is not None
            for pick in picks:
                n += 1
                before = renderer.ui_store.get().request_started
                renderer.handle(builders[pick](n))
                after = renderer.ui_store.get().request_started
                assert after == before or before is None
                if started is not None:
                    assert after == started
                else:
                    started = after
            if finish == "done":
                renderer.handle(ev.Done(final_text="", stop_reason="end_turn", turns=1))
            else:
                renderer.end_request()
            state = renderer.ui_store.get()
            assert state.request_started is None and state.activity is None and state.tools == ()


bar_text = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc")), min_size=1, max_size=20).filter(str.strip)


@props()
@given(bar=bar_text, sink=st.sampled_from([None, True, False]), streamed=st.sampled_from(["", "abc", "abc\n"]))
def test_status_bar_goes_to_the_sink_or_the_output_exactly_once(bar, sink, streamed):
    console = Console(file=io.StringIO(), width=200, highlight=False, soft_wrap=True)
    renderer = render.Renderer(console, status_fn=lambda: Text(bar))
    seen: list[str] = []
    if sink is not None:
        renderer.status_sink = lambda b: seen.append(b.plain) or sink
    if streamed:
        renderer.handle(ev.TextDelta(text=streamed))
    renderer.print_status(inline=False)
    written = console.file.getvalue()
    delivered_to_sink = sink is True
    assert (seen.count(bar) == 1) == (sink is not None)
    assert (bar in written.replace(streamed, "", 1)) == (not delivered_to_sink)
    if delivered_to_sink:
        assert written == streamed


async def reprobe_output(expect, healthy, pending, tokens, warning):
    console = make_console(width=200)
    info = SimpleNamespace(healthy=healthy, window_pending=pending, error="down")
    model = SimpleNamespace(base_url="http://127.0.0.1:1/v1",
                            window=SimpleNamespace(tokens=tokens, label="engine", warning=warning),
                            refresh_probe=None)

    async def refresh():
        return info

    model.refresh_probe = refresh
    await commands._reprobe_node(SimpleNamespace(console=console), model, expect=expect)
    return console.file.getvalue()


@props(60)
@given(expect=st.sampled_from([0, 1024, 32768, 65536]), healthy=st.booleans(), pending=st.booleans(),
       tokens=st.integers(1, 2_000_000), warning=st.sampled_from(["", "set OLLAMA_CONTEXT_LENGTH=131072"]))
def test_model_ctx_never_prints_the_trained_maximum_hint_before_the_new_model_loads(expect, healthy, pending,
                                                                                    tokens, warning):
    shown = asyncio.run(reprobe_output(expect, healthy, pending, tokens, warning))
    waiting_for_load = bool(expect) and healthy and pending
    if waiting_for_load:
        assert f"預期 {expect:,} tokens" in shown
        assert "OLLAMA_CONTEXT_LENGTH" not in shown and "上下文視窗" not in shown
    else:
        assert f"上下文視窗 {tokens:,} tokens" in shown
        assert ("OLLAMA_CONTEXT_LENGTH" in shown) == bool(warning)
        assert ("無法探測" in shown) == (not healthy and not warning)


PRE_SCREEN_STAGES = ["parse_args", "setup_windows_console", "wants_fullscreen", "ensure_workspace_trust",
                     "load_startup_env"]


def interrupted(*args, **kwargs):
    raise KeyboardInterrupt


@props(40)
@given(stage=st.sampled_from(PRE_SCREEN_STAGES))
def test_ctrl_c_at_any_stage_before_the_screen_opens_exits_with_130(stage):
    from penna.cli import bootstrap

    boot = bootstrap.BootstrapState.start()
    fake_args = SimpleNamespace(subcommand="", init=False, shortcut=False, trust=True, workdir=None, prompt=None,
                                web=False, tui=True)
    patches = {
        "parse_args": mock.patch("penna.cli.parse_args", lambda argv=None: fake_args),
        "setup_windows_console": mock.patch.object(launch, "setup_windows_console", lambda: None),
        "wants_fullscreen": mock.patch.object(launch, "wants_fullscreen", lambda a: True),
        "ensure_workspace_trust": mock.patch.object(
            launch, "ensure_workspace_trust", lambda *a, **k: SimpleNamespace(restricted=False)),
        "load_startup_env": mock.patch.object(
            launch, "load_startup_env", lambda restricted: SimpleNamespace(names=[], project_names=set())),
    }
    patches[stage] = (mock.patch("penna.cli.parse_args", interrupted) if stage == "parse_args"
                      else mock.patch.object(launch, stage, interrupted))
    with contextlib.ExitStack() as stack:
        for patch in patches.values():
            stack.enter_context(patch)
        stack.enter_context(mock.patch.object(launch, "open_screen",
                                              lambda *a, **k: pytest.fail("screen opened before the interrupt")))
        try:
            launch.main([], boot=boot)
        except SystemExit as stopped:
            code = stopped.code
        except KeyboardInterrupt:
            pytest.fail("the interrupt escaped as a traceback")
        else:
            pytest.fail("launch.main returned without exiting")
    assert code == 130


STREAM_ENCODINGS = ["utf-8", "cp950", "cp437", "cp1252", "ascii", "latin-1", "cp932", "gbk"]


@pytest.mark.skipif(sys.platform != "win32", reason="the UTF-8 switch for help output is the win32 branch of main")
@props(40)
@given(encoding=st.sampled_from(STREAM_ENCODINGS), flag=st.sampled_from(["--help", "-h"]))
def test_help_text_is_valid_utf8_whatever_encoding_the_output_pipe_has(encoding, flag):
    from penna import cli

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", write_through=True)
    with mock.patch.object(sys, "stdout", stream):
        with pytest.raises(SystemExit) as stopped:
            cli.main([flag])
    stream.flush()
    assert stopped.value.code == 0
    text = raw.getvalue().decode("utf-8")
    assert "全螢幕介面" in text and "--workdir" in text


clean_names = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters="/\x00"),
                      min_size=1, max_size=10)


def shortcut_label_part(text: str) -> str:
    return "".join("_" if ch in '\\/:*?"<>|' else ch for ch in text).strip()


@props(200)
@given(leaf=clean_names, first=clean_names, second=clean_names)
def test_same_named_folders_in_different_parents_get_different_shortcut_names(leaf, first, second):
    one = shortcut_name(PurePosixPath("/") / first / leaf, True)
    two = shortcut_name(PurePosixPath("/") / second / leaf, True)
    if shortcut_label_part(first) != shortcut_label_part(second):
        assert one != two
    assert shortcut_name(PurePosixPath("/") / first / leaf) == shortcut_name(PurePosixPath("/") / second / leaf)


ANSI_LEVEL = {"green": "\x1b[32m", "yellow": "\x1b[33m", "red": "\x1b[31m"}


@props(150)
@given(window=st.integers(1000, 1_000_000), fraction=st.floats(0.1, 1.0), limits=thresholds)
def test_request_summary_bar_uses_the_same_water_level_as_the_status_row(window, fraction, limits):
    clear_at, summarize_at = limits
    tokens = int(window * fraction)
    console = Console(file=io.StringIO(), width=200, force_terminal=True, color_system="truecolor", legacy_windows=False,
                      highlight=False)
    renderer = render.Renderer(console, window=window, context_fn=lambda: tokens,
                               thresholds_fn=lambda: (clear_at, summarize_at) if clear_at else None)
    renderer.handle(ev.Done(final_text="", stop_reason="end_turn", turns=1))
    shown = console.file.getvalue()
    level = render.context_level(tokens, window, clear_at, summarize_at)
    assert f"{ANSI_LEVEL[level]}█" in shown
    assert not any(f"{code}█" in shown for name, code in ANSI_LEVEL.items() if name != level)


answer_text = st.text(alphabet=st.sampled_from(list("ab 中")), max_size=6)
user_answers = st.lists(st.builds(
    lambda header, selected, text, skipped: ev.QuestionAnswer(
        header=header, question="q", selected=[] if skipped else selected, text=None if skipped else text,
        skipped=skipped),
    st.sampled_from(["年度", "格式"]), st.lists(answer_text, max_size=2), st.one_of(st.none(), answer_text),
    st.booleans()), min_size=1, max_size=4)


@props(50)
@given(answers=user_answers, agent=st.sampled_from(["lead", "sub1"]))
def test_the_terminal_asker_hands_back_the_answers_and_prints_none_of_them(answers, agent):
    from penna.cli import app

    asked: list = []

    class Router:
        async def ask_questions(self, questions, who):
            asked.append(who)
            return answers

    async def run() -> list:
        console = Console(file=io.StringIO(), width=100)
        renderer = SimpleNamespace(end_stream=lambda: None)
        ask = app.make_user_asker(console, renderer, Router(), asyncio.Lock())
        question = ev.UserQuestion(tool_call_id="t", questions=[ev.Question(header="h", question="q")], agent=agent)
        got = await ask(question)
        assert console.file.getvalue() == ""
        return got

    assert asyncio.run(run()) == answers
    assert asked == ["penna" if agent == "lead" else agent]
