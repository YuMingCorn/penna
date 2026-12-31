"""JSON Schema tool argument validation, lossless coercion, and example generation."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import TypeGuard

KNOWN_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
PASSTHROUGH_KEYS = ("$ref", "anyOf", "oneOf", "allOf", "not", "if", "then", "else", "const")
ERROR_VALUE_MAX_CHARS = 60
ERROR_ENUM_MAX_CHOICES = 8
_INT_RX = re.compile(r"[+-]?[0-9]+")
_NUM_RX = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _show(value: object) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (ValueError, RecursionError):
        return f"<{type(value).__name__}>"
    return text if len(text) <= ERROR_VALUE_MAX_CHARS else text[:ERROR_VALUE_MAX_CHARS - 1] + "…"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parsed(text: str, opener: str) -> object:
    s = text.strip()
    if not s.startswith(opener):
        return None
    try:
        return json.loads(s)
    except (ValueError, RecursionError):
        return None


def _coerce_lossless(kind: str, value: object) -> tuple[bool, object]:
    if kind == "string":
        if isinstance(value, str):
            return True, value
    elif kind == "integer":
        if isinstance(value, bool):
            return False, value
        if isinstance(value, int):
            return True, value
        if isinstance(value, float) and value.is_integer():
            return True, int(value)
        if isinstance(value, str):
            s = value.strip()
            if _INT_RX.fullmatch(s):
                return True, int(s)
            if _NUM_RX.fullmatch(s) and math.isfinite(f := float(s)) and f.is_integer():
                return True, int(f)
    elif kind == "number":
        if _is_number(value):
            return True, value
        if isinstance(value, str):
            s = value.strip()
            if _INT_RX.fullmatch(s):
                return True, int(s)
            if _NUM_RX.fullmatch(s) and math.isfinite(f := float(s)):
                return True, f
    elif kind == "boolean":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return True, value.strip().lower() == "true"
    elif kind == "array":
        if isinstance(value, list):
            return True, value
        found = _parsed(value, "[") if isinstance(value, str) else None
        return True, found if isinstance(found, list) else [value]
    elif kind == "object":
        if isinstance(value, dict):
            return True, value
        found = _parsed(value, "{") if isinstance(value, str) else None
        if isinstance(found, dict):
            return True, found
    return False, value


def _is_checkable_schema(schema: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(schema, dict) and not any(k in schema for k in PASSTHROUGH_KEYS)


def _check(schema: object, value: object, path: str, check_items: bool) -> tuple[object, list[str]]:
    if not _is_checkable_schema(schema):
        return value, []
    kind = schema.get("type")
    if value is None:
        if isinstance(kind, str) and kind in KNOWN_TYPES and kind != "null":
            return value, [f"{path}: expected {kind}, received {_show(value)}"]
        return value, []
    if kind is not None and not (isinstance(kind, str) and kind in KNOWN_TYPES):
        return value, []
    if kind is not None:
        try:
            ok, fitted = _coerce_lossless(kind, value)
        except (ValueError, OverflowError, RecursionError):
            ok, fitted = False, value
        if not ok:
            return value, [f"{path}: expected {kind}, received {_show(value)}"]
        value = fitted
    errors: list[str] = []
    items = schema.get("items")
    if kind == "array" and check_items and _is_checkable_schema(items) and isinstance(value, list):
        fitted_items: list[object] = []
        for i, element in enumerate(value):
            element, problems = _check(items, element, f"{path}[{i}]", False)
            fitted_items.append(element)
            errors += problems
        value = fitted_items
    enum = schema.get("enum")
    if isinstance(enum, list) and not any(isinstance(value, bool) == isinstance(e, bool) and value == e for e in enum):
        shown = ", ".join(_show(e) for e in enum[:ERROR_ENUM_MAX_CHOICES]) + (", …" if len(enum) > ERROR_ENUM_MAX_CHOICES else "")
        errors.append(f"{path}: expected one of {shown}, received {_show(value)}")
    return value, errors


def validate_args(schema: Mapping[str, object], args: Mapping[str, object]) -> tuple[dict[str, object], list[str]]:
    if not isinstance(schema, dict) or not isinstance(args, dict):
        return (args if isinstance(args, dict) else dict(args)), []
    props = schema.get("properties")
    props = props if isinstance(props, dict) else {}
    raw_required = schema.get("required")
    required = list(dict.fromkeys(k for k in raw_required if isinstance(k, str))) if isinstance(raw_required, list) else []
    errors: list[str] = []
    missing = [k for k in required if k not in args]
    if missing:
        def named(key: str) -> str:
            kind = props[key].get("type") if isinstance(props.get(key), dict) else None
            return f"{key} ({kind})" if isinstance(kind, str) else key

        errors.append(f"missing required argument(s): {', '.join(named(k) for k in missing)}")
    out = dict(args)
    for key, value in args.items():
        out[key], problems = _check(props.get(key), value, key, True)
        errors += problems
    return out, errors


def _example_value(prop_schema: object) -> object:
    if not isinstance(prop_schema, dict):
        return "..."
    enum = prop_schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if "const" in prop_schema:
        return prop_schema["const"]
    kind = prop_schema.get("type")
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.0
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    if kind == "null":
        return None
    return "..."


def build_example_args(schema: Mapping[str, object], example_args: Mapping[str, object] | None = None) -> dict[str, object]:
    if example_args is not None:
        return dict(example_args)
    if not isinstance(schema, dict):
        return {}
    props = schema.get("properties")
    props = props if isinstance(props, dict) else {}
    required = schema.get("required")
    required_keys = [k for k in required if isinstance(k, str)] if isinstance(required, list) else []
    return {key: _example_value(props.get(key)) for key in required_keys}


def format_example_hint(
    tool_name: str, schema: Mapping[str, object], example_args: Mapping[str, object] | None = None
) -> str:
    example = build_example_args(schema, example_args)
    return f"Valid JSON example for {tool_name}: {json.dumps(example, ensure_ascii=False)}"
