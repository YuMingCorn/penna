"""Behavioral tests for JSON fast paths, iterative depth checks, and bounded glyph cache."""

from __future__ import annotations

import json

import pytest

from penna.cli.render import primitives
from penna.model.client import repair_tool_json
from penna.utils.json_text import _MAX_JSON_DEPTH, loads_untrusted


def test_loads_untrusted_accepts_large_flat_json() -> None:
    payload = [{"i": i, "k": f"v{i}"} for i in range(2500)]
    raw_str = json.dumps(payload)
    assert len(loads_untrusted(raw_str)) == 2500
    assert len(loads_untrusted(raw_str.encode("utf-8"))) == 2500


@pytest.mark.parametrize("depth", [_MAX_JSON_DEPTH + 1, _MAX_JSON_DEPTH + 50, 1500])
def test_loads_untrusted_rejects_deeply_nested_arrays(depth: int) -> None:
    raw = "[" * depth + "0" + "]" * depth
    with pytest.raises(ValueError, match="nested too deeply"):
        loads_untrusted(raw)


def test_loads_untrusted_rejects_deeply_nested_dicts_and_allows_limit() -> None:
    depth_ok = _MAX_JSON_DEPTH
    raw_ok = '{"a":' * depth_ok + "1" + "}" * depth_ok
    assert isinstance(loads_untrusted(raw_ok), dict)

    depth_bad = _MAX_JSON_DEPTH + 1
    raw_bad = '{"a":' * depth_bad + "1" + "}" * depth_bad
    with pytest.raises(ValueError, match="nested too deeply"):
        loads_untrusted(raw_bad)


def test_loads_untrusted_handles_scalars_and_invalid_json() -> None:
    assert loads_untrusted("42") == 42
    assert loads_untrusted('"hello"') == "hello"
    assert loads_untrusted("null") is None
    with pytest.raises(json.JSONDecodeError):
        loads_untrusted("{broken")


def test_repair_tool_json_fast_path_and_fallbacks() -> None:
    assert repair_tool_json("") == {}
    assert repair_tool_json("   \n ") == {}
    assert repair_tool_json('{"a": 1, "b": "x"}') == {"a": 1, "b": "x"}
    assert repair_tool_json(json.dumps('{"a": 2}')) == {"a": 2}
    assert repair_tool_json('```json\n{"a": 3,}\n```') == {"a": 3}
    assert repair_tool_json('prefix {"a": 4,} suffix') == {"a": 4}
    assert repair_tool_json('```json\n{"a": 5}\n```') == {"a": 5}


@pytest.mark.parametrize("bad", ["[1, 2, 3]", "123", "true"])
def test_repair_tool_json_rejects_non_object_json(bad: str) -> None:
    with pytest.raises(ValueError, match="arguments must be a JSON object"):
        repair_tool_json(bad)


def test_repair_tool_json_raises_decode_error_on_invalid_input() -> None:
    with pytest.raises(json.JSONDecodeError):
        repair_tool_json("not json at all")
    with pytest.raises(json.JSONDecodeError):
        repair_tool_json('"plain string"')


def test_safe_and_can_print_encoding_fallbacks_and_edge_cases() -> None:
    assert primitives.safe("utf-8", "") == ""
    assert primitives.safe("utf-8", "hello") == "hello"
    assert primitives.safe("utf-8", "狀態列：完成 ⏺") == "狀態列：完成 ⏺"
    assert primitives.safe("utf-8", "a\ud800b") == "a?b"
    assert primitives.can_print("utf-8", "\ud800") is False
    assert primitives.can_print("utf-8", "") is True
    assert primitives.can_print("UTF_8", "⏺") is True

    assert primitives.safe("cp1252", "a → b ⚠") == "a -> b !"
    assert primitives.safe("ascii", "⚠ ok · done") == "! ok . done"

    assert primitives.can_print("nonexistent-encoding-xyz", "") is False
    assert primitives.can_print("nonexistent-encoding-xyz", "a") is False
    assert primitives.safe("nonexistent-encoding-xyz", "ab") == "??"
    assert primitives.safe("nonexistent-encoding-xyz", "") == ""


def test_safe_does_not_leak_cache_across_unique_strings() -> None:
    primitives._can_print_char.cache_clear()
    primitives._encoding_kind.cache_clear()

    for i in range(10_000):
        assert primitives.safe("utf-8", f"status-line-{i}-完成") == f"status-line-{i}-完成"
        assert primitives.safe("ascii", f"ascii-line-{i}") == f"ascii-line-{i}"
        primitives.safe("cp1252", f"row-{i}-→-⚠")

    assert primitives._can_print_char.cache_info().currsize <= 4096
    assert primitives._encoding_kind.cache_info().currsize <= 32
