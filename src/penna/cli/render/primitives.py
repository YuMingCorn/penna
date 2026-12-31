"""Shared Rich display primitives, formatting helpers, and style constants for CLI rendering."""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Literal

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from penna.cli.theme import current_theme
from penna.utils.humanize import fmt_tokens_si, format_duration

THINKING_PUT_INTERVAL_S = 0.1
UNPARSEABLE_ARGS_LABEL = "格式錯誤的參數"

CARD_STATE_STYLE = {"running": "yellow", "success": "green", "error": "red", "canceled": "dim"}
THINKING_STYLE = "#94a3b8 italic"
AGENT_DOT_STYLE = {"running": "yellow", "done": "green", "failed": "red", "stopped": "yellow"}

STOP_LABELS = {
    "end_turn": "完成",
    "interrupted": "已中斷",
    "max_turns": "達輪數上限",
    "token_budget": "達 token 預算",
    "hook_stop": "hook 要求停止",
    "stop_blocked": "on_stop hook 不放行",
    "error": "出錯",
}

GLYPH_FALLBACK = {
    "⏺": "*", "⎿": ">", "✻": "*", "❖": "*", "✗": "x", "✓": "+", "✱": "*", "○": "o", "✉": "M",
    "·": ".", "…": "...", "≥": ">=", "≤": "<=", "→": "->", "█": "#", "░": ":", "─": "-",
    "═": "=", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "│": "|", "—": "-",
    "●": "#", "◎": "-", "■": "#", "❯": ">", "✔": "+", "☐": "o", "⊘": "-", "←": "<-",
    "↑": "^", "↓": "v", "⏵": ">", "⚠": "!", "▸": ">", "▾": "v",
}

_DIAGNOSTIC_WARNING_TOKENS = (
    "fallback",
    "降級",
    "備援",
    "連線異常",
    "暫停使用",
    "熔斷",
    "改由",
    "逾時",
    "失敗",
    "警告",
    "無法",
    "blocked",
    "unavailable",
    "timeout",
    "error",
    "circuit",
    "ssh",
    "reconnect",
    "重連",
    "斷線",
)


def _enc(target: str | Console | None) -> str:
    if isinstance(target, str):
        return target or "utf-8"
    return getattr(target, "encoding", None) or "utf-8"


def _is_utf8(enc: str) -> bool:
    return enc.lower().replace("_", "-") in ("utf-8", "utf8")


@lru_cache(maxsize=32)
def _encoding_kind(enc: str) -> str:
    if _is_utf8(enc):
        return "utf8"
    try:
        "".encode(enc)
    except LookupError:
        return "invalid"
    return "valid"


@lru_cache(maxsize=4096)
def _can_print_char(enc: str, ch: str) -> bool:
    try:
        ch.encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def can_print(target: str | Console | None, ch: str) -> bool:
    enc = _enc(target)
    kind = _encoding_kind(enc)
    if kind == "invalid":
        return False
    if not ch or ch.isascii():
        return True
    if len(ch) == 1:
        return _can_print_char(enc, ch)
    try:
        ch.encode(enc)
        return True
    except UnicodeEncodeError:
        return False


def glyph(target: str | Console | None, ch: str) -> str:
    return ch if can_print(target, ch) else GLYPH_FALLBACK.get(ch, "?")


def safe(target: str | Console | None, text: str) -> str:
    if not text:
        return text
    enc = _enc(target)
    kind = _encoding_kind(enc)
    if kind == "invalid":
        return "".join(GLYPH_FALLBACK.get(ch, "?") for ch in text)
    if text.isascii():
        return text
    try:
        text.encode(enc)
        return text
    except UnicodeEncodeError:
        pass
    return "".join(
        ch if (ch.isascii() or _can_print_char(enc, ch)) else GLYPH_FALLBACK.get(ch, "?")
        for ch in text
    )


def fmt_k(n: int) -> str:
    return fmt_tokens_si(n)


def fmt_n(n: int) -> str:
    return f"{int(n or 0):,}"


def fmt_pct(a: int, b: int) -> str:
    return f"{(a * 100 // b)}%" if b else "-"


def fmt_s(sec: float | None) -> str:
    if not sec or sec <= 0:
        return ""
    return format_duration(sec)


def bar_style(ratio: float) -> str:
    if ratio >= 0.85:
        return "red"
    if ratio >= 0.70:
        return "yellow"
    return "green"


def water_style(tokens: int, clear_at: int, summarize_at: int) -> str:
    if tokens >= summarize_at:
        return "red"
    return "yellow" if tokens >= clear_at else "green"


def context_level(tokens: int, window: int, clear_at: int = 0, summarize_at: int = 0) -> str:
    if window <= 0:
        return "dim"
    return water_style(tokens, clear_at, summarize_at) if clear_at > 0 and summarize_at > 0 else bar_style(tokens / window)


def usage_bar(console: Console, cur: int, window: int, width: int | None = None, *, style: str | None = None) -> Text:
    if window <= 0:
        return Text("", style="dim")
    avail = width if width is not None else 12
    filled = min(avail, max(0, round(cur * avail / window)))
    full, empty = ("█", "·") if can_print(console, "█") else ("#", ".")
    t = Text()
    t.append(full * filled, style=style or bar_style(cur / window))
    t.append(empty * (avail - filled), style=current_theme().rule)
    return t


def kv_table(rows: Sequence[tuple[str, str | Text]], *, label_style: str = "dim") -> Table:
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    t.add_column(no_wrap=True, style=label_style, min_width=max((cell_len(k) for k, _ in rows), default=0))
    t.add_column(overflow="fold")
    for k, v in rows:
        t.add_row(Text(k, style=label_style), v if isinstance(v, Text) else Text(str(v)))
    return t


def data_table(
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    align: Literal["default", "left", "center", "right", "full"] = "right",
    wrap_columns: tuple[int, ...] = (),
) -> Table:
    t = Table(box=box.SIMPLE_HEAVY, header_style=f"bold {current_theme().accent}", pad_edge=False,
              padding=(0, 1, 0, 0), expand=False)
    for i, c in enumerate(columns):
        t.add_column(c, no_wrap=i not in wrap_columns, justify="left" if i == 0 else align)
    for r in rows:
        t.add_row(*[x if isinstance(x, Text) else Text(str(x)) for x in r])
    return t


def section(console: Console, title: str, renderable: RenderableType, *, subtitle: str = "") -> Group:
    t = current_theme()
    items: list[RenderableType] = [
        Text(""),
        Text(safe(console, title), style=f"bold {t.accent}"),
        Padding(renderable, (0, 0, 0, 2)),
    ]
    if subtitle:
        items.append(Padding(Text(safe(console, subtitle), style="dim"), (0, 0, 0, 2)))
    return Group(*items)


def is_diagnostic_warning(text: str) -> bool:
    low = str(text or "").lower()
    return "⚠" in low or any(tok in low for tok in _DIAGNOSTIC_WARNING_TOKENS)


def diagnostic_warning(message: str, *, console: Console | None = None) -> Text:
    icon = glyph(console, "⚠") if console is not None else "⚠"
    msg = str(message or "").strip()
    if msg.startswith("⚠"):
        msg = msg[1:].lstrip()
    elif msg.startswith("·"):
        msg = msg[1:].lstrip()
    body = safe(console, msg) if console is not None else msg
    return Text(f"  {icon} {body}", style="yellow")
