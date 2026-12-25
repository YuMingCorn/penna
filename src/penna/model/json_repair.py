"""Pure-Python repair parser for malformed or fenced JSON tool arguments."""

from __future__ import annotations

import json
import re

from penna.utils.json_text import loads_untrusted

_FENCE_RX = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.S | re.I)
_TRAILING_COMMA_RX = re.compile(r",\s*([}\]])")


def repair_tool_json(raw: str) -> dict[str, object]:
    """Parse a JSON object string, recovering from markdown fences, trailing commas, and extra text."""
    s = (raw or "").strip()
    if not s:
        return {}
    last_err: Exception | None = None
    try:
        parsed: object = loads_untrusted(s)
        if isinstance(parsed, str):
            parsed = loads_untrusted(parsed)
        if isinstance(parsed, dict):
            return parsed
        last_err = ValueError("arguments must be a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        last_err = e

    candidates: list[str] = []
    m = _FENCE_RX.match(s)
    if m:
        candidates.append(m.group(1).strip())
    for cand in (s, *candidates):
        cleaned = _TRAILING_COMMA_RX.sub(r"\1", cand)
        if cleaned != cand:
            candidates.append(cleaned)
    first_brace = s.find("{")
    last_brace = s.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        sub = s[first_brace:last_brace + 1]
        candidates.append(sub)
        candidates.append(_TRAILING_COMMA_RX.sub(r"\1", sub))

    for cand in candidates:
        try:
            parsed = loads_untrusted(cand)
            if isinstance(parsed, str):
                parsed = loads_untrusted(parsed)
            if isinstance(parsed, dict):
                return parsed
            last_err = ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            last_err = e
    raise last_err or ValueError("arguments must be a JSON object")


__all__ = ["repair_tool_json"]
