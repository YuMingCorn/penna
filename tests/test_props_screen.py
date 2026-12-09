from __future__ import annotations

import asyncio
import re
import tempfile
from dataclasses import replace
from pathlib import Path

from hypothesis import HealthCheck, given, settings, strategies as st
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from penna.cli.history import PennaHistory
from penna.cli.screen import FullScreen, cut_cells, fmt_elapsed, waiting_rows, wrap_fragments
from penna.cli.tui_state import Activity

from .helpers.screen import Harness, until

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 100):
    return settings(max_examples=examples, **PROFILE)


GLYPHS = list("ab c中文字全形😀🇹🇼🇺🇸é́…ｱ")
STYLES = ["", "bold", "fg:#ff0000"]
fragments = st.lists(st.tuples(st.sampled_from(STYLES), st.text(alphabet=st.sampled_from(GLYPHS), max_size=12)),
                     max_size=5)


def cells(text: str) -> int:
    return sum(get_cwidth(ch) for ch in text)


@props(250)
@given(frags=fragments, width=st.integers(1, 12))
def test_wrap_fragments_keeps_every_cell_and_style_fits_the_width_and_packs_greedily(frags, width):
    rows = wrap_fragments(frags, width)
    expected = [(style, ch) for style, text in frags for ch in text]
    got = [[(style, ch) for style, text in row for ch in text] for row in rows]
    assert [pair for row in got for pair in row] == expected
    assert len(rows) >= 1
    for row in got:
        used = sum(get_cwidth(ch) for _, ch in row)
        assert used <= width or sum(1 for _, ch in row if get_cwidth(ch) > 0) == 1
    for row, following in zip(got, got[1:]):
        assert following
        assert sum(get_cwidth(ch) for _, ch in row) + get_cwidth(following[0][1]) > width


CONTROL = "\x00\x07\x1b\x7f\x85"
preview_text = st.text(alphabet=st.sampled_from(GLYPHS + list("\r\n\t") + list(CONTROL)), max_size=30)


def sanitized(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if text.startswith("\r\n", i):
            out.append("⏎")
            i += 2
            continue
        out.append("⏎" if ch == "\n" else " " if ch < " " or "\x7f" <= ch <= "\x9f" else ch)
        i += 1
    return "".join(out)


@props(250)
@given(lines=st.lists(preview_text, max_size=4), commands=st.lists(preview_text.map(lambda t: "/" + t), max_size=3),
       width=st.integers(2, 40))
def test_waiting_preview_rows_fit_the_width_and_only_a_cut_row_ends_with_the_ellipsis(lines, commands, width):
    rows = waiting_rows(lines, commands, width)
    items = [("待送", t) for t in lines] + [("待執行", t) for t in commands]
    assert len(rows) == min(len(items), 2) + (1 if len(items) > 2 else 0)
    for row, (label, text) in zip(rows, items[:2]):
        shown = "".join(t for _, t in row)
        full = f"↳ {label}：{sanitized(text)}"
        assert cells(shown) <= width
        if shown == full:
            continue
        assert shown.endswith("…") and full.startswith(shown[:-1])
    if len(items) > 2:
        assert "".join(t for _, t in rows[-1]) == f"↳ +{len(items) - 2} 則待送"


@props(250)
@given(text=st.text(alphabet=st.sampled_from(GLYPHS), max_size=30), room=st.integers(0, 20))
def test_cut_cells_fits_the_room_keeps_a_prefix_and_is_idempotent(text, room):
    cut = cut_cells(text, room)
    assert cells(cut) <= max(room, 0)
    if cells(text) <= room:
        assert cut == text
    elif room >= 1:
        assert cut.endswith("…") and text.startswith(cut[:-1])
    assert cut_cells(cut, room) == cut


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


activity_labels = st.text(alphabet=st.sampled_from(GLYPHS + list("-:")), min_size=1, max_size=40)


def test_activity_row_stays_one_row_and_shows_the_request_time_whatever_the_label():
    clock = FakeClock()
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=Path.cwd(), input=inp, output=DummyOutput(), clock=clock)

        @props(250)
        @given(first=activity_labels, second=activity_labels, width=st.integers(2, 80),
               elapsed=st.floats(0, 3600, allow_nan=False))
        def check(first, second, width, elapsed):
            screen.transcript.resize(width, 24)
            started = clock() - elapsed
            shown = []
            for label in (first, second):
                screen.ui.store.update(lambda s: replace(s, activity=Activity(label), request_started=started))
                text = "".join(t for _, t in screen._activity_fragments())
                assert "\n" not in text
                assert cells(text) <= width
                shown.append(text)
            # 畫面算的是 now - request_started。浮點數相減不一定剛好還原 elapsed（0.95 會變成 0.9500000000000455），
            # 所以預期值用同一個算式
            times = [re.findall(r"\(((?:\d+h)?(?:\d+m)?\d+(?:\.\d)?s)", text) for text in shown]
            assert all(t in ([], [fmt_elapsed(clock() - started)]) for t in times)

        check()


search_lines = st.lists(st.text(alphabet=st.sampled_from(list("abcdefgxyz中文 ")), min_size=2, max_size=8).filter(
    lambda s: s.strip() and s.strip() == s and not s.endswith("\\")), min_size=1, max_size=3, unique=True)


async def search_after_submitting(typed: list[str]) -> str:
    with tempfile.TemporaryDirectory() as folder:
        history = PennaHistory(Path(folder) / "input_history.jsonl")
        async with Harness(Path(folder), history=history) as h:
            h.screen.is_idle = lambda: True
            h.keys("   \r")
            for count, line in enumerate(typed, 1):
                h.keys(line + "\r")
                await until(lambda: h.router.prompts.qsize() == count)
            assert h.router.prompts.qsize() == len(typed)
            h.keys("\x12" + typed[-1] + "\r")
            await until(lambda: h.screen.input_area.text == typed[-1] and not h.screen.app.layout.is_searching)
            return h.screen.input_area.text


queued_lines = st.lists(st.text(alphabet=st.sampled_from(list("abcxyz中文")), min_size=1, max_size=6), min_size=1,
                        max_size=3, unique=True)
UP = "\x1b[A"


async def up_with_queued_lines(queued: list[str], draft: str) -> tuple[str, int, list[str]]:
    with tempfile.TemporaryDirectory() as folder:
        async with Harness(Path(folder)) as h:
            h.screen.is_idle = lambda: False
            for count, line in enumerate(queued, 1):
                h.keys(line + "\r")
                await until(lambda: h.router.prompts.qsize() == count)
            if draft:
                h.keys(draft)
                await until(lambda: h.screen.input_area.text == draft)
            h.keys(UP)
            if draft:
                await asyncio.sleep(0.15)
            else:
                await until(lambda: h.screen.input_area.text == queued[-1])
            return h.screen.input_area.text, h.router.prompts.qsize(), [
                str(await h.router.next_prompt()) for _ in range(h.router.prompts.qsize())]


@props(5)
@given(queued=queued_lines, draft=st.sampled_from(["", "", "草稿", "x y"]))
def test_up_takes_back_the_newest_waiting_line_only_when_the_input_is_empty(queued, draft):
    text, size, left = asyncio.run(up_with_queued_lines(queued, draft))
    if draft:
        assert size == len(queued) and left == queued
    else:
        assert text == queued[-1] and size == len(queued) - 1 and left == queued[:-1]


@props(4)
@given(typed=search_lines)
def test_a_line_just_submitted_is_found_by_the_search_for_its_own_text(typed):
    assert asyncio.run(search_after_submitting(typed)) == typed[-1]
