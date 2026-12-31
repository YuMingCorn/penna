"""Shared display primitives, style tokens, and probe formatters for CLI settings/model panels."""

from __future__ import annotations

import io
from collections.abc import Sequence
from typing import TYPE_CHECKING

from rich.console import Console, RenderableType

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer

from penna.cli.keymap import CURSOR_MARK, selection_span, with_caret
from penna.cli.theme import no_color_enabled

Fragments = list[tuple[str, str]]
UI_SCOPE_CYCLE = ("user", "project")
DIM, MUTED = "fg:#6b7280", "fg:#9ca3af"
ERROR, OK, WARN = "fg:#ef4444", "fg:#22c55e", "fg:#eab308"
UNPROBED = "未探測"
PROBING = "探測中…"


def cwidth(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth

    return get_cwidth(text)


def probe_status(info: object) -> str:
    """Format a probe result into status text without ever faking `OK (0ms)`."""
    if info is None:
        return UNPROBED
    if getattr(info, "healthy", False):
        latency = getattr(info, "latency_ms", None)
        if isinstance(latency, (int, float)) and latency > 0:
            ms = int(round(latency))
            return "OK (<1ms)" if ms < 1 else f"OK ({ms}ms)"
        return "OK"
    reason = str(getattr(info, "error", "") or "沒有回應").strip()[:40]
    return f"ERR {reason}"


def probe_detail(info: object) -> str:
    ctx_val = getattr(info, "context_tokens", 0)
    ctx = f"{ctx_val:,} tokens" if ctx_val else "視窗未知"
    raw_models = getattr(info, "models", None) or ()
    models = ", ".join(raw_models[:3]) + ("…" if len(raw_models) > 3 else "")
    slots = getattr(info, "slots", None)
    slot_part = f" · 槽數 {slots}" if isinstance(slots, int) and slots > 0 else ""
    return f"引擎 {getattr(info, 'dialect', '') or '—'} · {ctx}{slot_part} · 可用模型 {models or '(無)'}"


def config_fingerprint(cfg: object) -> tuple[object, ...]:
    """Stable hashable fingerprint of a node configuration for stale async probe rejection."""
    if cfg is None:
        return ()
    return (
        str(getattr(cfg, "name", "") or ""),
        str(getattr(cfg, "provider", "") or ""),
        str(getattr(cfg, "base_url", "") or ""),
        str(getattr(cfg, "model", "") or ""),
        str(getattr(cfg, "api_key_env", "") or ""),
        str(getattr(cfg, "api_key", "") or ""),
        str(getattr(cfg, "engine", "") or ""),
        getattr(cfg, "timeout_s", None),
        int(getattr(cfg, "context_tokens", 0) or 0),
        getattr(cfg, "max_concurrency", None),
        str(getattr(cfg, "tier", "") or ""),
    )


def fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if cwidth(text) <= width:
        return text + " " * (width - cwidth(text))
    out, used = [], 0
    for ch in text:
        w = cwidth(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…" + " " * (width - used - 1)


def head_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in text:
        w = cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def wrap_line(text: str, width: int) -> list[str]:
    if not text:
        return [""]
    width = max(1, width)
    if text.isascii() and text.isprintable():
        return [text] if len(text) <= width else [text[i:i + width] for i in range(0, len(text), width)]
    rows: list[str] = []
    cur: list[str] = []
    used = 0
    for ch in text:
        cw = cwidth(ch)
        if used + cw > width and cur:
            rows.append("".join(cur))
            cur, used = [], 0
        cur.append(ch)
        used += cw
    rows.append("".join(cur))
    return rows


def tail_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in reversed(text):
        w = cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def clip(frags: Fragments, width: int) -> Fragments:
    """The fragments cut at `width` cells, so a line never wraps in a narrow terminal."""
    out: Fragments = []
    used = 0
    for style, part in frags:
        room = width - used
        if room <= 0:
            break
        piece = head_fit(part, room) if cwidth(part) > room else part
        out.append((style, piece))
        used += cwidth(piece)
    return out


def cursor_view(text: str, cursor: int, width: int) -> tuple[str, str, str]:
    cursor = max(0, min(cursor, len(text)))
    at = text[cursor] if cursor < len(text) else " "
    room = max(0, width - cwidth(at))
    after_all = text[cursor + 1:]
    before = tail_fit(text[:cursor], room - cwidth(head_fit(after_all, room // 2)))
    after = head_fit(after_all, room - cwidth(before))
    return before, at, after


def selected_view(text: str, span: tuple[int, int], cursor: int, width: int) -> Fragments:
    """選取中的欄位：選取的部分反白，插入點放 CURSOR_MARK。太長時從選取開頭附近開始顯示，
    但插入點一定留在畫面內（例如從結尾往回 Shift+Home 選了一長段時，看得到游標所在的那一端）。"""
    s, e = span
    cursor = max(0, min(cursor, len(text)))
    start = max(0, s - max(0, width - cwidth(text[s:e])))
    if cursor < start or cwidth(text[start:cursor]) > width - 1:
        start = cursor - len(tail_fit(text[:cursor], width - 1))
    out: Fragments = []
    used = 0
    for kind, lo, hi in (("underline", start, max(start, s)), ("reverse", max(start, s), e),
                         ("underline", max(start, e), len(text))):
        part = head_fit(text[lo:hi], width - used)
        if part:
            out.append((kind, part))
            used += cwidth(part)
    out.append(("", " " * max(0, width - used)))
    return with_caret(out, cursor - start)


def inline_field_view(field: Buffer, width: int, *, placeholder: str = "") -> Fragments:
    """Render a single-line inline editable Buffer field with caret and selection support."""
    if width <= 0:
        return []
    text = field.text
    if not text and placeholder:
        return [(CURSOR_MARK, ""), ("reverse", " "), (DIM, head_fit(placeholder, max(0, width - 1)))]
    span = selection_span(field)
    if span is not None:
        return selected_view(text, span, field.cursor_position, width)
    before, at, after = cursor_view(text, field.cursor_position, width)
    used = cwidth(before) + cwidth(at) + cwidth(after)
    return [
        ("underline", before),
        (CURSOR_MARK, ""),
        ("reverse", at),
        ("underline", after),
        ("", " " * max(0, width - used)),
    ]


def rich_lines(renderables: list[RenderableType], width: int) -> list[Fragments]:
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text

    no_color = no_color_enabled()
    console = Console(file=io.StringIO(), force_terminal=True,
                      color_system=None if no_color else "truecolor",
                      no_color=no_color, legacy_windows=False,
                      highlight=False, width=max(20, width))
    with console.capture() as cap:
        for r in renderables:
            console.print(r)
    lines = split_lines(to_formatted_text(ANSI(cap.get())))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def split_lines(frags: Sequence[tuple[str, str] | tuple[str, str, object]]) -> list[Fragments]:
    lines: list[Fragments] = [[]]
    for frag in frags:
        style, text = frag[0], frag[1]
        for i, part in enumerate(text.split("\n")):
            if i:
                lines.append([])
            if part or (not i and style == CURSOR_MARK):      # 游標標記沒有文字，也要留著
                lines[-1].append((style, part))
    return lines
