"""Unicode display-width utilities for terminal rasterization."""

from __future__ import annotations

from rich.cells import cell_len, get_character_cell_size


def char_width(ch: str) -> int:
    """Return terminal cell width of a single Unicode character (0, 1, or 2)."""
    if not ch:
        return 0
    return get_character_cell_size(ch[0])


def text_width(s: str) -> int:
    """Return total terminal display width of string s."""
    return cell_len(s)


def slice_to_width(s: str, max_width: int) -> str:
    """Return the longest prefix of s whose display width does not exceed max_width."""
    if max_width <= 0 or not s:
        return ""
    out: list[str] = []
    used = 0
    for ch in s:
        w = char_width(ch)
        if w == 0:
            if out or used < max_width:
                out.append(ch)
            continue
        if used + w > max_width:
            break
        out.append(ch)
        used += w
    return "".join(out)
