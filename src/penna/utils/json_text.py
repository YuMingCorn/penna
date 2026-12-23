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


_BRACKETS_NEEDED_FOR_DEEP_NESTING = 900


def _bracket_count(text: str | bytes) -> int:
    if isinstance(text, bytes):
        return text.count(b"[") + text.count(b"{")
    return text.count("[") + text.count("{")


def loads_untrusted(text: str | bytes) -> Any:
    try:
        value = json.loads(text)
        if len(text) > _BRACKETS_NEEDED_FOR_DEEP_NESTING and _bracket_count(text) > _BRACKETS_NEEDED_FOR_DEEP_NESTING:
            json.dumps(value)
        return value
    except RecursionError as e:
        raise ValueError("JSON is nested too deeply") from e
