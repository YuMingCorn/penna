from __future__ import annotations

import json
import re
from typing import Any, Callable

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def dumps_utf8_safe(obj: Any, default: Callable[[Any], Any] | None = None) -> str:
    text = json.dumps(obj, ensure_ascii=False, default=default)
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def loads_untrusted(text: str | bytes) -> Any:
    try:
        return json.loads(text)
    except RecursionError as e:
        raise ValueError("JSON is nested too deeply") from e
