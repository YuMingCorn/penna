"""Fullscreen transcript and long-output pager with themed CJK-aware wrapping.

全螢幕逐字稿／長輸出檢視：沿用 MAIN 主題與語意配色，支援帶樣式 CJK 折行與靜態快取。

介面和 SettingsPanel 一樣（render／handle／insert／editing／closed／field），直接走 FullScreen.open_panel。"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.utils import get_cwidth

from penna.cli.panels.panel import NAV_CHAR_KEYS
from penna.cli.render import tool_style
from penna.cli.theme import current_theme

Fragments = list[tuple[str, str]]
LineItem = str | Fragments

HINT = "↑/↓/j/k 捲動 · g/G 頂端/尾端 · PgUp/PgDn 翻頁 · Esc/q 返回"

_OK_STYLE = "fg:#22c55e"
_ERROR_STYLE = "fg:#ef4444"
_ERROR_BOLD_STYLE = "bold fg:#ef4444"

_ANSI_RE = re.compile(
    r"\x1b(?:"
    r"\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|[PX^_][^\x1b]*\x1b\\"
    r"|\[[0-?]*[ -/]*[@-~]"
    r"|[()#][0-9A-Za-z]"
    r"|[@-Z\\-_]"
    r")"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

_TOOL_LINE_RE = re.compile(r"^(\s*)([●⏺])(\s+)(\[[^\]]+\]\s+)?([A-Za-z_][\w.:-]*)\((.*)\)$")
_BRANCH_LINE_RE = re.compile(r"^(\s*)(⎿\s*)(.*)$")
_STATUS_LINE_RE = re.compile(r"^(\s*)([✓✗●⏺■])(\s+.*|$)")


def _rich_to_ptk(style: str) -> str:
    return " ".join(f"fg:{tok}" if tok.startswith("#") else tok for tok in style.split())


def sanitize_fragment_text(text: str, tab_width: int = 4) -> str:
    """Strip ANSI CSI/OSC escapes and CR, expand tabs to spaces, and drop C0/C1 controls except LF."""
    if not text:
        return ""
    if "\x1b" in text:
        text = _ANSI_RE.sub("", text)
    if "\t" in text:
        text = text.replace("\t", " " * max(0, tab_width))
    return _CTRL_RE.sub("", text)


def clip_text(text: str, width: int) -> str:
    """Clip single-line text strictly to ``width`` terminal cells using ``get_cwidth``."""
    if width <= 0:
        return ""
    clean = sanitize_fragment_text(text).replace("\n", " ")
    if get_cwidth(clean) <= width:
        return clean
    if width == 1:
        return "…"
    limit = width - 1
    out: list[str] = []
    used = 0
    for ch in clean:
        w = get_cwidth(ch)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def wrap_styled_fragments(frags: Fragments, width: int) -> list[Fragments]:
    """Wrap styled prompt_toolkit fragments to ``max(2, width)`` cells without splitting CJK or combining marks."""
    max_w = max(2, width)
    rows: list[Fragments] = []
    cur_row: Fragments = []
    used = 0

    def _flush_span(style: str, buf: list[str]) -> None:
        if not buf:
            return
        chunk = "".join(buf)
        if cur_row and cur_row[-1][0] == style:
            cur_row[-1] = (style, cur_row[-1][1] + chunk)
        else:
            cur_row.append((style, chunk))
        buf.clear()

    for style, raw_text in frags:
        clean = sanitize_fragment_text(raw_text)
        if not clean:
            continue
        parts = clean.split("\n")
        for idx, part in enumerate(parts):
            if idx > 0:
                rows.append(cur_row)
                cur_row = []
                used = 0
            buf: list[str] = []
            for ch in part:
                w = get_cwidth(ch)
                if used > 0 and used + w > max_w:
                    _flush_span(style, buf)
                    rows.append(cur_row)
                    cur_row = []
                    used = 0
                buf.append(ch)
                used += w
            _flush_span(style, buf)

    rows.append(cur_row)
    return rows


def style_transcript_line(line: str) -> Fragments:
    """Apply MAIN conversation semantic colors to a plain transcript line using ``current_theme()``."""
    clean = sanitize_fragment_text(line)
    if not clean:
        return [("", "")]

    theme = current_theme()
    muted = f"fg:{theme.muted}"
    accent_bold = f"bold fg:{theme.accent}"

    m = _TOOL_LINE_RE.match(clean)
    if m:
        indent, bullet, space, agent_prefix, name, args = m.groups()
        dot_raw, name_raw = tool_style(name)
        out: Fragments = []
        if indent:
            out.append(("", indent))
        out.append((_rich_to_ptk(dot_raw), bullet + space))
        out.append((_rich_to_ptk(name_raw), (agent_prefix or "") + name))
        out.append((muted, "("))
        if args:
            out.append((f"fg:{current_theme().fg_secondary}", args))
        out.append((muted, ")"))
        return out

    m = _BRANCH_LINE_RE.match(clean)
    if m:
        indent, branch, rest = m.groups()
        out = [(muted, indent + branch)]
        if rest.startswith("✗"):
            out.append((_ERROR_STYLE, rest))
        elif rest.startswith("✓"):
            out.append((_OK_STYLE, "✓"))
            if rest[1:]:
                out.append((muted, rest[1:]))
        elif rest:
            out.append((muted, rest))
        return out

    m = _STATUS_LINE_RE.match(clean)
    if m:
        indent, mark, rest = m.groups()
        out = [("", indent)] if indent else []
        if mark == "✓":
            out.append((_OK_STYLE, mark))
            if rest:
                out.append(("", rest))
        elif mark == "✗":
            out.append((_ERROR_BOLD_STYLE, mark))
            if rest:
                out.append((_ERROR_STYLE, rest))
        elif mark == "■":
            out.append((accent_bold, mark))
            if rest:
                out.append((muted, rest))
        else:
            out.append((accent_bold, mark))
            if rest:
                out.append(("", rest))
        return out

    return [("", clean)]


def _render_header(title: str, status: str, width: int, head_style: str, status_style: str) -> Fragments:
    t = sanitize_fragment_text(title).replace("\n", " ")
    s = sanitize_fragment_text(status).replace("\n", " ")
    if not s:
        return [(head_style, clip_text(t, width))]
    if not t:
        return [(status_style, clip_text(s, width))]
    t_w, s_w = get_cwidth(t), get_cwidth(s)
    if t_w + 2 + s_w <= width:
        return [(head_style, t), ("", "  "), (status_style, s)]
    if s_w + 2 + 4 <= width:
        return [(head_style, clip_text(t, width - s_w - 2)), ("", "  "), (status_style, s)]
    title_budget = min(t_w, max(4, width // 3))
    clipped_t = clip_text(t, title_budget)
    rem = width - get_cwidth(clipped_t) - 2
    if rem <= 0:
        return [(head_style, clip_text(t, width))]
    return [(head_style, clipped_t), ("", "  "), (status_style, clip_text(s, rem))]


def _render_footer(top: int, top_max: int, width: int, muted_style: str, info_style: str) -> Fragments:
    has_more = top < top_max
    more = f"（還有 {top_max - top} 行在下面 · End 到尾端）" if has_more else "（已在尾端）"
    more_style = info_style if has_more else muted_style
    if get_cwidth(HINT) + 2 + get_cwidth(more) <= width:
        return [(muted_style, HINT), ("", "  "), (more_style, more)]
    if has_more:
        compact = f"（還有 {top_max - top} 行）"
        if get_cwidth(HINT) + 2 + get_cwidth(compact) <= width:
            return [(muted_style, HINT), ("", "  "), (more_style, compact)]
        return [(muted_style, clip_text(HINT + "  " + compact, width))]
    return [(muted_style, clip_text(HINT + "  " + more, width))]


class PagerPanel:
    live = True

    def __init__(
        self,
        title: str,
        lines_fn: Callable[[], Sequence[LineItem]],
        status_fn: Callable[[], str] | None = None,
        *,
        live: bool | None = None,
    ) -> None:
        self.title = title
        self._lines_fn = lines_fn
        self._status_fn = status_fn
        if live is not None:
            self.live = live
        self.editing = False
        self.closed = False
        self.field = Buffer(multiline=False)
        self.top: int | None = None
        self._page = 10
        self._last_top = 0
        self._last_max = 0
        self._static_cache: tuple[int, str, list[Fragments]] | None = None

    def handle(self, key: str) -> None:
        if key in ("escape", "c-c", "c-d"):
            self.closed = True
            return
        step = {
            "up": -1,
            "down": 1,
            "pageup": -self._page,
            "pagedown": self._page,
            "home": -10**9,
            "end": 10**9,
        }.get(key)
        if step is not None:
            self._move(step)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if text == "q":
            self.closed = True
        elif text == " ":
            self._move(self._page)
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])

    def _move(self, step: int) -> None:
        cur = self._last_top if self.top is None else min(self.top, self._last_max)
        self.top = max(0, cur + step)
        if step > 0 and self.top >= self._last_max:
            self.top = None

    def _build_rows(self, width: int) -> list[Fragments]:
        theme = current_theme()
        raw = self._lines_fn()
        if not raw:
            return wrap_styled_fragments([(f"fg:{theme.muted}", "（還沒有內容）")], width)
        rows: list[Fragments] = []
        for item in raw:
            frags = style_transcript_line(item) if isinstance(item, str) else list(item)
            rows.extend(wrap_styled_fragments(frags, width))
        return rows

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(4, width), max(4, height)
        body_h = height - 3
        self._page = max(1, body_h - 1)
        theme = current_theme()
        head_style = f"bold fg:{theme.accent}"
        rule_style = f"fg:{theme.rule}"
        muted_style = f"fg:{theme.muted}"
        info_style = f"fg:{theme.info}"

        if not self.live:
            cached = self._static_cache
            if cached is not None and cached[0] == width and cached[1] == theme.name:
                rows = cached[2]
            else:
                rows = self._build_rows(width)
                self._static_cache = (width, theme.name, rows)
        else:
            self._static_cache = None
            rows = self._build_rows(width)

        top_max = max(0, len(rows) - body_h)
        top = top_max if self.top is None else min(self.top, top_max)
        self._last_top, self._last_max = top, top_max
        shown = rows[top:top + body_h]

        status = self._status_fn() if self._status_fn is not None else ""
        out: Fragments = _render_header(self.title, status, width, head_style, muted_style)
        out += [("", "\n"), (rule_style, "─" * width)]
        for row in shown:
            out.append(("", "\n"))
            if row:
                out.extend(row)
        out.append(("", "\n" * (body_h - len(shown) + 1)))
        out.extend(_render_footer(top, top_max, width, muted_style, info_style))
        return out
