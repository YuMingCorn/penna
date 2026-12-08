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

import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document

from penna.cli import commands as cli_commands
from penna.cli.keymap import delete_selection, field_fragments, select_all, selection_span
from penna.context.compact import clear_old_tool_outputs, estimate_tokens
from penna.context.project import Skill
from penna.context.session import safe_tool_arguments
from penna.model.client import safe_token_count, usage_event
from penna.permission.engine import _inspect_heredocs, deny_ask_match_views
from penna.runtime.executor import CallBreaker
from penna.runtime.usage import UsageTracker
from penna.task.store import STATUSES, TaskError, TaskStore
from penna.tools.base import ToolContext
from penna.tools.tasks import STATUS_ALIASES, task_tools
from penna.utils.json_text import loads_untrusted
from penna.utils.observability import _MAX_DEPTH, scrub
from penna.utils.pricing import LOCAL_MARKERS, PRICES, estimate_cost_usd

PROPS = settings(
    max_examples=80,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

STATEFUL_PROPS = settings(
    max_examples=50,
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

_NON_INT_VALUES = st.one_of(
    st.booleans(),
    st.none(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=24),
    st.lists(st.integers(-10, 10), max_size=4),
    st.dictionaries(st.text(max_size=6), st.integers(-5, 5), max_size=3),
    st.builds(object),
)
_ANY_TOKEN_INPUT = st.one_of(st.integers(-10**9, 10**9), _NON_INT_VALUES)


@PROPS
@given(val=_ANY_TOKEN_INPUT)
@example(val=True)
@example(val=False)
@example(val=None)
@example(val="42")
@example(val=0)
@example(val=123456)
def test_prop_safe_token_count_excludes_bool_and_preserves_ints(val: Any) -> None:
    got = safe_token_count(val)
    assert type(got) is int
    if type(val) is int:
        assert got == val
    else:
        assert got == 0


@PROPS
@given(
    prompt=_ANY_TOKEN_INPUT,
    completion=_ANY_TOKEN_INPUT,
    total=_ANY_TOKEN_INPUT,
    cached=_ANY_TOKEN_INPUT,
    sum_total=st.booleans(),
)
@example(prompt=True, completion=True, total=None, cached=True, sum_total=True)
@example(prompt=10, completion=20, total=True, cached=False, sum_total=True)
@example(prompt=10, completion=20, total=0, cached=5, sum_total=False)
@example(prompt=10, completion=20, total=0, cached=5, sum_total=True)
@example(prompt=10, completion=20, total=99, cached=5, sum_total=True)
def test_prop_usage_event_sums_total_iff_enabled_and_missing(
    prompt: Any,
    completion: Any,
    total: Any,
    cached: Any,
    sum_total: bool,
) -> None:
    ev = usage_event(prompt, completion, total_tokens=total, cached_tokens=cached, sum_total=sum_total)
    exp_prompt = prompt if type(prompt) is int else 0
    exp_completion = completion if type(completion) is int else 0
    exp_cached = cached if type(cached) is int else 0
    exp_total = total if type(total) is int else 0
    if sum_total and exp_total == 0:
        exp_total = exp_prompt + exp_completion

    assert type(ev.prompt_tokens) is int and ev.prompt_tokens == exp_prompt
    assert type(ev.completion_tokens) is int and ev.completion_tokens == exp_completion
    assert type(ev.cached_tokens) is int and ev.cached_tokens == exp_cached
    assert type(ev.total_tokens) is int and ev.total_tokens == exp_total


# ===========================================================================
# 2. 0238e9a: path_with & path_without (packaging/penna_installer.py)
# ===========================================================================

_PATH_LABEL = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.", min_size=1, max_size=10).filter(
    lambda s: s not in {".", ".."}
)


def _norm_path_key(entry: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expandvars(entry.strip().strip('"'))))


@st.composite
def _path_case_variant(draw: st.DrawFn, base: str) -> str:
    chars = [c.upper() if draw(st.booleans()) else c.lower() for c in base]
    variant = "".join(chars)
    if draw(st.booleans()):
        variant = variant.replace("\\", "/")
    if draw(st.booleans()):
        variant = variant + ("\\" if draw(st.booleans()) else "/")
    if draw(st.booleans()):
        variant = f'"{variant}"'
    if draw(st.booleans()):
        variant = " " + variant + " "
    return variant


@st.composite
def _path_scenario(draw: st.DrawFn) -> tuple[str, Path, list[Path]]:
    seg_a = draw(_PATH_LABEL)
    seg_b = draw(_PATH_LABEL)
    folder = Path(f"C:\\Users\\{seg_a}\\Programs\\{seg_b}")
    others = [Path(f"C:\\Tools\\{draw(_PATH_LABEL)}\\bin{i}") for i in range(draw(st.integers(0, 5)))]
    before = [p for p in others if draw(st.booleans())]
    if draw(st.booleans()):
        before.append(folder)

    raw_entries: list[str] = []
    for p in others:
        if draw(st.booleans()):
            raw_entries.append(draw(_path_case_variant(str(p))))
        if draw(st.booleans()):
            raw_entries.append("")  # produces ;; empty segments
    # Optionally pre-insert 0..2 case/quote variants of folder at arbitrary positions
    for _ in range(draw(st.integers(0, 2))):
        pos = draw(st.integers(0, len(raw_entries)))
        raw_entries.insert(pos, draw(_path_case_variant(str(folder))))

    return ";".join(raw_entries), folder, before


@PROPS
@given(scenario=_path_scenario())
def test_prop_path_with_idempotent_precedes_before_and_path_without_cleans(
    scenario: tuple[str, Path, list[Path]],
) -> None:
    value, folder, before = scenario
    once = installer.path_with(value, folder, before=before)
    twice = installer.path_with(once, folder, before=before)
    assert twice == once

    parts = [p for p in once.split(";") if p]
    folder_key = _norm_path_key(str(folder))
    folder_indices = [i for i, p in enumerate(parts) if _norm_path_key(p) == folder_key]
    assert folder_indices, "folder must be present in PATH after path_with"

    target_keys = {_norm_path_key(str(b)) for b in before if _norm_path_key(str(b)) != folder_key}
    for i, p in enumerate(parts):
        if _norm_path_key(p) in target_keys:
            assert folder_indices[0] < i

    cleaned = installer.path_without(once, folder)
    cleaned_parts = [p for p in cleaned.split(";") if p]
    assert all(_norm_path_key(p) != folder_key for p in cleaned_parts)
    assert installer.path_without(cleaned, folder) == cleaned

    # Every original non-folder entry survives in relative order
    orig_non_folder = [p for p in value.split(";") if p and _norm_path_key(p) != folder_key]
    assert cleaned_parts == orig_non_folder


# ===========================================================================
# 3. 1ce06bb: estimate_cost_usd & UsageTracker (pricing.py, usage.py)
# ===========================================================================

_KNOWN_MODEL = st.sampled_from(sorted(PRICES.keys()))
_SAFE_SLUG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_", min_size=0, max_size=12).filter(
    lambda s: not any(k in s for k in PRICES) and not any(m in s for m in LOCAL_MARKERS)
)


@PROPS
@given(
    model_key=_KNOWN_MODEL,
    p1=st.integers(0, 5_000_000),
    dp=st.integers(0, 5_000_000),
    c1=st.integers(0, 5_000_000),
    dc=st.integers(0, 5_000_000),
    cached=st.integers(-1_000_000, 10_000_000),
)
def test_prop_estimate_cost_usd_monotonic_and_cached_clamped(
    model_key: str,
    p1: int,
    dp: int,
    c1: int,
    dc: int,
    cached: int,
) -> None:
    p2 = p1 + dp
    c2 = c1 + dc

    base = estimate_cost_usd(model_key, p1, c1, cached)
    more_prompt = estimate_cost_usd(model_key, p2, c1, cached)
    more_completion = estimate_cost_usd(model_key, p1, c2, cached)

    assert base is not None and more_prompt is not None and more_completion is not None
    assert base >= 0.0
    assert more_prompt >= base - 1e-12
    assert more_completion >= base - 1e-12

    clamped = max(0, min(cached, p1))
    assert estimate_cost_usd(model_key, p1, c1, cached) == pytest.approx(
        estimate_cost_usd(model_key, p1, c1, clamped), rel=1e-12, abs=1e-15
    )


@PROPS
@given(
    prefix=_SAFE_SLUG,
    marker=st.sampled_from(LOCAL_MARKERS),
    suffix=_SAFE_SLUG,
    prompt=st.integers(-100, 1_000_000),
    completion=st.integers(-100, 1_000_000),
    cached=st.integers(-100, 1_000_000),
)
def test_prop_estimate_cost_usd_local_is_zero_and_unknown_is_none(
    prefix: str,
    marker: str,
    suffix: str,
    prompt: int,
    completion: int,
    cached: int,
) -> None:
    local_name = f"{prefix}-{marker}-{suffix}"
    if not any(k in local_name.lower() for k in PRICES):
        assert estimate_cost_usd(local_name, prompt, completion, cached) == 0.0

    unknown_name = f"mystery-{prefix}-{suffix}"
    if not any(k in unknown_name.lower() for k in PRICES) and not any(m in unknown_name.lower() for m in LOCAL_MARKERS):
        assert estimate_cost_usd(unknown_name, prompt, completion, cached) is None


_COST_INPUT = st.one_of(
    st.none(),
    st.floats(min_value=-10.0, max_value=100.0, allow_nan=False, allow_infinity=False),
)


@PROPS
@given(
    events=st.lists(
        st.tuples(
            st.sampled_from(["root", "child_a", "child_b", "grand_a1", "grand_a2", "grand_b1"]),
            st.integers(0, 50_000),
            st.integers(0, 20_000),
            st.integers(0, 50_000),
            _COST_INPUT,
        ),
        min_size=0,
        max_size=40,
    )
)
def test_prop_usage_tracker_hierarchy_cost_and_token_rollup(
    events: list[tuple[str, int, int, int, float | None]],
) -> None:
    root = UsageTracker("lead")
    nodes = {
        "root": root,
        "child_a": root.child("a"),
        "child_b": root.child("b"),
        "grand_a1": root.child("a").child("a1"),
        "grand_a2": root.child("a").child("a2"),
        "grand_b1": root.child("b").child("b1"),
    }

    for target, p, c, cached, cost in events:
        nodes[target].call(p, c, cached, cost_usd=cost)

    for node in nodes.values():
        assert node.own.cost_usd >= 0.0
        assert node.total.cost_usd == pytest.approx(
            node.own.cost_usd + sum(ch.total.cost_usd for ch in node.children.values()),
            rel=1e-9,
            abs=1e-12,
        )
        assert node.total.prompt_tokens == node.own.prompt_tokens + sum(
            ch.total.prompt_tokens for ch in node.children.values()
        )
        assert node.total.completion_tokens == node.own.completion_tokens + sum(
            ch.total.completion_tokens for ch in node.children.values()
        )
        assert node.total.calls == node.own.calls + sum(ch.total.calls for ch in node.children.values())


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

_OWNERS = st.sampled_from(["lead", "worker-1", "worker-2", ""])
_STATUS_FILTERS = st.sampled_from([
    None, "", "  ", "pending", "in_progress", "completed", "needs_attention",
    "todo", "open", "wip", "active", "done", "complete", "blocked", "UNKNOWN",
])


def _has_cycle(tasks: list[Any]) -> bool:
    graph = {t.id: list(t.blockedBy) for t in tasks}
    state: dict[str, int] = {}

    def dfs(u: str) -> bool:
        state[u] = 1
        for v in graph.get(u, ()):
            st_v = state.get(v, 0)
            if st_v == 1 or (st_v == 0 and dfs(v)):
                return True
        state[u] = 2
        return False

    return any(state.get(tid, 0) == 0 and dfs(tid) for tid in graph)


@STATEFUL_PROPS
@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("create"), st.text(alphabet="abcde123 ", min_size=1, max_size=12).filter(str.strip), st.lists(st.integers(0, 6), max_size=2)),
            st.tuples(st.just("update_status"), st.integers(0, 6), st.sampled_from(["pending", "in_progress", "completed", "needs_attention", "wip", "done"]), _OWNERS),
            st.tuples(st.just("add_blocks"), st.integers(0, 6), st.lists(st.integers(0, 6), min_size=1, max_size=2)),
            st.tuples(st.just("add_blocked_by"), st.integers(0, 6), st.lists(st.integers(0, 6), min_size=1, max_size=2)),
            st.tuples(st.just("delete"), st.integers(0, 6), st.sampled_from(["deleted", "delete", "cancel"])),
        ),
        min_size=1,
        max_size=25,
    ),
    filter_queries=st.lists(st.tuples(_STATUS_FILTERS, st.one_of(st.none(), _OWNERS)), min_size=1, max_size=6),
)
def test_prop_task_store_no_dangling_blocked_by_and_list_filter_oracle(
    ops: list[tuple[Any, ...]],
    filter_queries: list[tuple[str | None, str | None]],
) -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore.for_workdir(Path(tmp))
            tools = {t.name: t for t in task_tools(store)}
            tctx = ToolContext(workdir=Path(tmp), agent_name="lead", jobs=None)
            seen_ids: list[str] = []

            def pick(idx: int) -> str | None:
                return seen_ids[idx % len(seen_ids)] if seen_ids else None

            for op in ops:
                kind = op[0]
                if kind == "create":
                    _, subj, b_idxs = op
                    blockers = [tid for i in b_idxs if (tid := pick(i)) is not None]
                    res = await tools["TaskCreate"].run({"subject": subj, "blockedBy": blockers}, tctx)
                    if not res.is_error:
                        seen_ids = [t.id for t in store.list()]
                elif kind == "update_status":
                    _, tidx, status, owner = op
                    tid = pick(tidx)
                    if tid is not None:
                        args: dict[str, Any] = {"taskId": tid, "status": status}
                        if owner:
                            args["owner"] = owner
                        await tools["TaskUpdate"].run(args, tctx)
                elif kind == "add_blocks":
                    _, tidx, target_idxs = op
                    tid = pick(tidx)
                    targets = [x for i in target_idxs if (x := pick(i)) is not None]
                    if tid is not None and targets:
                        await tools["TaskUpdate"].run({"taskId": tid, "addBlocks": targets}, tctx)
                elif kind == "add_blocked_by":
                    _, tidx, b_idxs = op
                    tid = pick(tidx)
                    blockers = [x for i in b_idxs if (x := pick(i)) is not None]
                    if tid is not None and blockers:
                        await tools["TaskUpdate"].run({"taskId": tid, "addBlockedBy": blockers}, tctx)
                elif kind == "delete":
                    _, tidx, del_status = op
                    tid = pick(tidx)
                    if tid is not None:
                        await tools["TaskUpdate"].run({"taskId": tid, "status": del_status}, tctx)

                # Invariant after every operation: no dangling blockedBy and no cycles
                tasks = store.list()
                live = {t.id for t in tasks}
                for t in tasks:
                    assert set(t.blockedBy) <= live, f"dangling blockedBy on #{t.id}: {t.blockedBy} vs live {live}"
                    assert t.id not in t.blockedBy
                assert not _has_cycle(tasks)

            # Filter oracle on TaskList
            tasks = store.list()
            statuses = {t.id: t.status for t in tasks}
            for raw_status, raw_owner in filter_queries:
                res = await tools["TaskList"].run({"status": raw_status, "owner": raw_owner}, tctx)

                norm_status = None
                if raw_status is not None and raw_status.strip():
                    s_low = raw_status.strip().lower()
                    norm_status = STATUS_ALIASES.get(s_low, s_low)
                if norm_status is not None and norm_status not in STATUSES:
                    # 不認得的 status 要回錯誤並列出合法值，不能默默回空清單
                    assert res.is_error and "Valid statuses" in res.content
                    continue
                assert not res.is_error
                norm_owner = raw_owner.strip() if (raw_owner is not None and raw_owner.strip()) else None

                if norm_status is None and norm_owner is None:
                    expected = store.render()
                else:
                    matched = [
                        t for t in tasks
                        if (norm_status is None or t.status == norm_status)
                        and (norm_owner is None or t.owner == norm_owner)
                    ]
                    expected = "\n".join(t.line(statuses=statuses) for t in matched) or "(no matching tasks)"
                assert res.content == expected

    asyncio.run(run())


# ===========================================================================
# 6. 1ce06bb: all_slash_commands (src/penna/cli/commands.py)
# ===========================================================================

_BUILTIN_STEMS = sorted(
    {c.name.lstrip("/") for c in cli_commands.COMMANDS}
    | {k.lstrip("/") for k in cli_commands.ALIASES}
    | {k.lstrip("/") for k in cli_commands.HANDLERS}
)


@st.composite
def _skills_map(draw: st.DrawFn) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    seen_casefold: set[str] = set()

    # Valid custom skills (case-unique among custom skills)
    for _ in range(draw(st.integers(0, 8))):
        name = draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=1, max_size=14))
        if name.casefold() in seen_casefold:
            continue
        seen_casefold.add(name.casefold())
        desc = draw(st.text(alphabet="abcde 123\t\n說明", min_size=1, max_size=30))
        skills[name] = Skill(name=name, description=desc, path=Path(f"/{name}/SKILL.md"))

    # Deliberate case-variant collisions with built-ins / aliases
    for _ in range(draw(st.integers(0, 4))):
        stem = draw(st.sampled_from(_BUILTIN_STEMS))
        cased = "".join(c.upper() if draw(st.booleans()) else c.lower() for c in stem)
        skills[cased] = Skill(name=cased, description="collide", path=Path(f"/{cased}/SKILL.md"))

    # Deliberate empty or whitespace names
    for bad in draw(st.lists(st.sampled_from(["", " ", "a b", "foo\tbar", "x\ny", " lead"]), max_size=3)):
        skills[bad] = Skill(name=bad, description="bad", path=Path("/bad/SKILL.md"))

    return skills


@PROPS
@given(skills=st.one_of(st.none(), _skills_map()))
def test_prop_all_slash_commands_preserves_builtins_no_dupes_or_whitespace(skills: dict[str, Skill] | None) -> None:
    project = None if skills is None else SimpleNamespace(skills=skills)
    result = cli_commands.all_slash_commands(project)

    expected_builtins = [(c.name, c.desc) for c in cli_commands.COMMANDS]
    assert result[: len(expected_builtins)] == expected_builtins

    names = [name for name, _ in result]
    lower_names = [n.lower() for n in names]
    assert len(lower_names) == len(set(lower_names))
    assert all(n.startswith("/") and len(n) > 1 and not any(ch.isspace() for ch in n) for n in names)

    builtin_lower = (
        {c.name.lower() for c in cli_commands.COMMANDS}
        | {k.lower() for k in cli_commands.HANDLERS}
        | {k.lower() for k in cli_commands.ALIASES}
    )
    if skills is not None:
        skill_entries = result[len(expected_builtins) :]
        skill_names = [n for n, _ in skill_entries]
        assert skill_names == sorted(skill_names, key=str.casefold)
        for name, desc in skill_entries:
            assert name.lower() not in builtin_lower
            assert desc.startswith("[skill] ")
            assert "\n" not in desc and "\t" not in desc


# ===========================================================================
# 7. 1ce06bb: field_fragments (src/penna/cli/keymap.py)
# ===========================================================================

_UNICODE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters=("\r",)),
    min_size=0,
    max_size=40,
)


@PROPS
@given(
    text=_UNICODE_TEXT,
    placeholder=_UNICODE_TEXT,
    cursor_frac=st.floats(min_value=0.0, max_value=1.0),
    use_selection=st.booleans(),
    sel_origin_frac=st.floats(min_value=0.0, max_value=1.0),
    use_select_all=st.booleans(),
)
@example(text="", placeholder="type here", cursor_frac=0.0, use_selection=False, sel_origin_frac=0.0, use_select_all=False)
@example(text="中文🙂abc", placeholder="ph", cursor_frac=0.5, use_selection=True, sel_origin_frac=0.0, use_select_all=False)
def test_prop_field_fragments_reconstructs_text_cursor_selection_and_placeholder(
    text: str,
    placeholder: str,
    cursor_frac: float,
    use_selection: bool,
    sel_origin_frac: float,
    use_select_all: bool,
) -> None:
    pos = int(round(cursor_frac * len(text)))
    buf = Buffer(document=Document(text, cursor_position=pos))

    if use_select_all:
        select_all(buf)
    elif use_selection and text:
        origin = int(round(sel_origin_frac * len(text)))
        buf.cursor_position = origin
        buf.start_selection()
        buf.cursor_position = pos

    frags = field_fragments(buf, placeholder)
    rendered = "".join(part for _, part in frags)
    span = selection_span(buf)

    if span is not None:
        s, e = span
        assert rendered == buf.text
        rev_parts = [part for style, part in frags if style == "reverse"]
        assert rev_parts == [buf.text[s:e]]
        assert all(part != "" for _, part in frags)
    elif buf.cursor_position < len(buf.text):
        assert rendered == buf.text
        rev_parts = [part for style, part in frags if style == "reverse"]
        assert rev_parts == [buf.text[buf.cursor_position]]
    else:
        if not buf.text and placeholder:
            assert rendered == "█" + placeholder
            assert frags[-1] == ("fg:#888888", placeholder)
        else:
            assert rendered == buf.text + "█"

    if span is not None:
        s, e = span
        assert delete_selection(buf) is True
        assert buf.text == text[:s] + text[e:]


# ===========================================================================
# 8. Trace-forensics fix: safe_tool_arguments (src/penna/context/session.py)
# ===========================================================================

_JSON_SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-10**9, 10**9),
    st.floats(min_value=-1e9, max_value=1e9, allow_nan=False, allow_infinity=False),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=24),
)
_JSON_VAL = st.recursive(
    _JSON_SCALAR,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=12), children, max_size=4),
    ),
    max_leaves=12,
)
_JSON_OBJ = st.dictionaries(
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=12),
    _JSON_VAL,
    max_size=6,
)

_ARBITRARY_RAW_ARGS = st.one_of(
    st.none(),
    st.text(max_size=80),
    st.binary(max_size=40),
    st.integers(-10**6, 10**6),
    st.floats(allow_nan=True, allow_infinity=True),
    st.booleans(),
    st.lists(st.integers(0, 5), max_size=4),
    st.dictionaries(st.text(max_size=8), st.integers(-5, 5), max_size=3),
    st.sampled_from([
        "", "   ", "{", '{"a": 1', '{"a":', "[1, 2, 3]", '"just a string"',
        "123", "true", "null", "{" * 1200 + "}" * 1200, '{"k": "\ud800"}',
        b"\xff\xfe\x00",
    ]),
)


@PROPS
@given(raw=_ARBITRARY_RAW_ARGS)
def test_prop_safe_tool_arguments_always_parses_as_dict(raw: Any) -> None:
    out = safe_tool_arguments(raw)
    assert isinstance(out, str)
    parsed = loads_untrusted(out)
    assert isinstance(parsed, dict)


@PROPS
@given(
    obj=_JSON_OBJ,
    indent=st.sampled_from([None, 0, 2]),
    ensure_ascii=st.booleans(),
    pad_left=st.sampled_from(["", " ", "\n\t"]),
    pad_right=st.sampled_from(["", " ", "\n"]),
)
def test_prop_safe_tool_arguments_preserves_valid_json_objects_verbatim(
    obj: dict[str, Any],
    indent: int | None,
    ensure_ascii: bool,
    pad_left: str,
    pad_right: str,
) -> None:
    raw = pad_left + json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii) + pad_right
    out = safe_tool_arguments(raw)
    assert out == raw
    assert loads_untrusted(out) == obj


# ===========================================================================
# 9. Trace-forensics fix: clear_old_tool_outputs (src/penna/context/compact.py)
# ===========================================================================

_TOOL_NAME = st.sampled_from(["Read", "Bash", "Edit", "Write", "Skill", "AskUser", "Grep"])


@st.composite
def _tool_output_text(draw: st.DrawFn, tool_name: str, forced_kind: str | None = None) -> str:
    kind = forced_kind or draw(st.sampled_from(["short", "borderline_ascii", "large_ascii", "cjk", "read_rows", "empty"]))
    if kind == "empty":
        return ""
    if kind == "short":
        return draw(st.text(alphabet="abcde 12345\n中文", min_size=1, max_size=199))
    if kind == "borderline_ascii":
        n = draw(st.integers(201, 460))
        ch = draw(st.sampled_from(["a", "x", "0", " ", "k"]))
        return ch * n
    if kind == "large_ascii":
        line = draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-./:=()", min_size=10, max_size=60))
        return "\n".join(line for _ in range(draw(st.integers(6, 25))))
    if kind == "cjk":
        return "中文工具輸出內容測試" * draw(st.integers(25, 80))
    # Read-formatted numbered rows
    start = draw(st.integers(1, 500))
    count = draw(st.integers(10, 40))
    row_text = draw(st.text(alphabet="def foo(x): return x + 1 # 中文", min_size=12, max_size=40))
    return "\n".join(f"{start + i:6d}\t{row_text}" for i in range(count))


@st.composite
def _tool_conversation(draw: st.DrawFn) -> tuple[list[dict[str, Any]], int, bool]:
    turns = draw(st.integers(1, 8))
    homogeneous_kind = draw(st.sampled_from([None, None, "borderline_ascii", "read_rows"]))
    messages: list[dict[str, Any]] = [{"role": "user", "content": "check repo"}]
    cid_counter = 0
    for _ in range(turns):
        n_calls = draw(st.integers(1, 3))
        tool_calls = []
        results = []
        for _ in range(n_calls):
            cid_counter += 1
            cid = f"call_{cid_counter}"
            name = draw(_TOOL_NAME)
            if name == "Read":
                fpath = draw(st.sampled_from([
                    "a.py",
                    "src/penna/context/compact.py",
                    "very/long/nested/directory/structure/module_name_with_extra_details.py",
                ]))
                args_str = json.dumps({"file_path": fpath, "offset": 1, "limit": 100})
            else:
                args_str = json.dumps({"command": "echo hi"})
            tool_calls.append({"id": cid, "type": "function", "function": {"name": name, "arguments": args_str}})
            out_text = draw(_tool_output_text(name, forced_kind=homogeneous_kind))
            results.append({"role": "tool", "tool_call_id": cid, "content": out_text})
        messages.append({"role": "assistant", "content": "", "tool_calls": tool_calls})
        messages.extend(results)
    if draw(st.booleans()):
        messages.append({"role": "assistant", "content": "done"})
    keep = draw(st.integers(0, min(4, cid_counter)))
    use_path_for = draw(st.booleans())
    return messages, keep, use_path_for


@PROPS
@given(conv=_tool_conversation())
def test_prop_clear_old_tool_outputs_never_increases_estimated_tokens(
    conv: tuple[list[dict[str, Any]], int, bool],
) -> None:
    messages, keep, use_path_for = conv
    snapshot = [dict(m) for m in messages]
    before = estimate_tokens(messages)
    path_for = (lambda cid: f"/tmp/traces/{cid}.txt") if use_path_for else None

    clear_old_tool_outputs(messages, keep=keep, path_for=path_for)
    after = estimate_tokens(messages)

    assert after <= before
    for orig, updated in zip(snapshot, messages):
        assert estimate_tokens([updated]) <= estimate_tokens([orig])

    # Re-running clear_old_tool_outputs is also monotonic and does not clear again
    cleared_again = clear_old_tool_outputs(messages, keep=keep, path_for=path_for)
    assert cleared_again == []
    assert estimate_tokens(messages) == after


# ===========================================================================
# 10. Trace-forensics fix: CallBreaker (src/penna/runtime/executor.py)
# ===========================================================================

_CALL_KEYS = st.sampled_from([
    ("Bash", '{"command":"ls"}'),
    ("Read", '{"file_path":"a.py"}'),
    ("Grep", '{"pattern":"foo"}'),
])
_OUTPUTS = st.sampled_from(["ok", "same", "diff-1", "diff-2", "", "中文輸出"])


@PROPS
@given(
    limit=st.integers(1, 6),
    repeat_loop_limit=st.integers(0, 7),
    steps=st.lists(
        st.one_of(
            st.tuples(st.just("ok"), _CALL_KEYS, _OUTPUTS, st.booleans()),
            st.tuples(st.just("fail"), _CALL_KEYS, st.booleans()),
            st.tuples(st.just("forget"),),
        ),
        min_size=1,
        max_size=40,
    ),
)
def test_prop_call_breaker_enforces_repeat_loop_limit_and_resets(
    limit: int,
    repeat_loop_limit: int,
    steps: list[tuple[Any, ...]],
) -> None:
    breaker = CallBreaker(limit=limit, repeat_loop_limit=repeat_loop_limit)
    eff_limit = repeat_loop_limit if repeat_loop_limit > 0 else max(4, limit + 1)

    ref_key: tuple[str, str] | None = None
    ref_out: str | None = None
    ref_streak = 0

    for step in steps:
        kind = step[0]
        if kind == "ok":
            _, key, out, changed = step
            if not breaker.is_looping(key):
                breaker.record(key, failed=False, changed_state=changed, output_text=out)
                if key == ref_key and out == ref_out:
                    ref_streak += 1
                else:
                    ref_key, ref_out, ref_streak = key, out, 1
                assert ref_streak <= eff_limit
        elif kind == "fail":
            _, key, changed = step
            breaker.record(key, failed=True, changed_state=changed)
            ref_key, ref_out, ref_streak = None, None, 0
        else:
            breaker.forget_denials()
            ref_key, ref_out, ref_streak = None, None, 0
            assert breaker.same_ok_streak == 0
            assert not any(breaker.is_looping(k) for k in (("Bash", '{"command":"ls"}'), ("Read", '{"file_path":"a.py"}')))

        for probe in (("Bash", '{"command":"ls"}'), ("Read", '{"file_path":"a.py"}'), ("Grep", '{"pattern":"foo"}')):
            expected_loop = (probe == ref_key) and (ref_streak >= eff_limit)
            assert breaker.is_looping(probe) is expected_loop


@PROPS
@given(
    limit=st.integers(1, 5),
    repeat_loop_limit=st.one_of(st.just(0), st.integers(2, 6)),
    n_calls=st.integers(2, 20),
    key=_CALL_KEYS,
    changed_state=st.booleans(),
)
def test_prop_call_breaker_never_trips_when_output_changes_each_call(
    limit: int,
    repeat_loop_limit: int,
    n_calls: int,
    key: tuple[str, str],
    changed_state: bool,
) -> None:
    breaker = CallBreaker(limit=limit, repeat_loop_limit=repeat_loop_limit)
    for i in range(n_calls):
        assert breaker.is_looping(key) is False
        breaker.record(key, failed=False, changed_state=changed_state, output_text=f"unique-output-{i}")
        assert breaker.same_ok_streak == 1
        assert breaker.is_looping(key) is False


# ===========================================================================
# 11. Trace-forensics fix: heredoc opacity (src/penna/permission/engine.py)
# ===========================================================================

_HEREDOC_DELIM = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,12}", fullmatch=True)
_HEREDOC_BODY_LINE = st.text(
    alphabet=st.characters(
        min_codepoint=32,
        max_codepoint=126,
    ),
    min_size=0,
    max_size=50,
)
_SAFE_HEREDOC_RUNNERS = st.sampled_from(["python -", "python3 -", "cat", "node -", "ruby -"])
_SHELL_HEREDOC_RUNNERS = st.sampled_from(["bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd"])


@st.composite
def _heredoc_case(draw: st.DrawFn) -> tuple[str, str, list[str], bool]:
    delim = draw(_HEREDOC_DELIM)
    strip_tabs = draw(st.booleans())
    quote_style = draw(st.sampled_from(["single", "double", "backslash"]))
    if quote_style == "single":
        qdelim = f"'{delim}'"
    elif quote_style == "double":
        qdelim = f'"{delim}"'
    else:
        qdelim = f"\\{delim}"
    op = "<<-" if strip_tabs else "<<"

    raw_lines = draw(st.lists(_HEREDOC_BODY_LINE, min_size=1, max_size=8))
    # Guarantee an apostrophe / quote / shell metacharacter line appears often
    if draw(st.booleans()):
        raw_lines.append("print(\"don't fail on 'quotes' or $(cmd) or `tick`\")")
    body_lines = [ln for ln in raw_lines if (ln.lstrip("\t") if strip_tabs else ln) != delim]
    if not body_lines:
        body_lines = ["print('it\\'s ok')"]
    return f"{op}{qdelim}", delim, body_lines, strip_tabs


@PROPS
@given(runner=_SAFE_HEREDOC_RUNNERS, case=_heredoc_case(), indent_closing=st.booleans())
def test_prop_quoted_heredoc_closed_not_opaque_unterminated_is_opaque(
    runner: str,
    case: tuple[str, str, list[str], bool],
    indent_closing: bool,
) -> None:
    redir, delim, body_lines, strip_tabs = case
    closing = ("\t" + delim) if (strip_tabs and indent_closing) else delim
    closed_cmd = f"{runner} {redir}\n" + "\n".join(body_lines) + f"\n{closing}"

    cleaned, unterminated = _inspect_heredocs(closed_cmd)
    assert unterminated is False
    assert cleaned is not None
    views = deny_ask_match_views(closed_cmd)
    assert views.opaque is False

    unterminated_cmd = f"{runner} {redir}\n" + "\n".join(body_lines)
    cleaned_u, unterminated_u = _inspect_heredocs(unterminated_cmd)
    assert cleaned_u is None and unterminated_u is True
    assert deny_ask_match_views(unterminated_cmd).opaque is True


@PROPS
@given(shell=_SHELL_HEREDOC_RUNNERS, case=_heredoc_case())
def test_prop_shell_targeted_quoted_heredoc_always_opaque(
    shell: str,
    case: tuple[str, str, list[str], bool],
) -> None:
    redir, delim, body_lines, _ = case
    cmd = f"{shell} {redir}\n" + "\n".join(body_lines) + f"\n{delim}"
    cleaned, unterminated = _inspect_heredocs(cmd)
    assert cleaned is None and unterminated is False
    assert deny_ask_match_views(cmd).opaque is True
