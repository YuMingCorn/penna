from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def dumps_utf8_safe(obj: Any, default: Callable[[Any], Any] | None = None) -> str:
    text = json.dumps(obj, ensure_ascii=False, default=default)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)
    return text


_MAX_JSON_DEPTH = 900


def _bracket_count(text: str | bytes) -> int:
    if isinstance(text, bytes):
        return text.count(b"[") + text.count(b"{")
    return text.count("[") + text.count("{")


def _check_depth(root: object, max_depth: int = _MAX_JSON_DEPTH) -> None:
    if not isinstance(root, (dict, list)):
        return
    if max_depth < 1:
        raise ValueError("JSON is nested too deeply")
    stack: list[tuple[dict[object, object] | list[object], int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        next_depth = depth + 1
        children = node.values() if isinstance(node, dict) else node
        for child in children:
            if isinstance(child, (dict, list)):
                if next_depth > max_depth:
                    raise ValueError("JSON is nested too deeply")
                stack.append((child, next_depth))


def loads_untrusted(text: str | bytes) -> Any:
    try:
        value = json.loads(text)
    except RecursionError as e:
        raise ValueError("JSON is nested too deeply") from e
    if _bracket_count(text) > _MAX_JSON_DEPTH:
        _check_depth(value, _MAX_JSON_DEPTH)
    return value
