"""Style definitions, pooled SGR style IDs, and inline markup parser."""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

ColorValue = str | int | tuple[int, int, int] | None

_NAMED_FG: dict[str, int] = {
    "black": 30,
    "red": 31,
    "green": 32,
    "yellow": 33,
    "blue": 34,
    "magenta": 35,
    "cyan": 36,
    "white": 37,
    "gray": 90,
    "grey": 90,
    "bright_black": 90,
    "bright_red": 91,
    "bright_green": 92,
    "bright_yellow": 93,
    "bright_blue": 94,
    "bright_magenta": 95,
    "bright_cyan": 96,
    "bright_white": 97,
}

_NAMED_BG: dict[str, int] = {name: code + 10 for name, code in _NAMED_FG.items()}

_HEX_RE = re.compile(r"^#([0-9a-fA-F]{6})$")


def _color_to_sgr(color: ColorValue, is_bg: bool) -> str | None:
    if color is None:
        return None
    if isinstance(color, int):
        if 0 <= color <= 255:
            prefix = "48;5;" if is_bg else "38;5;"
            return f"{prefix}{color}"
        return None
    if isinstance(color, tuple) and len(color) == 3:
        r, g, b = color
        prefix = "48;2;" if is_bg else "38;2;"
        return f"{prefix}{int(r) & 255};{int(g) & 255};{int(b) & 255}"
    if isinstance(color, str):
        c = color.strip().lower()
        if not c or c == "default":
            return None
        m = _HEX_RE.match(c)
        if m:
            hx = m.group(1)
            r = int(hx[0:2], 16)
            g = int(hx[2:4], 16)
            b = int(hx[4:6], 16)
            prefix = "48;2;" if is_bg else "38;2;"
            return f"{prefix}{r};{g};{b}"
        table = _NAMED_BG if is_bg else _NAMED_FG
        if c in table:
            return str(table[c])
    return None


def pack_color(color: ColorValue) -> int:
    """Pack a ColorValue into a uint32 plane representation (0 = default)."""
    if color is None:
        return 0
    if isinstance(color, int):
        return (1 << 24) | (color & 0xFF)
    if isinstance(color, tuple) and len(color) == 3:
        r, g, b = color
        return (2 << 24) | ((int(r) & 0xFF) << 16) | ((int(g) & 0xFF) << 8) | (int(b) & 0xFF)
    if isinstance(color, str):
        c = color.strip().lower()
        m = _HEX_RE.match(c)
        if m:
            return (2 << 24) | int(m.group(1), 16)
        if c in _NAMED_FG:
            return (3 << 24) | _NAMED_FG[c]
    return 0


@dataclass(frozen=True, slots=True)
class Style:
    """Immutable terminal cell style."""

    fg: ColorValue = None
    bg: ColorValue = None
    bold: bool = False
    dim: bool = False
    italic: bool = False
    underline: bool = False
    inverse: bool = False

    def attr_mask(self) -> int:
        mask = 0
        if self.bold:
            mask |= 1
        if self.dim:
            mask |= 2
        if self.italic:
            mask |= 4
        if self.underline:
            mask |= 8
        if self.inverse:
            mask |= 16
        return mask

    def to_sgr(self) -> str:
        """Render this style as a deterministic ANSI SGR sequence."""
        codes: list[str] = ["0"]
        if self.bold:
            codes.append("1")
        if self.dim:
            codes.append("2")
        if self.italic:
            codes.append("3")
        if self.underline:
            codes.append("4")
        if self.inverse:
            codes.append("7")
        fg_sgr = _color_to_sgr(self.fg, is_bg=False)
        if fg_sgr is not None:
            codes.append(fg_sgr)
        bg_sgr = _color_to_sgr(self.bg, is_bg=True)
        if bg_sgr is not None:
            codes.append(bg_sgr)
        return f"\x1b[{';'.join(codes)}m"


DEFAULT_STYLE = Style()


class StylePool:
    """Interns Style instances to compact uint16 IDs and caches SGR strings."""

    def __init__(self) -> None:
        self._style_to_id: dict[Style, int] = {DEFAULT_STYLE: 0}
        self._id_to_style: list[Style] = [DEFAULT_STYLE]
        self._id_to_sgr: list[str] = [DEFAULT_STYLE.to_sgr()]
        self._id_to_packed: list[tuple[int, int, int]] = [(0, 0, 0)]

    def intern(self, style: Style | None) -> int:
        if style is None:
            return 0
        existing = self._style_to_id.get(style)
        if existing is not None:
            return existing
        sid = len(self._id_to_style)
        if sid > 0xFFFF:
            raise OverflowError("StylePool exceeded 65535 unique styles")
        self._style_to_id[style] = sid
        self._id_to_style.append(style)
        self._id_to_sgr.append(style.to_sgr())
        self._id_to_packed.append((pack_color(style.fg), pack_color(style.bg), style.attr_mask()))
        return sid

    def get(self, style_id: int) -> Style:
        return self._id_to_style[style_id]

    def sgr(self, style_id: int) -> str:
        return self._id_to_sgr[style_id]

    def packed(self, style_id: int) -> tuple[int, int, int]:
        """Return (packed_fg, packed_bg, attr_mask) for CellBuffer planes."""
        return self._id_to_packed[style_id]

    def __len__(self) -> int:
        return len(self._id_to_style)


_ATTR_NAMES = {"bold", "dim", "italic", "underline", "inverse"}
_TAG_RE = re.compile(r"\\\[|\[([^\[\]]+)\]")


def _apply_tag_tokens(style: Style, tag: str) -> Style | None:
    """Apply space-separated style tokens inside a markup tag; return None if invalid."""
    tokens = tag.strip().split()
    if not tokens:
        return None
    cur = style
    for tok in tokens:
        low = tok.lower()
        if low in _ATTR_NAMES:
            cur = replace(cur, **{low: True})
        elif low.startswith("fg="):
            val = tok[3:]
            if _color_to_sgr(val, is_bg=False) is None:
                return None
            cur = replace(cur, fg=val)
        elif low.startswith("bg="):
            val = tok[3:]
            if _color_to_sgr(val, is_bg=True) is None:
                return None
            cur = replace(cur, bg=val)
        elif low.startswith("on_"):
            val = tok[3:]
            if _color_to_sgr(val, is_bg=True) is None:
                return None
            cur = replace(cur, bg=val)
        elif _HEX_RE.match(tok) or low in _NAMED_FG:
            cur = replace(cur, fg=tok)
        else:
            return None
    return cur


def parse_markup(s: str, base_style: Style | None = None) -> list[tuple[str, Style]]:
    """Parse basic inline markup tags like [bold #3b82f6]GIGA[/] into styled runs."""
    base = base_style or DEFAULT_STYLE
    stack: list[Style] = [base]
    runs: list[tuple[str, Style]] = []
    pos = 0

    def _emit(text: str, st: Style) -> None:
        if not text:
            return
        if runs and runs[-1][1] == st:
            runs[-1] = (runs[-1][0] + text, st)
        else:
            runs.append((text, st))

    for m in _TAG_RE.finditer(s):
        start, end = m.span()
        if start > pos:
            _emit(s[pos:start], stack[-1])
        token = m.group(0)
        if token == r"\[":
            _emit("[", stack[-1])
            pos = end
            continue
        inner = m.group(1).strip()
        if inner.startswith("/"):
            if len(stack) > 1:
                stack.pop()
            else:
                _emit(token, stack[-1])
        else:
            updated = _apply_tag_tokens(stack[-1], inner)
            if updated is not None:
                stack.append(updated)
            else:
                _emit(token, stack[-1])
        pos = end

    if pos < len(s):
        _emit(s[pos:], stack[-1])
    return runs
