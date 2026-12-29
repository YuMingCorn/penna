"""Incremental splitter separating inline think tag blocks from response text."""

from __future__ import annotations

OPEN, CLOSE = "<think>", "</think>"


class ThinkSplitter:
    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buf += text
        out: list[tuple[str, str]] = []
        while True:
            tag = CLOSE if self.in_think else OPEN
            i = self._buf.find(tag)
            orphan = -1 if self.in_think else self._buf.find(CLOSE)
            # 不在思考中卻遇到孤立的 </think>（部分 Qwen 模板只輸出結尾標籤）：丟掉
            if orphan >= 0 and (i < 0 or orphan < i):
                self._emit(out, self._buf[:orphan])
                self._buf = self._buf[orphan + len(CLOSE):]
                continue
            if i >= 0:
                self._emit(out, self._buf[:i])
                self._buf = self._buf[i + len(tag):]
                self.in_think = not self.in_think
                continue
            keep = _trailing_tag_prefix_len(self._buf, tag)
            if not self.in_think:
                keep = max(keep, _trailing_tag_prefix_len(self._buf, CLOSE))
            self._emit(out, self._buf[: len(self._buf) - keep])
            self._buf = self._buf[len(self._buf) - keep:]
            return out

    def flush(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self._emit(out, self._buf)
        self._buf = ""
        return out

    def _emit(self, out: list[tuple[str, str]], text: str) -> None:
        if text:
            out.append(("thinking" if self.in_think else "text", text))


def _trailing_tag_prefix_len(s: str, tag: str) -> int:
    for n in range(min(len(s), len(tag) - 1), 0, -1):
        if s.endswith(tag[:n]):
            return n
    return 0
