"""Tests for Layer 2: Flexbox Layout Engine."""

from __future__ import annotations

from agent_harness.tui.layout import LayoutNode, LayoutStyle, Rect, compute_layout


class TestFlexboxLayout:
    def test_row_flex_grow_and_gap(self) -> None:
        c1 = LayoutNode(LayoutStyle(width=10, height=5))
        c2 = LayoutNode(LayoutStyle(flex_grow=1, height=5))
        c3 = LayoutNode(LayoutStyle(flex_grow=2, height=5))
        root = LayoutNode(
            LayoutStyle(direction="row", gap=2, padding=1),
            children=[c1, c2, c3],
        )
        compute_layout(root, 46, 10)
        # Inner width = 46 - 2 = 44; c1=10, gaps=4 => free = 30 => c2=10, c3=20
        assert root.rect == Rect(0, 0, 46, 10)
        assert c1.rect == Rect(1, 1, 10, 5)
        assert c2.rect == Rect(13, 1, 10, 5)
        assert c3.rect == Rect(25, 1, 20, 5)

    def test_flex_shrink_and_min_width(self) -> None:
        c1 = LayoutNode(LayoutStyle(flex_basis=30, flex_shrink=1, min_width=15, height=2))
        c2 = LayoutNode(LayoutStyle(flex_basis=30, flex_shrink=1, height=2))
        root = LayoutNode(LayoutStyle(direction="row"), children=[c1, c2])
        compute_layout(root, 40, 4)
        assert c1.rect.width == 20
        assert c2.rect.width == 20
        assert c2.rect.x == 20

    def test_percentage_dimensions_and_flex_basis(self) -> None:
        c1 = LayoutNode(LayoutStyle(width="25%", height="50%"))
        c2 = LayoutNode(LayoutStyle(flex_basis="75%", height="100%"))
        root = LayoutNode(LayoutStyle(direction="row"), children=[c1, c2])
        compute_layout(root, 80, 20)
        assert c1.rect == Rect(0, 0, 20, 10)
        assert c2.rect == Rect(20, 0, 60, 20)

    def test_justify_content_modes(self) -> None:
        def run(jc: str) -> list[int]:
            a = LayoutNode(LayoutStyle(width=4, height=2))
            b = LayoutNode(LayoutStyle(width=4, height=2))
            root = LayoutNode(LayoutStyle(direction="row", justify_content=jc), children=[a, b])  # type: ignore[arg-type]
            compute_layout(root, 20, 4)
            return [a.rect.x, b.rect.x]

        assert run("flex-start") == [0, 4]
        assert run("center") == [6, 10]
        assert run("flex-end") == [12, 16]
        assert run("space-between") == [0, 16]
        assert run("space-around") == [3, 13]

    def test_align_items_modes(self) -> None:
        for ai, expected_y, expected_h in [
            ("flex-start", 0, 2),
            ("center", 4, 2),
            ("flex-end", 8, 2),
            ("stretch", 0, 10),
        ]:
            child = LayoutNode(LayoutStyle(width=5, height=None if ai == "stretch" else 2))
            root = LayoutNode(LayoutStyle(direction="row", align_items=ai), children=[child])  # type: ignore[arg-type]
            compute_layout(root, 20, 10)
            assert child.rect.y == expected_y
            assert child.rect.height == expected_h

    def test_flex_wrap(self) -> None:
        children = [LayoutNode(LayoutStyle(width=10, height=3)) for _ in range(3)]
        root = LayoutNode(LayoutStyle(direction="row", flex_wrap="wrap", gap=2), children=children)
        compute_layout(root, 24, 12)
        # Line 1: 10 + 2 + 10 = 22 <= 24; 3rd item wraps to y = 3 + 2 = 5
        assert children[0].rect == Rect(0, 0, 10, 3)
        assert children[1].rect == Rect(12, 0, 10, 3)
        assert children[2].rect == Rect(0, 5, 10, 3)

    def test_measure_fn_and_dirty_flag_skip(self) -> None:
        leaf = LayoutNode(
            LayoutStyle(flex_grow=1),
            measure_fn=lambda w, h: (min(w, 12), 2 if w >= 12 else 4),
        )
        root = LayoutNode(LayoutStyle(direction="column"), children=[leaf])
        compute_layout(root, 20, 10)
        assert leaf.dirty is False
        assert root._layout_count == 1
        assert leaf._layout_count == 1

        # Re-running with same constraints skips recomputation because dirty=False
        compute_layout(root, 20, 10)
        assert root._layout_count == 1
        assert leaf._layout_count == 1

        # Marking leaf dirty triggers recomputation
        leaf.mark_dirty()
        compute_layout(root, 20, 10)
        assert root._layout_count == 2
        assert leaf._layout_count == 2
