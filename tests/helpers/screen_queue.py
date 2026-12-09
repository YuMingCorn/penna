"""Helpers moved out of tests/test_screen_queue.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from tests.helpers.screen import Harness


def rendered_rows(h: Harness) -> list[str]:
    """最近一幀畫出來的每一列文字（全形字後面那一格是空字串，所以直接接起來）。"""
    drawn = h.screen.app.renderer.last_rendered_screen
    if drawn is None:
        return []
    size = h.screen.output.get_size()
    return ["".join(drawn.data_buffer[y][x].char for x in range(size.columns)).rstrip() for y in range(size.rows)]


def input_row(h: Harness) -> int:
    """輸入框那一列：最後一個以 > 開頭的列（對話紀錄裡送出過的行也以 > 開頭，但都在輸入框上面）。"""
    return max(i for i, row in enumerate(rendered_rows(h)) if row.startswith(">"))
