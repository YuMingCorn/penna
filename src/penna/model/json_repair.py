"""Pure-Python repair parser for malformed or fenced JSON tool arguments, structured replies, and inline tool calls."""

from __future__ import annotations

import json
import re

from penna.utils.json_text import loads_untrusted

_FENCE_RX = re.compile(r"```(?:json)?\s*\n?(.*?)\n?\s*```", re.S | re.I)
_TRAILING_COMMA_RX = re.compile(r",\s*([}\]])")
_INLINE_TOOL_CALL_RX = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)
UNNAMED_INLINE_CALL = "tool_call"
_INLINE_NAME_RX = re.compile(r'"name"\s*:\s*"([A-Za-z0-9_-]{1,64})"')


def _json_candidates(raw: str) -> list[str]:
    candidates: list[str] = [raw]
    for match in _FENCE_RX.finditer(raw):
        body = match.group(1).strip()
        if body:
            candidates.append(body)
    spans: list[tuple[int, str]] = []
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start, end = raw.find(open_ch), raw.rfind(close_ch)
        if start != -1 and end > start:
            spans.append((start, raw[start:end + 1]))
    for _, sub in sorted(spans, key=lambda item: item[0]):
        candidates.append(sub)
    for cand in list(candidates):
        cleaned = _TRAILING_COMMA_RX.sub(r"\1", cand)
        if cleaned != cand:
            candidates.append(cleaned)
    return candidates


def extract_json_value(raw: str) -> object:
    """Extract any JSON value (object, array, primitive) from raw text with fence/comma recovery."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("empty model reply; expected JSON")
    last_err: Exception | None = None
    for cand in _json_candidates(s):
        try:
            parsed: object = loads_untrusted(cand)
            if isinstance(parsed, str):
                try:
                    nested: object = loads_untrusted(parsed)
                except (json.JSONDecodeError, ValueError):
                    return parsed
                if isinstance(nested, (dict, list)):
                    return nested
            return parsed
        except (json.JSONDecodeError, ValueError) as exc:
            last_err = exc
    raise last_err or ValueError("no valid JSON found in model reply")


def repair_tool_json(raw: str) -> dict[str, object]:
    """Parse a JSON object string, recovering from markdown fences, trailing commas, and extra text."""
    s = (raw or "").strip()
    if not s:
        return {}
    last_err: Exception | None = None
    for cand in _json_candidates(s):
        try:
            parsed: object = loads_untrusted(cand)
            if isinstance(parsed, str):
                parsed = loads_untrusted(parsed)
            if isinstance(parsed, dict):
                return parsed
            last_err = ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as exc:
            last_err = exc
    raise last_err or ValueError("arguments must be a JSON object")


def _inline_arguments_text(arguments: object) -> str:
    if arguments is None:
        return "{}"
    if isinstance(arguments, str):
        try:
            return json.dumps(repair_tool_json(arguments), ensure_ascii=False)
        except (json.JSONDecodeError, ValueError):
            return arguments
    return json.dumps(arguments, ensure_ascii=False)


def extract_inline_tool_calls(text: str) -> list[tuple[str, str]]:
    """Extract `<tool_call>...</tool_call>` blocks emitted as plain text by weak models."""
    if "<tool_call>" not in (text or "").lower():
        return []
    out: list[tuple[str, str]] = []
    for match in _INLINE_TOOL_CALL_RX.finditer(text):
        body = match.group(1).strip()
        try:
            obj = repair_tool_json(body)
        except (json.JSONDecodeError, ValueError):
            named = _INLINE_NAME_RX.search(body)
            out.append((named[1] if named else UNNAMED_INLINE_CALL, body))
            continue
        name = str(obj.get("name") or "").strip()
        if not name:
            out.append((UNNAMED_INLINE_CALL, body))
            continue
        out.append((name, _inline_arguments_text(obj["arguments"] if "arguments" in obj else obj.get("parameters"))))
    return out


__all__ = ["UNNAMED_INLINE_CALL", "extract_inline_tool_calls", "extract_json_value", "repair_tool_json"]
