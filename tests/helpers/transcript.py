"""Helpers moved out of tests/test_transcript.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations


def norm(row) -> tuple:
    """合併相鄰同樣式的片段、丟掉空片段：增量換行和一次換行切片段的方式不同，內容要一樣。"""
    out: list[tuple[str, str]] = []
    for style, text in row:
        if not text:
            continue
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + text)
        else:
            out.append((style, text))
    return tuple(out)
