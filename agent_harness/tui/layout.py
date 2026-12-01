"""Layer 2: Pure-Python two-pass Flexbox layout engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Literal

Dimension = int | str | None
EdgesInput = int | tuple[int, int] | tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class Rect:
    """Computed integer layout rectangle in terminal cell coordinates."""

    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0


def normalize_edges(value: EdgesInput) -> tuple[int, int, int, int]:
    """Normalize int, (v, h), or (top, right, bottom, left) into a 4-tuple."""
    if isinstance(value, int):
        return (value, value, value, value)
    if len(value) == 2:
        v, h = value
        return (v, h, v, h)
    if len(value) == 4:
        return (int(value[0]), int(value[1]), int(value[2]), int(value[3]))
    raise ValueError(f"Invalid edges specification: {value!r}")


def resolve_dimension(value: Dimension, reference: int) -> int | None:
    """Resolve an int or percentage string like '50%' against reference size."""
    if value is None:
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("%"):
            pct = float(s[:-1])
            return max(0, int(round(reference * pct / 100.0)))
        return max(0, int(s))
    return None


def _clamp(val: int, lo: int, hi: int | None) -> int:
    if val < lo:
        val = lo
    if hi is not None and val > hi:
        val = hi
    return max(0, val)


@dataclass(slots=True)
class LayoutStyle:
    """Flexbox style properties for a LayoutNode."""

    direction: Literal["row", "column"] = "column"
    flex_grow: float = 0.0
    flex_shrink: float = 1.0
    flex_basis: Dimension = None
    width: Dimension = None
    height: Dimension = None
    min_width: int = 0
    max_width: int | None = None
    min_height: int = 0
    max_height: int | None = None
    padding: EdgesInput = 0
    margin: EdgesInput = 0
    justify_content: Literal[
        "flex-start", "center", "flex-end", "space-between", "space-around"
    ] = "flex-start"
    align_items: Literal["flex-start", "center", "flex-end", "stretch"] = "stretch"
    flex_wrap: Literal["nowrap", "wrap"] = "nowrap"
    gap: int = 0


MeasureFn = Callable[[int, int], tuple[int, int]]


@dataclass
class LayoutNode:
    """Tree node for Flexbox layout with dirty tracking to skip unchanged subtrees."""

    style: LayoutStyle = field(default_factory=LayoutStyle)
    children: list[LayoutNode] = field(default_factory=list)
    measure_fn: MeasureFn | None = None
    rect: Rect = field(default_factory=Rect)
    dirty: bool = True
    _last_key: tuple[int, int, int, int, int | None, int | None] | None = field(
        default=None, repr=False, compare=False
    )
    _layout_count: int = field(default=0, repr=False, compare=False)

    def mark_dirty(self) -> None:
        self.dirty = True

    def add_child(self, child: LayoutNode) -> None:
        self.children.append(child)
        self.dirty = True


def _measure_intrinsic(node: LayoutNode, avail_w: int, avail_h: int) -> tuple[int, int]:
    """Pass 1: compute intrinsic (width, height) of a node without mutating its final rect."""
    st = node.style
    pt, pr, pb, pl = normalize_edges(st.padding)

    exp_w = resolve_dimension(st.width, avail_w)
    exp_h = resolve_dimension(st.height, avail_h)

    if exp_w is not None and exp_h is not None:
        return (
            _clamp(exp_w, st.min_width, st.max_width),
            _clamp(exp_h, st.min_height, st.max_height),
        )

    inner_avail_w = max(0, (exp_w if exp_w is not None else avail_w) - pl - pr)
    inner_avail_h = max(0, (exp_h if exp_h is not None else avail_h) - pt - pb)

    if node.measure_fn is not None and not node.children:
        mw, mh = node.measure_fn(inner_avail_w, inner_avail_h)
        w = exp_w if exp_w is not None else (mw + pl + pr)
        h = exp_h if exp_h is not None else (mh + pt + pb)
        return (
            _clamp(w, st.min_width, st.max_width),
            _clamp(h, st.min_height, st.max_height),
        )

    if not node.children:
        w = exp_w if exp_w is not None else (pl + pr)
        h = exp_h if exp_h is not None else (pt + pb)
        return (
            _clamp(w, st.min_width, st.max_width),
            _clamp(h, st.min_height, st.max_height),
        )

    is_row = st.direction == "row"
    total_main = 0
    max_cross = 0
    gap = max(0, st.gap)

    for idx, child in enumerate(node.children):
        mt, mr, mb, ml = normalize_edges(child.style.margin)
        cw, ch = _measure_intrinsic(
            child,
            max(0, inner_avail_w - ml - mr),
            max(0, inner_avail_h - mt - mb),
        )
        if is_row:
            total_main += cw + ml + mr + (gap if idx > 0 else 0)
            max_cross = max(max_cross, ch + mt + mb)
        else:
            total_main += ch + mt + mb + (gap if idx > 0 else 0)
            max_cross = max(max_cross, cw + ml + mr)

    if is_row:
        content_w = total_main + pl + pr
        content_h = max_cross + pt + pb
    else:
        content_w = max_cross + pl + pr
        content_h = total_main + pt + pb

    w = exp_w if exp_w is not None else content_w
    h = exp_h if exp_h is not None else content_h
    return (
        _clamp(w, st.min_width, st.max_width),
        _clamp(h, st.min_height, st.max_height),
    )


def _any_descendant_dirty(node: LayoutNode) -> bool:
    if node.dirty:
        return True
    for child in node.children:
        if _any_descendant_dirty(child):
            return True
    return False


def _layout_node(
    node: LayoutNode,
    origin_x: int,
    origin_y: int,
    avail_w: int,
    avail_h: int,
    definite_w: int | None = None,
    definite_h: int | None = None,
) -> Rect:
    """Pass 2: resolve flex lines, distribute space, and position children recursively."""
    key = (origin_x, origin_y, avail_w, avail_h, definite_w, definite_h)
    if not _any_descendant_dirty(node) and node._last_key == key:
        return node.rect

    st = node.style
    pt, pr, pb, pl = normalize_edges(st.padding)

    if definite_w is not None:
        box_w = definite_w
    else:
        exp_w = resolve_dimension(st.width, avail_w)
        if exp_w is not None:
            box_w = _clamp(exp_w, st.min_width, st.max_width)
        else:
            box_w = _clamp(avail_w, st.min_width, st.max_width)

    if definite_h is not None:
        box_h = definite_h
    else:
        exp_h = resolve_dimension(st.height, avail_h)
        if exp_h is not None:
            box_h = _clamp(exp_h, st.min_height, st.max_height)
        else:
            box_h = _clamp(avail_h, st.min_height, st.max_height)

    node.rect = Rect(origin_x, origin_y, box_w, box_h)
    node._layout_count += 1

    if not node.children:
        node.dirty = False
        node._last_key = key
        return node.rect

    inner_x = origin_x + pl
    inner_y = origin_y + pt
    inner_w = max(0, box_w - pl - pr)
    inner_h = max(0, box_h - pt - pb)

    is_row = st.direction == "row"
    inner_main = inner_w if is_row else inner_h
    inner_cross = inner_h if is_row else inner_w
    gap = max(0, st.gap)

    # Measure each child's hypothetical main & cross sizes (Pass 1 per child)
    items: list[dict[str, object]] = []
    for child in node.children:
        cst = child.style
        mt, mr, mb, ml = normalize_edges(cst.margin)
        main_margin_start = ml if is_row else mt
        main_margin_end = mr if is_row else mb
        cross_margin_start = mt if is_row else ml
        cross_margin_end = mb if is_row else mr

        basis_dim = resolve_dimension(cst.flex_basis, inner_main)
        explicit_main = resolve_dimension(cst.width if is_row else cst.height, inner_main)
        explicit_cross = resolve_dimension(cst.height if is_row else cst.width, inner_cross)

        min_main = cst.min_width if is_row else cst.min_height
        max_main = cst.max_width if is_row else cst.max_height
        min_cross = cst.min_height if is_row else cst.min_width
        max_cross = cst.max_height if is_row else cst.max_width

        intr_w, intr_h = _measure_intrinsic(
            child,
            max(0, inner_w - ml - mr),
            max(0, inner_h - mt - mb),
        )
        intr_main = intr_w if is_row else intr_h
        intr_cross = intr_h if is_row else intr_w

        if basis_dim is not None:
            base_main = _clamp(basis_dim, min_main, max_main)
        elif explicit_main is not None:
            base_main = _clamp(explicit_main, min_main, max_main)
        else:
            base_main = _clamp(intr_main, min_main, max_main)

        if explicit_cross is not None:
            base_cross = _clamp(explicit_cross, min_cross, max_cross)
        else:
            base_cross = _clamp(intr_cross, min_cross, max_cross)

        items.append(
            {
                "node": child,
                "base_main": base_main,
                "main": base_main,
                "cross": base_cross,
                "explicit_cross": explicit_cross,
                "min_main": min_main,
                "max_main": max_main,
                "min_cross": min_cross,
                "max_cross": max_cross,
                "m_main_0": main_margin_start,
                "m_main_1": main_margin_end,
                "m_cross_0": cross_margin_start,
                "m_cross_1": cross_margin_end,
                "grow": max(0.0, float(cst.flex_grow)),
                "shrink": max(0.0, float(cst.flex_shrink)),
            }
        )

    # Split into flex lines
    lines: list[list[dict[str, object]]] = []
    if st.flex_wrap == "wrap":
        cur_line: list[dict[str, object]] = []
        cur_used = 0
        for item in items:
            item_span = int(item["base_main"]) + int(item["m_main_0"]) + int(item["m_main_1"])
            needed = item_span + (gap if cur_line else 0)
            if cur_line and cur_used + needed > inner_main:
                lines.append(cur_line)
                cur_line = [item]
                cur_used = item_span
            else:
                cur_line.append(item)
                cur_used += needed
        if cur_line:
            lines.append(cur_line)
    else:
        lines.append(items)

    # Flex grow/shrink distribution per line
    cross_cursor = 0
    single_line = len(lines) == 1 and st.flex_wrap == "nowrap"

    for line in lines:
        n_items = len(line)
        total_gaps = gap * max(0, n_items - 1)
        used_main = total_gaps + sum(
            int(it["base_main"]) + int(it["m_main_0"]) + int(it["m_main_1"]) for it in line
        )
        free_space = inner_main - used_main

        if free_space > 0:
            total_grow = sum(float(it["grow"]) for it in line)
            if total_grow > 0:
                remaining = free_space
                growable = [it for it in line if float(it["grow"]) > 0]
                for idx, it in enumerate(growable):
                    g = float(it["grow"])
                    if idx == len(growable) - 1:
                        add = remaining
                    else:
                        add = int(round(free_space * (g / total_grow)))
                        add = min(add, remaining)
                    new_main = _clamp(
                        int(it["base_main"]) + add,
                        int(it["min_main"]),
                        it["max_main"],  # type: ignore[arg-type]
                    )
                    delta = new_main - int(it["base_main"])
                    it["main"] = new_main
                    remaining -= delta
        elif free_space < 0:
            deficit = -free_space
            weights = [
                float(it["shrink"]) * max(1, int(it["base_main"])) for it in line
            ]
            total_weight = sum(weights)
            if total_weight > 0:
                remaining = deficit
                shrinkable = [(it, w) for it, w in zip(line, weights) if w > 0]
                for idx, (it, w) in enumerate(shrinkable):
                    if idx == len(shrinkable) - 1:
                        sub = remaining
                    else:
                        sub = int(round(deficit * (w / total_weight)))
                        sub = min(sub, remaining)
                    new_main = _clamp(
                        int(it["base_main"]) - sub,
                        int(it["min_main"]),
                        it["max_main"],  # type: ignore[arg-type]
                    )
                    delta = int(it["base_main"]) - new_main
                    it["main"] = new_main
                    remaining -= delta

        # Re-measure cross size for leaf measure_fn nodes whose main width changed (e.g. wrapped text)
        for it in line:
            child: LayoutNode = it["node"]  # type: ignore[assignment]
            if child.measure_fn is not None and not child.children and it["explicit_cross"] is None:
                cpt, cpr, cpb, cpl = normalize_edges(child.style.padding)
                if is_row:
                    mw, mh = child.measure_fn(max(0, int(it["main"]) - cpl - cpr), inner_cross)
                    it["cross"] = _clamp(
                        mh + cpt + cpb,
                        int(it["min_cross"]),
                        it["max_cross"],  # type: ignore[arg-type]
                    )
                else:
                    mw, mh = child.measure_fn(inner_cross, max(0, int(it["main"]) - cpt - cpb))
                    it["cross"] = _clamp(
                        mw + cpl + cpr,
                        int(it["min_cross"]),
                        it["max_cross"],  # type: ignore[arg-type]
                    )

        # Determine line cross size
        if single_line:
            line_cross = inner_cross
        else:
            line_cross = max(
                (int(it["cross"]) + int(it["m_cross_0"]) + int(it["m_cross_1"]) for it in line),
                default=0,
            )

        # Justify-content spacing
        final_used = total_gaps + sum(
            int(it["main"]) + int(it["m_main_0"]) + int(it["m_main_1"]) for it in line
        )
        leftover = max(0, inner_main - final_used)
        jc = st.justify_content

        main_offset = 0
        extra_between = 0
        extra_rem = 0

        if jc == "flex-end":
            main_offset = leftover
        elif jc == "center":
            main_offset = leftover // 2
        elif jc == "space-between" and n_items > 1:
            extra_between, extra_rem = divmod(leftover, n_items - 1)
        elif jc == "space-around" and n_items > 0:
            per_slot = leftover // n_items
            main_offset = per_slot // 2
            extra_between = per_slot
            extra_rem = leftover - (per_slot * n_items)

        main_cursor = main_offset
        for idx, it in enumerate(line):
            child = it["node"]  # type: ignore[assignment]
            m0 = int(it["m_main_0"])
            m1 = int(it["m_main_1"])
            c0 = int(it["m_cross_0"])
            c1 = int(it["m_cross_1"])
            c_main = int(it["main"])
            c_cross = int(it["cross"])

            # Align-items along cross axis
            ai = st.align_items
            if ai == "stretch" and it["explicit_cross"] is None:
                c_cross = _clamp(
                    max(0, line_cross - c0 - c1),
                    int(it["min_cross"]),
                    it["max_cross"],  # type: ignore[arg-type]
                )
                cross_off = c0
            elif ai == "center":
                cross_off = c0 + max(0, (line_cross - (c_cross + c0 + c1)) // 2)
            elif ai == "flex-end":
                cross_off = max(c0, line_cross - c_cross - c1)
            else:
                cross_off = c0

            pos_main = main_cursor + m0
            pos_cross = cross_cursor + cross_off

            if is_row:
                cx = inner_x + pos_main
                cy = inner_y + pos_cross
                cw = c_main
                ch = c_cross
            else:
                cx = inner_x + pos_cross
                cy = inner_y + pos_main
                cw = c_cross
                ch = c_main

            _layout_node(child, cx, cy, cw, ch, definite_w=cw, definite_h=ch)

            main_cursor += m0 + c_main + m1
            if idx < n_items - 1:
                main_cursor += gap + extra_between + (1 if idx < extra_rem else 0)

        cross_cursor += line_cross + (gap if st.flex_wrap == "wrap" else 0)

    node.dirty = False
    node._last_key = key
    return node.rect


def compute_layout(root: LayoutNode, avail_width: int, avail_height: int) -> Rect:
    """Compute Flexbox layout for root within (avail_width, avail_height)."""
    return _layout_node(root, 0, 0, max(0, avail_width), max(0, avail_height))
