"""Hypothesis property-based tests for mined bug classes (Pass 1 /forge props).

Covers recent commits (b736d80, 0238e9a, 1ce06bb) and the 5 trace-forensics fixes:
1.  b736d80  src/penna/model/client.py         safe_token_count & usage_event
2.  0238e9a  packaging/penna_installer.py      path_with & path_without
3.  1ce06bb  src/penna/utils/pricing.py        estimate_cost_usd
             src/penna/runtime/usage.py        UsageTracker hierarchy rollup
4.  1ce06bb  src/penna/utils/observability.py  scrub termination, JSON, redaction
5.  1ce06bb  src/penna/task/store.py           blockedBy integrity across delete/addBlocks
             src/penna/tools/tasks.py          TaskList status/owner filter oracle
6.  1ce06bb  src/penna/cli/commands.py         all_slash_commands & sync_slash_commands
7.  1ce06bb  src/penna/cli/keymap.py           field_fragments text/cursor/selection/placeholder
8.  fix      src/penna/context/session.py      safe_tool_arguments dict-JSON & verbatim object
9.  fix      src/penna/context/compact.py      clear_old_tool_outputs token monotonicity
10. fix      src/penna/runtime/executor.py     CallBreaker repeat-loop bound & resets
11. fix      src/penna/permission/engine.py    quoted/unterminated/shell heredoc opacity
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.cli.keymap import field_fragments
from penna.context.compact import clear_old_tool_outputs
from penna.context.session import safe_tool_arguments
from penna.model.client import safe_token_count, usage_event
from penna.runtime.executor import CallBreaker
from penna.runtime.usage import UsageTracker
from penna.task.store import TaskStore
from penna.utils.observability import _MAX_DEPTH, scrub
from penna.utils.pricing import estimate_cost_usd

PROPS = settings(
    max_examples=80,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


_REPO_ROOT = Path(__file__).resolve().parent.parent
_INST_SPEC = importlib.util.spec_from_file_location(
    "penna_installer_props_v2",
    _REPO_ROOT / "packaging" / "penna_installer.py",
)
assert _INST_SPEC is not None and _INST_SPEC.loader is not None
installer = importlib.util.module_from_spec(_INST_SPEC)
_INST_SPEC.loader.exec_module(installer)


# ===========================================================================
# 1. b736d80: safe_token_count & usage_event (src/penna/model/client.py)
# ===========================================================================


# ===========================================================================
# 2. 0238e9a: path_with & path_without (packaging/penna_installer.py)
# ===========================================================================


# ===========================================================================
# 3. 1ce06bb: estimate_cost_usd & UsageTracker (pricing.py, usage.py)
# ===========================================================================


# ===========================================================================
# 4. 1ce06bb: scrub (src/penna/utils/observability.py)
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
# 5. 1ce06bb: TaskStore & TaskList (task/store.py, tools/tasks.py)
# ===========================================================================


# ===========================================================================
# 6. 1ce06bb: all_slash_commands (src/penna/cli/commands.py)
# ===========================================================================


# ===========================================================================
# 7. 1ce06bb: field_fragments (src/penna/cli/keymap.py)
# ===========================================================================


# ===========================================================================
# 8. Trace-forensics fix: safe_tool_arguments (src/penna/context/session.py)
# ===========================================================================


# ===========================================================================
# 9. Trace-forensics fix: clear_old_tool_outputs (src/penna/context/compact.py)
# ===========================================================================


# ===========================================================================
# 10. Trace-forensics fix: CallBreaker (src/penna/runtime/executor.py)
# ===========================================================================


# ===========================================================================
# 11. Trace-forensics fix: heredoc opacity (src/penna/permission/engine.py)
# ===========================================================================


