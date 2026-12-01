"""Double-buffered memoryview row-level CellBuffer differ."""

from __future__ import annotations

from dataclasses import dataclass

from .cell import CellBuffer, FLAG_TRAIL, FLAG_WIDE


@dataclass(frozen=True, slots=True)
class Span:
    """Contiguous horizontal run of cells sharing a single style ID on row y."""

    y: int
    x: int
    text: str
    style_id: int
    width: int


def _emit_row_spans(curr: CellBuffer, y: int, spans: list[Span]) -> None:
    """Emit all runs on row y as Spans (used on full redraw or size change)."""
    w = curr.width
    base = y * w
    ch = curr.ch
    st = curr.style
    fl = curr.flags

    x = 0
    while x < w:
        idx = base + x
        if fl[idx] == FLAG_TRAIL:
            x += 1
            continue
        style_id = st[idx]
        start_x = x
        chars: list[str] = []
        span_w = 0
        while x < w:
            i = base + x
            f = fl[i]
            if f == FLAG_TRAIL:
                x += 1
                continue
            if st[i] != style_id:
                break
            cp = ch[i]
            chars.append(chr(cp) if cp else " ")
            if f == FLAG_WIDE:
                span_w += 2
                x += 2
            else:
                span_w += 1
                x += 1
        if chars:
            spans.append(Span(y=y, x=start_x, text="".join(chars), style_id=style_id, width=span_w))


def diff_buffers(
    prev: CellBuffer | None,
    curr: CellBuffer,
    skip_rows: set[int] | None = None,
) -> list[Span]:
    """Compute minimal Span diffs between prev and curr using memoryview row equality."""
    spans: list[Span] = []
    full_redraw = (
        prev is None
        or prev.width != curr.width
        or prev.height != curr.height
    )
    if full_redraw:
        for y in range(curr.height):
            if skip_rows and y in skip_rows:
                continue
            _emit_row_spans(curr, y, spans)
        return spans

    assert prev is not None
    w = curr.width
    p_ch, p_st, p_fl = prev.ch, prev.style, prev.flags
    c_ch, c_st, c_fl = curr.ch, curr.style, curr.flags

    for y in range(curr.height):
        if skip_rows and y in skip_rows:
            continue
        # O(1) C-level memoryview comparison skips unchanged rows immediately.
        p_views = prev.row_bytes(y)
        c_views = curr.row_bytes(y)
        if p_views[0] == c_views[0] and p_views[1] == c_views[1] and p_views[2] == c_views[2]:
            continue

        base = y * w
        x = 0
        while x < w:
            idx = base + x
            if p_ch[idx] == c_ch[idx] and p_st[idx] == c_st[idx] and p_fl[idx] == c_fl[idx]:
                x += 1
                continue

            # If a TRAIL cell changed while its WIDE head did not, back up by 1 to repaint the pair.
            if c_fl[idx] == FLAG_TRAIL and x > 0:
                x -= 1
                idx = base + x

            style_id = c_st[idx]
            start_x = x
            chars: list[str] = []
            span_w = 0
            while x < w:
                i = base + x
                if p_ch[i] == c_ch[i] and p_st[i] == c_st[i] and p_fl[i] == c_fl[i]:
                    # For a wide character, also ensure its TRAIL half is unchanged.
                    if c_fl[i] != FLAG_WIDE or (
                        x + 1 < w
                        and p_ch[i + 1] == c_ch[i + 1]
                        and p_st[i + 1] == c_st[i + 1]
                        and p_fl[i + 1] == c_fl[i + 1]
                    ):
                        break
                f = c_fl[i]
                if f == FLAG_TRAIL:
                    x += 1
                    continue
                if c_st[i] != style_id:
                    break
                cp = c_ch[i]
                chars.append(chr(cp) if cp else " ")
                if f == FLAG_WIDE:
                    span_w += 2
                    x += 2
                else:
                    span_w += 1
                    x += 1

            if chars:
                spans.append(Span(y=y, x=start_x, text="".join(chars), style_id=style_id, width=span_w))

    return spans
