"""UTF-8 surrogate-safe JSON serialization and depth-guarded JSON parsing."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def dumps_utf8_safe(obj: object, default: Callable[[object], object] | None = None) -> str:
    text = json.dumps(obj, ensure_ascii=False, default=default)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)
    return text


_BRACKETS_NEEDED_FOR_DEEP_NESTING = 900
_MAX_JSON_DEPTH = 900


def _bracket_count(text: str | bytes) -> int:
    if isinstance(text, bytes):
        return text.count(b"[") + text.count(b"{")
    return text.count("[") + text.count("{")


def _check_max_depth(value: object, max_depth: int = _MAX_JSON_DEPTH) -> None:
    _dict = dict
    _list = list
    _type = type
    top_items: Iterable[object]
    if isinstance(value, list):
        top_items = value
    elif isinstance(value, dict):
        top_items = value.values()
    else:
        return
    stack: list[tuple[object, int]] = []
    pop = stack.pop
    append = stack.append
    for top_item in top_items:
        t = _type(top_item)
        if t is not _dict and t is not _list:
            continue
        if 2 > max_depth:
            raise ValueError("JSON is nested too deeply")
        if isinstance(top_item, dict):
            for v in top_item.values():
                vt = _type(v)
                if vt is _dict or vt is _list:
                    if 3 > max_depth:
                        raise ValueError("JSON is nested too deeply")
                    append((v, 3))
        elif isinstance(top_item, list):
            for v in top_item:
                vt = _type(v)
                if vt is _dict or vt is _list:
                    if 3 > max_depth:
                        raise ValueError("JSON is nested too deeply")
                    append((v, 3))
        while stack:
            node, depth = pop()
            next_depth = depth + 1
            if isinstance(node, list):
                for item in node:
                    it = _type(item)
                    if it is _dict or it is _list:
                        if next_depth > max_depth:
                            raise ValueError("JSON is nested too deeply")
                        append((item, next_depth))
            elif isinstance(node, dict):
                for item in node.values():
                    it = _type(item)
                    if it is _dict or it is _list:
                        if next_depth > max_depth:
                            raise ValueError("JSON is nested too deeply")
                        append((item, next_depth))


def loads_untrusted(text: str | bytes) -> object:
    try:
        value: object = json.loads(text)
        if len(text) > _BRACKETS_NEEDED_FOR_DEEP_NESTING and _bracket_count(text) > _BRACKETS_NEEDED_FOR_DEEP_NESTING:
            _check_max_depth(value)
        return value
    except RecursionError as e:
        raise ValueError("JSON is nested too deeply") from e
