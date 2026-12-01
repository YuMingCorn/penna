"""Layer 4: Host UI components (Box, Text, ScrollBox, Spinner, Dialog, Spacer, GigaHeader)."""

from __future__ import annotations

from typing import Any, Callable

from .cell import CellBuffer
from .layout import (
    LayoutNode,
    LayoutStyle,
    MeasureFn,
    Rect,
    compute_layout,
    normalize_edges,
    resolve_dimension,
)
from .react import Element, Fiber, HostComponent, h
from .style import DEFAULT_STYLE, Style, StylePool, parse_markup
from .textwidth import char_width, slice_to_width, text_width

GIGA_BLUE = "#3b82f6"

GIGA_LOGO = (
    " ██████╗ ",
    "██╔════╝ ",
    "██║  ███╗",
    "██║   ██║",
    "╚██████╔╝",
    " ╚═════╝ ",
)

GIGA_ASCII_LOGO = (
    "  ######  ",
    " ##       ",
    " ##  #### ",
    " ##    ## ",
    "  ######  ",
)

_BORDERS: dict[str, tuple[str, str, str, str, str, str]] = {
    # (tl, h, tr, v, bl, br)
    "single": ("┌", "─", "┐", "│", "└", "┘"),
    "rounded": ("╭", "─", "╮", "│", "╰", "╯"),
}


def _coerce_style(val: Any) -> Style:
    if val is None:
        return DEFAULT_STYLE
    if isinstance(val, Style):
        return val
    if isinstance(val, str):
        return Style(fg=val)
    return DEFAULT_STYLE


def _draw_border(
    buf: CellBuffer,
    x: int,
    y: int,
    w: int,
    h_: int,
    border: str,
    style_id: int,
    title: str = "",
) -> None:
    chars = _BORDERS.get(border)
    if chars is None or w < 2 or h_ < 2:
        return
    tl, horiz, tr, vert, bl, br = chars
    x1 = x + w - 1
    y1 = y + h_ - 1

    buf.set_cell(x, y, tl, style_id)
    buf.set_cell(x1, y, tr, style_id)
    buf.set_cell(x, y1, bl, style_id)
    buf.set_cell(x1, y1, br, style_id)

    for cx in range(x + 1, x1):
        buf.set_cell(cx, y, horiz, style_id)
        buf.set_cell(cx, y1, horiz, style_id)
    for cy in range(y + 1, y1):
        buf.set_cell(x, cy, vert, style_id)
        buf.set_cell(x1, cy, vert, style_id)

    if title and w > 4:
        avail = w - 4
        clipped = slice_to_width(f" {title} ", avail)
        buf.put_text(x + 2, y, clipped, style_id, max_width=avail)


def _layout_style_from_props(props: dict[str, Any], default_direction: str = "column") -> LayoutStyle:
    border = props.get("border", "none")
    pt, pr, pb, pl = normalize_edges(props.get("padding", 0))
    if border in _BORDERS:
        pt += 1
        pr += 1
        pb += 1
        pl += 1
    return LayoutStyle(
        direction=props.get("direction", default_direction),
        flex_grow=float(props.get("flex_grow", 0.0)),
        flex_shrink=float(props.get("flex_shrink", 1.0)),
        flex_basis=props.get("flex_basis"),
        width=props.get("width"),
        height=props.get("height"),
        min_width=int(props.get("min_width", 0)),
        max_width=props.get("max_width"),
        min_height=int(props.get("min_height", 0)),
        max_height=props.get("max_height"),
        padding=(pt, pr, pb, pl),
        margin=props.get("margin", 0),
        justify_content=props.get("justify_content", "flex-start"),
        align_items=props.get("align_items", "stretch"),
        flex_wrap=props.get("flex_wrap", "nowrap"),
        gap=int(props.get("gap", 0)),
    )


class _BoxComponent(HostComponent):
    def __init__(self) -> None:
        super().__init__("Box")

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return _layout_style_from_props(props, default_direction="column")

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        r = fiber.rect
        props = fiber.props
        bg = props.get("bg")
        base_style = _coerce_style(props.get("style"))
        if bg is not None and base_style.bg is None:
            base_style = Style(
                fg=base_style.fg,
                bg=bg,
                bold=base_style.bold,
                dim=base_style.dim,
                italic=base_style.italic,
                underline=base_style.underline,
                inverse=base_style.inverse,
            )
        if base_style != DEFAULT_STYLE:
            sid = style_pool.intern(base_style)
            buf.fill_rect(0, 0, r.width, r.height, " ", sid)

        for child in fiber.children:
            paint_child(child, buf, r.x, r.y)

        border = props.get("border", "none")
        if border in _BORDERS:
            b_style = _coerce_style(props.get("border_style"))
            if base_style.bg is not None and b_style.bg is None:
                b_style = Style(
                    fg=b_style.fg,
                    bg=base_style.bg,
                    bold=b_style.bold,
                    dim=b_style.dim,
                    italic=b_style.italic,
                    underline=b_style.underline,
                    inverse=b_style.inverse,
                )
            b_sid = style_pool.intern(b_style)
            _draw_border(buf, 0, 0, r.width, r.height, border, b_sid, title=str(props.get("title", "")))


def _extract_text(props: dict[str, Any], children: tuple[Any, ...]) -> str:
    if "text" in props and props["text"] is not None:
        return str(props["text"])
    parts = [str(c) for c in children if isinstance(c, (str, int, float))]
    return "".join(parts)


def _wrap_styled_runs(
    runs: list[tuple[str, Style]],
    max_width: int,
    wrap: bool,
) -> list[list[tuple[str, Style]]]:
    """Wrap styled runs into visual lines respecting CJK/wide character widths."""
    if max_width <= 0:
        return [[]]

    lines: list[list[tuple[str, Style]]] = [[]]
    line_w = 0

    def _append_char(ch: str, st: Style) -> None:
        nonlocal line_w
        cw = char_width(ch)
        if wrap and line_w > 0 and line_w + cw > max_width:
            lines.append([])
            line_w = 0
        if not wrap and line_w + cw > max_width:
            return
        cur = lines[-1]
        if cur and cur[-1][1] == st:
            cur[-1] = (cur[-1][0] + ch, st)
        else:
            cur.append((ch, st))
        line_w += cw

    for seg_text, st in runs:
        for ch in seg_text:
            if ch == "\n":
                lines.append([])
                line_w = 0
                continue
            _append_char(ch, st)

    return lines


class _TextComponent(HostComponent):
    def __init__(self) -> None:
        super().__init__("Text")

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return LayoutStyle(
            flex_grow=float(props.get("flex_grow", 0.0)),
            flex_shrink=float(props.get("flex_shrink", 1.0)),
            flex_basis=props.get("flex_basis"),
            width=props.get("width"),
            height=props.get("height"),
            min_width=int(props.get("min_width", 0)),
            max_width=props.get("max_width"),
            min_height=int(props.get("min_height", 0)),
            max_height=props.get("max_height"),
            padding=props.get("padding", 0),
            margin=props.get("margin", 0),
        )

    def make_measure_fn(self, props: dict[str, Any], children: tuple[Any, ...]) -> MeasureFn:
        raw_text = _extract_text(props, children)
        base_style = _coerce_style(props.get("style"))
        use_markup = bool(props.get("markup", False))
        wrap = bool(props.get("wrap", True)) and not bool(props.get("truncate", False))
        runs = parse_markup(raw_text, base_style) if use_markup else [(raw_text, base_style)]
        plain = "".join(t for t, _ in runs)

        def measure(avail_w: int, avail_h: int) -> tuple[int, int]:
            if not plain:
                return (0, 1)
            raw_lines = plain.split("\n")
            if not wrap or avail_w <= 0:
                w = max((text_width(ln) for ln in raw_lines), default=0)
                if avail_w > 0:
                    w = min(w, avail_w)
                return (w, len(raw_lines))
            wrapped = _wrap_styled_runs(runs, max(1, avail_w), wrap=True)
            w = max(
                (sum(text_width(seg) for seg, _ in ln) for ln in wrapped),
                default=0,
            )
            return (min(w, avail_w), max(1, len(wrapped)))

        return measure

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        r = fiber.rect
        props = fiber.props
        raw_text = _extract_text(props, fiber.raw_children)
        base_style = _coerce_style(props.get("style"))
        use_markup = bool(props.get("markup", False))
        truncate = bool(props.get("truncate", False))
        wrap = bool(props.get("wrap", True)) and not truncate
        pt, pr, pb, pl = normalize_edges(props.get("padding", 0))

        inner_w = max(0, r.width - pl - pr)
        inner_h = max(0, r.height - pt - pb)
        if inner_w <= 0 or inner_h <= 0:
            return

        runs = parse_markup(raw_text, base_style) if use_markup else [(raw_text, base_style)]
        wrap_limit = inner_w if wrap else 10**9
        lines = _wrap_styled_runs(runs, wrap_limit, wrap=wrap)

        for row_idx, line_runs in enumerate(lines[:inner_h]):
            total_line_w = sum(text_width(seg) for seg, _ in line_runs)
            needs_ellipsis = truncate and total_line_w > inner_w and inner_w >= 2
            budget = inner_w - 1 if needs_ellipsis else inner_w
            cx = pl
            last_sid = style_pool.intern(base_style)
            for seg_text, st in line_runs:
                remaining = budget - (cx - pl)
                if remaining <= 0:
                    break
                sid = style_pool.intern(st)
                last_sid = sid
                written = buf.put_text(cx, pt + row_idx, seg_text, sid, max_width=remaining)
                cx += written
            if needs_ellipsis:
                buf.put_text(cx, pt + row_idx, "…", last_sid, max_width=1)


def _clear_fiber_buffers(fiber: Fiber) -> None:
    """Recursively clear cached_buffer on a fiber subtree to reclaim memory."""
    fiber.cached_buffer = None
    for child in fiber.children:
        _clear_fiber_buffers(child)


class _ScrollBoxComponent(HostComponent):
    def __init__(self) -> None:
        super().__init__("ScrollBox")

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return _layout_style_from_props(props, default_direction="column")

    def _evict(self, fiber: Fiber, viewport_top: int, viewport_bottom: int) -> int:
        """Evict cached_buffer from offscreen child fibers outside [viewport_top, viewport_bottom)."""
        evicted = 0
        for child in fiber.children:
            cr = child.rect
            child_top = cr.y
            child_bot = cr.y + cr.height
            if child_bot <= viewport_top or child_top >= viewport_bottom:
                if child.cached_buffer is not None:
                    evicted += 1
                _clear_fiber_buffers(child)
        return evicted

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        r = fiber.rect
        props = fiber.props
        border = props.get("border", "none")
        pt, pr, pb, pl = normalize_edges(props.get("padding", 0))
        if border in _BORDERS:
            pt += 1
            pr += 1
            pb += 1
            pl += 1

        inner_w = max(0, r.width - pl - pr)
        inner_h = max(0, r.height - pt - pb)
        scroll_offset = max(0, int(props.get("scroll_offset", 0)))
        gap = max(0, int(props.get("gap", 0)))

        base_style = _coerce_style(props.get("style"))
        bg = props.get("bg")
        if bg is not None and base_style.bg is None:
            base_style = Style(fg=base_style.fg, bg=bg)
        if base_style != DEFAULT_STYLE:
            buf.fill_rect(0, 0, r.width, r.height, " ", style_pool.intern(base_style))

        # Compute virtual vertical positions for children so none are squished by viewport height.
        virtual_y = 0
        for idx, child in enumerate(fiber.children):
            ln = child.layout_node
            if ln is not None:
                # Measure natural height of each child at inner_w
                ch_h = resolve_dimension(ln.style.height, inner_h)
                if ch_h is None:
                    if ln.measure_fn is not None and not ln.children:
                        _, ch_h = ln.measure_fn(inner_w, 10000)
                    else:
                        ch_h = max(1, ln.rect.height)
                ln.mark_dirty()
                compute_layout(ln, inner_w, ch_h)
                # Shift child and its descendants to virtual_y
                dy = virtual_y - ln.rect.y
                _shift_layout_tree(ln, -ln.rect.x, dy)
                virtual_y += ln.rect.height + (gap if idx < len(fiber.children) - 1 else 0)

        viewport_top = scroll_offset
        viewport_bottom = scroll_offset + inner_h

        # Evict offscreen child buffers to bound memory
        self._evict(fiber, viewport_top, viewport_bottom)

        if inner_w > 0 and inner_h > 0:
            viewport_buf = CellBuffer(inner_w, inner_h, style_pool=style_pool)
            if base_style != DEFAULT_STYLE:
                viewport_buf.clear(style_pool.intern(base_style))
            for child in fiber.children:
                cr = child.rect
                if cr.y + cr.height <= viewport_top or cr.y >= viewport_bottom:
                    continue
                paint_child(child, viewport_buf, 0, scroll_offset)
            buf.blit(viewport_buf, pl, pt)

        if border in _BORDERS:
            b_sid = style_pool.intern(_coerce_style(props.get("border_style")))
            _draw_border(buf, 0, 0, r.width, r.height, border, b_sid, title=str(props.get("title", "")))


def _shift_layout_tree(node: LayoutNode, dx: int, dy: int) -> None:
    if dx == 0 and dy == 0:
        return
    r = node.rect
    node.rect = Rect(r.x + dx, r.y + dy, r.width, r.height)
    for child in node.children:
        _shift_layout_tree(child, dx, dy)


class _DialogComponent(HostComponent):
    def __init__(self) -> None:
        super().__init__("Dialog")

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return LayoutStyle(
            direction="column",
            width=props.get("overlay_width", "100%"),
            height=props.get("overlay_height", "100%"),
            justify_content="center",
            align_items="center",
        )

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        r = fiber.rect
        props = fiber.props
        border = props.get("border", "rounded")
        title = str(props.get("title", ""))
        pad = normalize_edges(props.get("padding", 1))
        border_inset = 1 if border in _BORDERS else 0

        mw = resolve_dimension(props.get("width", min(50, max(10, r.width - 4))), r.width) or min(50, r.width)
        mh = resolve_dimension(props.get("height", min(10, max(5, r.height - 2))), r.height) or min(10, r.height)
        mw = min(mw, r.width)
        mh = min(mh, r.height)

        mx = max(0, (r.width - mw) // 2)
        my = max(0, (r.height - mh) // 2)

        bg_style = _coerce_style(props.get("style"))
        bg = props.get("bg")
        if bg is not None and bg_style.bg is None:
            bg_style = Style(fg=bg_style.fg, bg=bg)
        bg_sid = style_pool.intern(bg_style)
        buf.fill_rect(mx, my, mw, mh, " ", bg_sid)

        inner_x = mx + border_inset + pad[3]
        inner_y = my + border_inset + pad[0]
        inner_w = max(0, mw - 2 * border_inset - pad[1] - pad[3])
        inner_h = max(0, mh - 2 * border_inset - pad[0] - pad[2])

        if inner_w > 0 and inner_h > 0 and fiber.children:
            inner_buf = CellBuffer(inner_w, inner_h, style_pool=style_pool)
            if bg_style != DEFAULT_STYLE:
                inner_buf.clear(bg_sid)
            cy = 0
            for child in fiber.children:
                ln = child.layout_node
                if ln is not None:
                    ln.mark_dirty()
                    compute_layout(ln, inner_w, max(1, inner_h - cy))
                    _shift_layout_tree(ln, -ln.rect.x, cy - ln.rect.y)
                    paint_child(child, inner_buf, 0, 0)
                    cy += ln.rect.height
            buf.blit(inner_buf, inner_x, inner_y)

        if border in _BORDERS:
            b_style = _coerce_style(props.get("border_style", GIGA_BLUE))
            if bg_style.bg is not None and b_style.bg is None:
                b_style = Style(fg=b_style.fg, bg=bg_style.bg, bold=b_style.bold)
            _draw_border(buf, mx, my, mw, mh, border, style_pool.intern(b_style), title=title)


class _SpacerComponent(HostComponent):
    def __init__(self) -> None:
        super().__init__("Spacer")

    def build_layout_style(self, props: dict[str, Any], children: tuple[Any, ...]) -> LayoutStyle:
        return LayoutStyle(
            flex_grow=float(props.get("flex_grow", 1.0)),
            flex_shrink=float(props.get("flex_shrink", 1.0)),
            min_width=int(props.get("min_width", 0)),
            min_height=int(props.get("min_height", 0)),
        )

    def paint(
        self,
        fiber: Fiber,
        buf: CellBuffer,
        style_pool: StylePool,
        paint_child: Callable[[Fiber, CellBuffer, int, int], None],
    ) -> None:
        return


Box = _BoxComponent()
Text = _TextComponent()
ScrollBox = _ScrollBoxComponent()
Dialog = _DialogComponent()
Spacer = _SpacerComponent()

DEFAULT_SPINNER_FRAMES: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def Spinner(props: dict[str, Any]) -> Element:
    """Frame-based spinner component driven by props['frame']."""
    frames = props.get("frames") or DEFAULT_SPINNER_FRAMES
    frame_idx = int(props.get("frame", 0)) % len(frames)
    glyph = frames[frame_idx]
    label = str(props.get("label", ""))
    style = props.get("style", Style(fg=GIGA_BLUE, bold=True))
    text = f"{glyph} {label}" if label else glyph
    return h(Text, {"text": text, "style": style, "wrap": False})


def GigaHeader(props: dict[str, Any]) -> Element:
    """GIGA_Harness header with big blue (#3b82f6) G logo and model/mode metadata."""
    model = str(props.get("model", "unknown"))
    mode = str(props.get("mode", "default"))
    version = str(props.get("version", ""))
    workdir = str(props.get("workdir", ""))
    session_id = str(props.get("session_id", ""))
    use_ascii = bool(props.get("ascii_logo", False))

    logo_lines = GIGA_ASCII_LOGO if use_ascii else GIGA_LOGO
    logo_style = Style(fg=GIGA_BLUE, bold=True)
    title_text = f"GIGA_Harness  v{version}" if version else "GIGA_Harness"

    meta_children: list[Element] = [
        h(Text, {"text": title_text, "style": Style(fg=GIGA_BLUE, bold=True), "wrap": False}),
        h(Text, {"text": f"Model: {model}", "wrap": False}),
        h(Text, {"text": f"Mode:  {mode}", "wrap": False}),
    ]
    if workdir:
        meta_children.append(h(Text, {"text": f"Dir:   {workdir}", "style": Style(dim=True), "wrap": False}))
    if session_id:
        meta_children.append(h(Text, {"text": f"Sess:  {session_id}", "style": Style(dim=True), "wrap": False}))

    return h(
        Box,
        {
            "direction": "row",
            "border": props.get("border", "rounded"),
            "border_style": Style(fg=GIGA_BLUE),
            "padding": (0, 1, 0, 1),
            "gap": 2,
            "align_items": "center",
        },
        h(Text, {"text": "\n".join(logo_lines), "style": logo_style, "wrap": False}),
        h(Box, {"direction": "column", "flex_grow": 1}, *meta_children),
    )
