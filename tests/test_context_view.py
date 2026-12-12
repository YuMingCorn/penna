from __future__ import annotations

import io
import re
from types import SimpleNamespace

import pytest
from rich import box
from rich.cells import cell_len
from rich.console import Console
from rich.panel import Panel

from penna.cli.commands import dispatch
from penna.cli.theme import THEMES, current_theme, set_theme
from penna.cli.views import CONTEXT_CATEGORIES, CONTEXT_TITLE, ContextPart, context_panel, context_parts
from penna.model.dialect import WindowFact

from .helpers.commands import make_app, out

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _hex_to_ansi_fg(hex_color: str) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"38;2;{r};{g};{b}"


def _make_console(*, width: int = 100, encoding: str = "utf-8", color: bool = False) -> Console:
    buf = type("EncodedStringIO", (io.StringIO,), {"encoding": encoding})()
    return Console(
        file=buf,
        width=width,
        force_terminal=color,
        color_system="truecolor" if color else None,
        highlight=False,
        legacy_windows=False,
    )


def _sample_parts(colors: tuple[str, ...] | None = None) -> list[ContextPart]:
    palette = colors or current_theme().context_colors
    tokens = (1_200, 3_400, 800, 1_500, 600, 500, 12_000)
    return [ContextPart(label, n, col) for label, n, col in zip(CONTEXT_CATEGORIES, tokens, palette)]


@pytest.fixture(autouse=True)
def _restore_theme():
    prev = current_theme().name
    try:
        yield
    finally:
        set_theme(prev)


def test_normal_window_and_buffer_renders_panel_bar_table_and_fact():
    set_theme("nebula")
    parts = _sample_parts()
    fact = WindowFact(tokens=100_000, source="engine", engine_tokens=100_000, setting_tokens=None)
    c = _make_console(width=100)
    panel = context_panel(c, parts, window=100_000, summarize_at=80_000, fact=fact)
    assert isinstance(panel, Panel)
    assert panel.box is box.ROUNDED
    c.print(panel)
    rendered = c.file.getvalue()

    assert "╭" in rendered and "╰" in rendered
    assert CONTEXT_TITLE in rendered
    assert "20k / 100k tokens" in rendered
    assert "20%" in rendered
    assert "視窗 100,000 tokens（引擎回報）" in rendered

    # Segmented horizontal bar contains used, free, and auto-summarize buffer glyphs
    bar_lines = [ln for ln in rendered.splitlines() if "█" in ln]
    assert len(bar_lines) == 1
    bar_segment = "".join(ch for ch in bar_lines[0] if ch in ("█", "·", "░"))
    assert len(bar_segment) == 48
    assert "█" in bar_segment and "·" in bar_segment and "░" in bar_segment

    # Breakdown table contains swatches, categories, tokens, shares, free, and buffer rows
    assert "■" in rendered
    for label in CONTEXT_CATEGORIES:
        assert label in rendered
    assert "剩餘空間" in rendered
    assert "60k" in rendered
    assert "60%" in rendered
    assert "自動摘要保留區" in rendered
    assert "20k" in rendered

    # Zero Claude Code legacy glyphs
    for legacy in ("⛁", "⛶", "⛝"):
        assert legacy not in rendered


@pytest.mark.parametrize("theme_name", ["nebula", "sunset", "forest", "sakura"])
def test_theme_switching_applies_palette_accent_rule_and_muted(tmp_path, theme_name: str):
    theme = set_theme(theme_name)
    app, _ = make_app(tmp_path)
    agent = app.agent

    # Populate all 7 categories via a lightweight proxy over agent so context_parts exercises every category
    fake_agent = SimpleNamespace(
        system_prompt_blocks=lambda: [
            ("基本提示", "system prompt text " * 20),
            ("專案說明檔", "project instructions " * 20),
            ("Skill 清單", "skill list " * 20),
            ("額外上下文", "extra system context " * 20),
        ],
        scope=SimpleNamespace(
            tools=SimpleNamespace(
                schemas=lambda include_deferred=False, hide=None: [
                    {"type": "function", "function": {"name": "Read", "description": "read file"}},
                    {"type": "function", "function": {"name": "mcp__demo__ping", "description": "ping"}},
                ]
            ),
            session=SimpleNamespace(
                messages=[{"role": "user", "content": "hello world " * 40}],
                model_messages=lambda: [{"role": "user", "content": "hello world " * 40}],
            ),
        ),
        hides_tool=agent.hides_tool,
    )

    parts = context_parts(fake_agent)  # type: ignore[arg-type]
    assert [p.label for p in parts] == list(CONTEXT_CATEGORIES)
    assert tuple(p.color for p in parts) == theme.context_colors

    c = _make_console(width=100, color=True)
    panel = context_panel(c, parts, window=20_000, summarize_at=16_000)
    c.print(panel)
    ansi = c.file.getvalue()

    for col in theme.context_colors:
        assert _hex_to_ansi_fg(col) in ansi
    assert _hex_to_ansi_fg(theme.accent) in ansi
    assert _hex_to_ansi_fg(theme.rule) in ansi
    assert _hex_to_ansi_fg(theme.muted) in ansi


def test_ascii_fallback_renders_cleanly_without_unicode_glyphs():
    set_theme("nebula")
    parts = _sample_parts()
    c = _make_console(width=100, encoding="ascii")
    panel = context_panel(c, parts, window=100_000, summarize_at=80_000)
    c.print(panel)
    rendered = c.file.getvalue()

    bar_lines = [ln for ln in rendered.splitlines() if "#" in ln and "." in ln and ":" in ln]
    assert len(bar_lines) == 1
    bar_segment = "".join(ch for ch in bar_lines[0] if ch in ("#", ".", ":"))
    assert len(bar_segment) == 48

    for forbidden in ("█", "·", "░", "■", "⛁", "⛶", "⛝"):
        assert forbidden not in rendered


def test_narrow_80_column_terminal_stays_within_width():
    set_theme("nebula")
    parts = _sample_parts()
    fact = WindowFact(
        tokens=100_000,
        source="engine",
        engine_tokens=100_000,
        setting_tokens=None,
        warning="你設定的上下文長度 200,000 超過伺服器實際提供的 100,000。",
    )
    c = _make_console(width=80)
    panel = context_panel(c, parts, window=100_000, summarize_at=80_000, fact=fact)
    c.print(panel)
    rendered = c.file.getvalue()

    lines = rendered.splitlines()
    assert lines
    for line in lines:
        assert cell_len(line) <= 80, f"Line exceeded 80 cells ({cell_len(line)}): {line!r}"


def test_unknown_window_hides_free_and_buffer_and_scales_bar_to_used():
    set_theme("nebula")
    parts = [
        ContextPart("系統提示", 2_000, THEMES["nebula"].context_colors[0]),
        ContextPart("對話訊息", 6_000, THEMES["nebula"].context_colors[6]),
    ]
    c = _make_console(width=100)
    panel = context_panel(c, parts, window=0, summarize_at=0)
    c.print(panel)
    rendered = c.file.getvalue()

    assert "8k tokens" in rendered
    assert "未知視窗上限" in rendered
    assert "剩餘空間" not in rendered
    assert "自動摘要保留區" not in rendered
    assert "25%" in rendered and "75%" in rendered

    bar_lines = [ln for ln in rendered.splitlines() if "█" in ln]
    assert len(bar_lines) == 1
    bar_segment = "".join(ch for ch in bar_lines[0] if ch in ("█", "·", "░"))
    assert len(bar_segment) == 48
    assert set(bar_segment) == {"█"}


def test_unknown_window_with_empty_parts_fills_bar_with_free_glyph():
    set_theme("nebula")
    c = _make_console(width=100)
    panel = context_panel(c, [], window=0, summarize_at=0)
    c.print(panel)
    rendered = c.file.getvalue()

    bar_lines = [ln for ln in rendered.splitlines() if "·" in ln]
    assert len(bar_lines) == 1
    assert bar_lines[0].count("·") == 48


def test_overflow_hides_free_and_buffer_scales_bar_and_shows_yellow_warning():
    set_theme("nebula")
    parts = [
        ContextPart("系統提示", 3_000, THEMES["nebula"].context_colors[0]),
        ContextPart("對話訊息", 9_000, THEMES["nebula"].context_colors[6]),
    ]
    c = _make_console(width=100, color=True)
    panel = context_panel(c, parts, window=10_000, summarize_at=8_000)
    c.print(panel)
    ansi = c.file.getvalue()
    plain = _strip_ansi(ansi)

    assert "12k / 10k tokens" in plain
    assert "估計用量已超出視窗上限 2k tokens" in plain
    assert "剩餘空間" not in plain
    assert "自動摘要保留區" not in plain
    assert "25%" in plain and "75%" in plain

    # Overflow warning line is styled yellow (standard ANSI 33)
    overflow_ansi_lines = [ln for ln in ansi.splitlines() if "估計用量已超出視窗上限" in _strip_ansi(ln)]
    assert len(overflow_ansi_lines) == 1
    assert "\x1b[33m" in overflow_ansi_lines[0]

    bar_lines = [ln for ln in plain.splitlines() if "█" in ln]
    assert len(bar_lines) == 1
    bar_segment = "".join(ch for ch in bar_lines[0] if ch in ("█", "·", "░"))
    assert len(bar_segment) == 48
    assert set(bar_segment) == {"█"}


def test_window_fact_warning_renders_inside_panel():
    set_theme("nebula")
    parts = _sample_parts()
    warning = "伺服器回報的僅為訓練上限，建議設定 OLLAMA_CONTEXT_LENGTH=131072。"
    fact = WindowFact(
        tokens=131_072,
        source="engine-train-limit",
        engine_tokens=131_072,
        setting_tokens=None,
        warning=warning,
    )
    c = _make_console(width=120, color=True)
    panel = context_panel(c, parts, window=131_072, summarize_at=100_000, fact=fact)
    c.print(panel)
    ansi = c.file.getvalue()
    plain_lines = _strip_ansi(ansi).splitlines()

    top_idx = next(i for i, ln in enumerate(plain_lines) if "╭" in ln)
    bot_idx = next(i for i, ln in enumerate(plain_lines) if "╰" in ln)
    warn_indices = [i for i, ln in enumerate(plain_lines) if warning in ln]
    assert len(warn_indices) == 1
    assert top_idx < warn_indices[0] < bot_idx
    assert "\x1b[33m" in ansi.splitlines()[warn_indices[0]]


@pytest.mark.asyncio
async def test_help_and_context_command_reflect_redesign(tmp_path):
    app, console = make_app(tmp_path)
    await dispatch("/help", app)
    help_text = out(console)
    assert "上下文格子圖" not in help_text
    assert "上下文用量分布" in help_text

    app2, console2 = make_app(tmp_path)
    await dispatch("/context", app2)
    ctx_text = out(console2)
    assert CONTEXT_TITLE in ctx_text
    assert any(ch in ctx_text for ch in ("╭", "┌"))
    assert any(ch in ctx_text for ch in ("╰", "└"))
    assert "█" in ctx_text
    assert "■" in ctx_text
    for legacy in ("⛁", "⛶", "⛝"):
        assert legacy not in ctx_text
