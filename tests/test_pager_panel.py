"""Unit and Hypothesis property tests for PagerPanel (§7.4)."""
from __future__ import annotations

import re

from hypothesis import given, settings, strategies as st
from prompt_toolkit.utils import get_cwidth
import pytest

from penna.cli.pager import (
    Fragments,
    HINT,
    PagerPanel,
    clip_text,
    sanitize_fragment_text,
    style_transcript_line,
    wrap_styled_fragments,
)
from penna.cli.panel import split_lines
from penna.cli.render import tool_style
from penna.cli.theme import THEMES, current_theme, set_theme


@pytest.fixture(autouse=True)
def _restore_theme():
    saved = current_theme().name
    try:
        yield
    finally:
        set_theme(saved)


def _row_plain(row: Fragments) -> str:
    return "".join(text for _, text in row)


def _rendered_rows(panel: PagerPanel, width: int, height: int) -> list[Fragments]:
    return split_lines(panel.render(width, height))


# ---- 1. Header & Footer clipping on 80-col and 30-col terminals ----


@pytest.mark.parametrize("width", [80, 30])
def test_header_and_footer_never_exceed_width_even_with_scroll_remaining(width: int):
    long_title = "子代理逐字稿-超長標題名稱測試-agent-researcher-0123456789"
    long_status = "running · 執行 Bash(pytest -q tests/test_pager_panel.py --maxfail=1)"
    lines = [f"第 {i} 行內容：中文與 ASCII 混合輸出" for i in range(150)]
    panel = PagerPanel(long_title, lambda: lines, lambda: long_status)
    panel.top = 0  # triggers "還有 N 行在下面" footer (historically 94 cells!)

    height = 12
    rows = _rendered_rows(panel, width, height)

    assert len(rows) == height
    for idx, row in enumerate(rows):
        plain = _row_plain(row)
        assert get_cwidth(plain) <= width, f"row {idx} overflowed {width}: {get_cwidth(plain)} ({plain!r})"

    # At 80 cols with remaining lines, footer keeps full HINT + compact remaining count without clipping keybindings
    footer_plain = _row_plain(rows[-1])
    if width == 80:
        assert "Esc/q 返回" in footer_plain
        assert "還有" in footer_plain
    else:
        assert footer_plain.endswith("…")


def test_clip_text_respects_cjk_boundaries_and_small_widths():
    assert clip_text("hello", 10) == "hello"
    assert clip_text("hello world", 5) == "hell…"
    assert get_cwidth(clip_text("中文測試字串", 5)) <= 5
    assert clip_text("中文測試字串", 5) == "中文…"
    assert clip_text("中文測試字串", 4) == "中…"
    assert clip_text("中文測試字串", 2) == "…"
    assert clip_text("中文測試字串", 1) == "…"
    assert clip_text("中文測試字串", 0) == ""
    # Combining mark stays attached to its base character before ellipsis
    clipped = clip_text("ae\u0301bcdef", 3)
    assert clipped == "ae\u0301…"
    assert get_cwidth(clipped) == 3


# ---- 2. Styled CJK wrapping at col 79 preserving style ----


def test_cjk_boundary_at_col_79_pushes_full_char_and_preserves_style():
    style = "bold fg:#38bdf8"
    frags: Fragments = [(style, "a" * 79 + "中" + "尾")]
    wrapped = wrap_styled_fragments(frags, 80)

    assert len(wrapped) == 2
    assert wrapped[0] == [(style, "a" * 79)]
    assert wrapped[1] == [(style, "中尾")]
    assert get_cwidth(_row_plain(wrapped[0])) == 79
    assert get_cwidth(_row_plain(wrapped[1])) == 4


def test_cjk_boundary_across_multiple_styled_spans_in_pager_render():
    prefix_style = "fg:#7dd3fc"
    tail_style = "bold fg:#f472b6"
    styled_line: Fragments = [(prefix_style, "x" * 78), (tail_style, "y中z")]
    panel = PagerPanel("styled", lambda: [styled_line])
    rows = _rendered_rows(panel, 80, 8)

    body_row0 = rows[2]
    body_row1 = rows[3]
    assert body_row0 == [(prefix_style, "x" * 78), (tail_style, "y")]
    assert body_row1 == [(tail_style, "中z")]
    assert get_cwidth(_row_plain(body_row0)) == 79
    assert get_cwidth(_row_plain(body_row1)) == 3


# ---- 3. ANSI, CR, tab, control chars, and combining-mark sanitization ----


def test_sanitize_fragment_text_strips_ansi_cr_controls_and_expands_tabs():
    raw = (
        "\x1b[1;31mRED\x1b[0m\t"
        "\x1b]8;;https://example.com\x07link\x1b]8;;\x07\r\n"
        "\x1b]0;win-title\x1b\\ok\x00\x07\x08\x7f\x9b!"
    )
    cleaned = sanitize_fragment_text(raw)
    assert cleaned == "RED    link\nok!"
    assert "\x1b" not in cleaned
    assert "\r" not in cleaned
    assert "\t" not in cleaned
    assert sanitize_fragment_text("a\tb", tab_width=2) == "a  b"


def test_combining_marks_stay_attached_at_wrap_boundary():
    # 'a'..'e' fills 5 cells; '\u0301' (width 0) must stay on row 0 attached to 'e'
    wrapped = wrap_styled_fragments([("bold", "abcde\u0301f")], 5)
    assert wrapped == [[("bold", "abcde\u0301")], [("bold", "f")]]
    assert get_cwidth(_row_plain(wrapped[0])) == 5

    # Across a style span boundary right at column 5
    wrapped_cross = wrap_styled_fragments([("fg:#38bdf8", "abcde"), ("fg:#ef4444", "\u0301g")], 5)
    assert wrapped_cross == [
        [("fg:#38bdf8", "abcde"), ("fg:#ef4444", "\u0301")],
        [("fg:#ef4444", "g")],
    ]

    # Combining mark after a 2-cell CJK char that wrapped onto the new row
    wrapped_cjk = wrap_styled_fragments([("bold", "a" * 79 + "中\u0308b")], 80)
    assert wrapped_cjk == [[("bold", "a" * 79)], [("bold", "中\u0308b")]]


# ---- 4. MAIN theme alignment & style_transcript_line semantics ----


def test_pager_follows_current_theme_for_chrome_and_transcript_semantics():
    set_theme("sunset")
    sunset = THEMES["sunset"]
    lines = [
        "● Read(src/penna/cli/pager.py)",
        "  ⎿ 120 lines",
        "  ⎿ ✗ Permission denied",
        "✓ 驗證通過",
        "✗ 發生錯誤",
        "● 一般狀態訊息",
        "■ 結束（done）：已完成",
        "plain log line",
    ]
    panel = PagerPanel("worker-1", lambda: lines, lambda: "running")
    panel.top = 0
    rows = _rendered_rows(panel, 100, 14)

    # Header title uses theme.accent; status uses theme.muted; divider uses theme.rule; footer uses theme.muted
    assert rows[0][0][0] == f"bold fg:{sunset.accent}"
    assert any(style == f"fg:{sunset.muted}" and "running" in text for style, text in rows[0])
    assert rows[1] == [(f"fg:{sunset.rule}", "─" * 100)]
    assert any(style == f"fg:{sunset.muted}" and HINT in text for style, text in rows[-1])

    # Tool line matches MAIN tool_style("Read")
    dot_hex, name_rich = tool_style("Read")
    read_frags = style_transcript_line("● Read(src/penna/cli/pager.py)")
    assert _row_plain(read_frags) == "● Read(src/penna/cli/pager.py)"
    assert read_frags[0] == (f"fg:{dot_hex}", "● ")
    assert read_frags[1][1] == "Read"
    assert name_rich.split()[-1] in read_frags[1][0]
    assert "bold" in read_frags[1][0]

    # Output branch uses theme.muted; error branch uses error red
    ok_branch = style_transcript_line("  ⎿ 120 lines")
    assert all(style == f"fg:{sunset.muted}" for style, _ in ok_branch)
    err_branch = style_transcript_line("  ⎿ ✗ Permission denied")
    assert err_branch[0] == (f"fg:{sunset.muted}", "  ⎿ ")
    assert err_branch[1] == ("fg:#ef4444", "✗ Permission denied")

    # Status prefixes ✓ / ✗ / ● / ■
    assert style_transcript_line("✓ 驗證通過")[0] == ("fg:#22c55e", "✓")
    assert style_transcript_line("✗ 發生錯誤")[0] == ("bold fg:#ef4444", "✗")
    assert style_transcript_line("● 一般狀態訊息")[0] == (f"bold fg:{sunset.accent}", "●")
    assert style_transcript_line("■ 結束（done）：已完成")[0] == (f"bold fg:{sunset.accent}", "■")
    assert style_transcript_line("plain log line") == [("", "plain log line")]

    # Switching theme updates header/divider dynamically
    set_theme("forest")
    forest = THEMES["forest"]
    rows_forest = _rendered_rows(panel, 100, 14)
    assert rows_forest[0][0][0] == f"bold fg:{forest.accent}"
    assert rows_forest[1] == [(f"fg:{forest.rule}", "─" * 100)]


def test_pre_styled_fragments_are_preserved_without_re_styling():
    custom: Fragments = [("bold fg:#123456", "● Read(keep-my-style)")]
    panel = PagerPanel("custom", lambda: [custom])
    rows = _rendered_rows(panel, 80, 6)
    assert rows[2] == custom


# ---- 5. Navigation & close controls ----


def test_navigation_keys_and_close_bindings():
    lines = [f"row-{i:02d}" for i in range(40)]
    panel = PagerPanel("nav", lambda: lines)

    # Initial render at height=10 -> body_h=7, page=6, top=None (tail=33)
    rows = _rendered_rows(panel, 80, 10)
    assert _row_plain(rows[2]) == "row-33"
    assert _row_plain(rows[8]) == "row-39"

    # g -> top (0)
    panel.insert("g")
    assert panel.top == 0
    assert _row_plain(_rendered_rows(panel, 80, 10)[2]) == "row-00"

    # j -> down 1
    panel.insert("j")
    assert panel.top == 1
    assert _row_plain(_rendered_rows(panel, 80, 10)[2]) == "row-01"

    # k -> up 1
    panel.insert("k")
    assert panel.top == 0

    # Space -> page down (+6)
    panel.insert(" ")
    assert panel.top == 6
    assert _row_plain(_rendered_rows(panel, 80, 10)[2]) == "row-06"

    # pagedown -> +6 (12), pageup -> -6 (6)
    panel.handle("pagedown")
    assert panel.top == 12
    panel.handle("pageup")
    assert panel.top == 6

    # G -> tail-follow (None)
    panel.insert("G")
    assert panel.top is None
    assert _row_plain(_rendered_rows(panel, 80, 10)[2]) == "row-33"

    # Pasted text must not trigger close or navigation
    panel.insert("q", pasted=True)
    assert not panel.closed

    # q closes; Esc / Ctrl+C / Ctrl+D close
    panel.insert("q")
    assert panel.closed

    for close_key in ("escape", "c-c", "c-d"):
        p = PagerPanel("close", lambda: lines)
        p.handle(close_key)
        assert p.closed


# ---- 6. Live tail-follow vs pinned top anchor stability ----


def test_live_tail_follow_and_pinned_top_anchor_stability_on_append():
    buf = [f"msg-{i:03d}" for i in range(20)]
    panel = PagerPanel("live-agent", lambda: buf)
    assert panel.live is True

    # Tail-follow when top is None: height=8 -> body_h=5 -> shows msg-015..msg-019
    rows = _rendered_rows(panel, 80, 8)
    assert _row_plain(rows[2]) == "msg-015"
    assert _row_plain(rows[6]) == "msg-019"

    # Append 5 lines -> tail-follow automatically advances to msg-020..msg-024
    buf.extend(f"msg-{i:03d}" for i in range(20, 25))
    rows = _rendered_rows(panel, 80, 8)
    assert _row_plain(rows[2]) == "msg-020"
    assert _row_plain(rows[6]) == "msg-024"

    # User scrolls up twice -> pinned at msg-018
    panel.insert("k")
    panel.insert("k")
    assert panel.top == 18
    rows_pinned = _rendered_rows(panel, 80, 8)
    assert _row_plain(rows_pinned[2]) == "msg-018"

    # Append 30 more lines while pinned -> top visual row stays anchored at msg-018!
    buf.extend(f"msg-{i:03d}" for i in range(25, 55))
    rows_after = _rendered_rows(panel, 80, 8)
    assert panel.top == 18
    assert _row_plain(rows_after[2]) == "msg-018"
    assert _row_plain(rows_after[6]) == "msg-022"
    assert "還有 32 行" in _row_plain(rows_after[-1])

    # Pressing G re-engages tail-follow
    panel.insert("G")
    assert panel.top is None
    buf.append("msg-055")
    rows_tail = _rendered_rows(panel, 80, 8)
    assert _row_plain(rows_tail[6]) == "msg-055"


# ---- 7. Static wrap caching when live is False ----


def test_static_wrap_caching_skips_rewrap_on_scroll_and_invalidates_on_resize_or_theme():
    calls = 0
    data = [f"● Read(file_{i}.py) " + ("中" * 30) for i in range(50)]

    def lines_fn() -> list[str]:
        nonlocal calls
        calls += 1
        return data

    panel = PagerPanel("static.log", lines_fn)
    panel.live = False
    panel.top = 0

    first = _rendered_rows(panel, 80, 12)
    assert calls == 1

    # Scrolling repeatedly at the same width reuses cached wrapped rows
    for action in ("j", "j", " ", "k", "G", "g"):
        panel.insert(action)
        _rendered_rows(panel, 80, 12)
    assert calls == 1

    # Resizing invalidates cache and re-wraps for the new width
    narrow = _rendered_rows(panel, 50, 12)
    assert calls == 2
    assert all(get_cwidth(_row_plain(r)) <= 50 for r in narrow)

    # Scrolling at the new width hits cache again
    panel.insert("j")
    _rendered_rows(panel, 50, 12)
    assert calls == 2

    # Switching theme invalidates cache so theme-styled lines refresh
    set_theme("sakura")
    sakura_rows = _rendered_rows(panel, 50, 12)
    assert calls == 3
    assert sakura_rows[0][0][0] == f"bold fg:{THEMES['sakura'].accent}"
    assert first[0][0][0] != sakura_rows[0][0][0]


# ---- 8. Hypothesis property tests ----


_ASCII_CH = st.characters(min_codepoint=0x20, max_codepoint=0x7E)
_CJK_CH = st.sampled_from(list("中文測試繁體全形折行寬度驗證代理逐字稿"))
_EMOJI_CH = st.sampled_from(["😀", "🚀", "🧪", "✓", "✗", "●", "⎿"])
_COMBINING_CH = st.sampled_from(["\u0301", "\u0308", "\u0302"])
_ANSI_NOISE = st.sampled_from([
    "\x1b[31m",
    "\x1b[1;38;2;12;34;56m",
    "\x1b[0m",
    "\x1b]8;;https://example.com\x07",
    "\x1b]8;;\x07",
    "\x1b]0;title\x1b\\",
    "\r",
    "\x00",
    "\x07",
])
_STYLE = st.sampled_from(["", "bold", "fg:#38bdf8", "bold fg:#f472b6", "fg:#94a3b8"])

# Build a visible atom: either a base char optionally followed by a combining mark, or tab/newline/ANSI noise
_BASE_CLUSTER = st.builds(
    lambda base, comb: base + comb,
    st.one_of(_ASCII_CH, _CJK_CH, _EMOJI_CH),
    st.one_of(st.just(""), _COMBINING_CH),
)
_FRAGMENT_TEXT = st.lists(
    st.one_of(_BASE_CLUSTER, st.just("\t"), _ANSI_NOISE),
    min_size=0,
    max_size=24,
).map("".join)
_STYLED_FRAGMENTS = st.lists(st.tuples(_STYLE, _FRAGMENT_TEXT), min_size=0, max_size=8)

_CTRL_CHECK_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


@settings(max_examples=80, deadline=None)
@given(frags=_STYLED_FRAGMENTS, width=st.integers(min_value=30, max_value=120))
def test_property_wrap_styled_fragments_width_style_and_text_preservation(frags: Fragments, width: int):
    wrapped = wrap_styled_fragments(frags, width)
    assert len(wrapped) >= 1

    # 1. Every row fits strictly within width and has no stray control/ANSI/tab chars
    for row in wrapped:
        plain = _row_plain(row)
        assert get_cwidth(plain) <= width
        assert "\x1b" not in plain
        assert not _CTRL_CHECK_RE.search(plain)

    # 2. Exact non-control text and per-character style preserved in order
    expected_styled_chars: list[tuple[str, str]] = []
    for style, raw_text in frags:
        for ch in sanitize_fragment_text(raw_text):
            expected_styled_chars.append((style, ch))

    actual_styled_chars: list[tuple[str, str]] = [
        (style, ch)
        for row in wrapped
        for style, text in row
        for ch in text
    ]
    assert actual_styled_chars == expected_styled_chars

    # 3. Combining marks never get orphaned at the start of a wrapped continuation row
    for row in wrapped[1:]:
        plain = _row_plain(row)
        if plain:
            assert plain[0] not in ("\u0301", "\u0308", "\u0302")


@settings(max_examples=60, deadline=None)
@given(
    title=_FRAGMENT_TEXT,
    status=_FRAGMENT_TEXT,
    items=st.lists(st.one_of(_FRAGMENT_TEXT, _STYLED_FRAGMENTS), min_size=0, max_size=12),
    width=st.integers(min_value=30, max_value=120),
    height=st.integers(min_value=5, max_value=30),
    pinned_top=st.one_of(st.none(), st.integers(min_value=0, max_value=50)),
)
def test_property_pager_render_never_overflows_width_or_height(
    title: str,
    status: str,
    items: list[str | Fragments],
    width: int,
    height: int,
    pinned_top: int | None,
):
    panel = PagerPanel(title, lambda: items, lambda: status)
    panel.top = pinned_top
    out = panel.render(width, height)
    rows = split_lines(out)

    assert len(rows) == height
    for row in rows:
        plain = _row_plain(row)
        assert get_cwidth(plain) <= width
        assert "\x1b" not in plain
        assert not _CTRL_CHECK_RE.search(plain)
