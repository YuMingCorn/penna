"""Hypothesis property-based tests for mined bug classes (Pass 1 /forge props).

Active sections (dead stubs already covered elsewhere removed):
1.  1ce06bb  src/penna/utils/observability.py  scrub termination, JSON, redaction
2.  fix      src/penna/context/session.py      safe_tool_arguments dict-JSON & verbatim object
3.  fix      src/penna/runtime/executor.py     CallBreaker repeat-loop bound, circuit open & resets
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.context.session import safe_tool_arguments
from penna.runtime.executor import CallBreaker
from penna.utils.observability import _MAX_DEPTH, scrub

PROPS = settings(
    max_examples=40,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


# ===========================================================================
# 1. 1ce06bb: scrub (src/penna/utils/observability.py)
# ===========================================================================

_SECRET_TOKEN_BODY = st.text(
    alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    min_size=12,
    max_size=20,
).filter(lambda s: any(c.isdigit() or c.isupper() for c in s))


@st.composite
def _secret_sample(draw: st.DrawFn) -> tuple[str, str]:
    """Return (formatted_text_containing_secret, sensitive_payload_that_must_vanish)."""
    body = draw(_SECRET_TOKEN_BODY)
    kind = draw(st.sampled_from(["sk", "ghp", "akia", "bearer", "url", "kv"]))
    if kind == "sk":
        return f"key sk-{body} ok", body
    if kind == "ghp":
        return f"tok ghp_{body} ok", body
    if kind == "akia":
        aws_body = draw(st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=16, max_size=16))
        return f"aws AKIA{aws_body} end", aws_body
    if kind == "bearer":
        return f"Authorization: Bearer {body}", body
    if kind == "url":
        return f"https://admin:{body}@db.internal/app", body
    return f"api_key={body} done", body


class _OpaqueObj:
    def __init__(self, payload: str) -> None:
        self.payload = payload

    def __str__(self) -> str:
        return f"OpaqueObj({self.payload})"

    def __repr__(self) -> str:
        return f"OpaqueObj({self.payload!r})"


@st.composite
def _deep_or_non_json_value(draw: st.DrawFn) -> tuple[Any, list[str]]:
    secrets: list[str] = []

    def make_leaf() -> Any:
        choice = draw(st.integers(0, 7))
        if choice == 0:
            s, payload = draw(_secret_sample())
            secrets.append(payload)
            return s
        if choice == 1:
            s, payload = draw(_secret_sample())
            secrets.append(payload)
            return _OpaqueObj(s)
        if choice == 2:
            return draw(st.one_of(st.none(), st.booleans(), st.integers(-10_000, 10_000)))
        if choice == 3:
            return draw(st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False))
        if choice == 4:
            return Path(f"C:/tmp/{draw(st.text(alphabet='abc123_', min_size=1, max_size=8))}")
        if choice == 5:
            return frozenset({draw(st.integers(0, 5)), draw(st.text(alphabet="xyz", min_size=1, max_size=4))})
        if choice == 6:
            return (draw(st.integers(0, 9)), draw(st.text(alphabet="abc", max_size=5)))
        return b"raw-bytes"

    def build(depth: int) -> Any:
        if depth <= 0 or draw(st.booleans()):
            return make_leaf()
        kind = draw(st.sampled_from(["dict", "list", "tuple", "set"]))
        if kind == "dict":
            d: dict[Any, Any] = {}
            for _ in range(draw(st.integers(1, 3))):
                if draw(st.booleans()):
                    k_text, payload = draw(_secret_sample())
                    secrets.append(payload)
                    k: Any = k_text
                else:
                    k = draw(st.one_of(st.integers(0, 10), st.text(alphabet="abcd_", min_size=1, max_size=5)))
                d[k] = build(depth - 1)
            return d
        if kind == "list":
            return [build(depth - 1) for _ in range(draw(st.integers(1, 3)))]
        if kind == "tuple":
            return tuple(build(depth - 1) for _ in range(draw(st.integers(1, 3))))
        return {draw(st.integers(0, 5)), draw(st.text(alphabet="abc", min_size=1, max_size=4))}

    depth = draw(st.integers(1, _MAX_DEPTH + 4))
    val = build(depth)

    # Optionally inject a genuine reference cycle (self-referential list or dict)
    cycle_mode = draw(st.sampled_from(["none", "list_cycle", "dict_cycle", "mutual_cycle"]))
    if cycle_mode == "list_cycle":
        cyc_list: list[Any] = [val]
        cyc_list.append(cyc_list)
        val = cyc_list
    elif cycle_mode == "dict_cycle":
        cyc_dict: dict[str, Any] = {"inner": val}
        cyc_dict["self"] = cyc_dict
        val = cyc_dict
    elif cycle_mode == "mutual_cycle":
        a: dict[str, Any] = {"v": val}
        b: list[Any] = [a]
        a["b"] = b
        val = a

    return val, secrets


@PROPS
@given(case=_deep_or_non_json_value())
def test_prop_scrub_terminates_returns_strict_json_and_redacts_secrets(case: tuple[Any, list[str]]) -> None:
    value, secrets = case
    cleaned = scrub(value)
    serialized = json.dumps(cleaned, allow_nan=False)
    roundtripped = json.loads(serialized)
    assert roundtripped == cleaned or isinstance(roundtripped, (dict, list, str, int, float, bool, type(None)))
    for payload in secrets:
        assert payload not in serialized


# ===========================================================================
# 2. Trace-forensics fix: safe_tool_arguments (src/penna/context/session.py)
# ===========================================================================

_JSON_SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-10_000, 10_000),
    st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=24),
)

_JSON_OBJ = st.dictionaries(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=1, max_size=10),
    st.one_of(_JSON_SCALAR, st.lists(_JSON_SCALAR, max_size=3)),
    max_size=5,
)


@PROPS
@given(obj=_JSON_OBJ, indent=st.sampled_from([None, 0, 2]))
def test_prop_safe_tool_arguments_preserves_valid_dict_json_verbatim(obj: dict[str, Any], indent: int | None) -> None:
    raw = json.dumps(obj, indent=indent, ensure_ascii=False)
    out = safe_tool_arguments(raw)
    assert out == raw
    assert isinstance(json.loads(out), dict)


@PROPS
@given(
    raw=st.one_of(
        st.none(),
        st.text(alphabet=" \t\r\n", max_size=8),
        st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=80),
        st.integers(-100, 100),
        st.lists(st.integers(0, 5), max_size=4),
        st.booleans(),
    )
)
def test_prop_safe_tool_arguments_always_decodes_to_json_dict(raw: Any) -> None:
    out = safe_tool_arguments(raw)
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        assert out == "{}"


@PROPS
@given(pad=st.integers(4100, 4600), bad=st.booleans())
def test_prop_safe_tool_arguments_handles_uncached_large_strings(pad: int, bad: bool) -> None:
    payload = "x" * pad
    raw = f'{{"content": "{payload}"}}' if not bad else f"not-json-{payload}"
    out = safe_tool_arguments(raw)
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    if not bad:
        assert out == raw
    else:
        assert parsed == {"_raw": raw}


# ===========================================================================
# 3. Trace-forensics fix: CallBreaker (src/penna/runtime/executor.py)
# ===========================================================================

_TOOL_NAMES = st.sampled_from(["Bash", "Read", "Edit", "Grep", "Write"])
_ARG_DICT = st.dictionaries(
    st.sampled_from(["command", "path", "pattern", "content", "offset"]),
    st.one_of(
        st.text(alphabet="abc123/_- ", max_size=16),
        st.integers(0, 50),
        st.booleans(),
    ),
    min_size=1,
    max_size=4,
)


@PROPS
@given(name=_TOOL_NAMES, args=_ARG_DICT)
def test_prop_call_breaker_key_canonicalizes_argument_order(name: str, args: dict[str, Any]) -> None:
    items = list(args.items())
    reversed_args = dict(reversed(items))
    assert CallBreaker.key(name, args, '{"ignored":1}') == CallBreaker.key(name, reversed_args, '{"ignored":2}')
    assert CallBreaker.key(name, None, "raw-a") != CallBreaker.key(name, None, "raw-b")


@PROPS
@given(
    limit=st.integers(1, 6),
    repeat_loop_limit=st.integers(0, 7),
    output_a=st.text(alphabet="abcdef012345 \n", min_size=1, max_size=40),
    output_b=st.text(alphabet="abcdef012345 \n", min_size=1, max_size=40),
)
def test_prop_call_breaker_repeat_loop_bound_and_resets(
    limit: int,
    repeat_loop_limit: int,
    output_a: str,
    output_b: str,
) -> None:
    br = CallBreaker(limit=limit, repeat_loop_limit=repeat_loop_limit)
    eff_loop = repeat_loop_limit if repeat_loop_limit > 0 else max(4, limit + 1)
    k1 = CallBreaker.key("Bash", {"command": "git status"}, "")
    k2 = CallBreaker.key("Bash", {"command": "git diff"}, "")

    for i in range(eff_loop):
        assert not br.is_looping(k1)
        br.record(k1, False, changed_state=False, output_text=output_a)
        assert br.is_looping(k1) == (i + 1 >= eff_loop)
        assert not br.is_looping(k2)

    assert "[repeat_loop]" in br.loop_refusal(k1)
    assert f"tool={k1[0]}" in br.loop_refusal(k1)

    if output_b != output_a:
        br.record(k1, False, changed_state=False, output_text=output_b)
        assert br.is_looping(k1) == (1 >= eff_loop)
    br.record(k2, False, changed_state=False, output_text=output_b)
    assert not br.is_looping(k1)

    for i in range(limit):
        assert not br.is_open(k1)
        br.record(k1, True, changed_state=False)
        assert br.is_open(k1) == (i + 1 >= limit)
    assert "[circuit_open]" in br.refusal(k1)

    # A state-changing success on another key clears all failure streaks and policy denials.
    br.note_policy_denial(k1, "dontAsk")
    br.record(k2, False, changed_state=True, output_text="mutated")
    assert not br.is_open(k1)
    assert br.note_policy_denial(k1, "dontAsk") == 1



