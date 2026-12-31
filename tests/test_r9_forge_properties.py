"""Round 9 Slice 9E Hypothesis property and state-machine test suite."""

from __future__ import annotations

import asyncio
import codecs
import json
import os
import re
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from penna.config.defaults import int_constant
from penna.context import compact_clearing as clearing_mod
from penna.context import settings as settings_mod
from penna.context.compact_clearing import (
    KEPT_TOOLS,
    POINTER_END,
    POINTER_HEAD,
    MessageTokenMemo,
    bounded_digest,
    clear_old_tool_outputs,
    estimate_message,
    estimate_text,
    estimate_tokens,
    is_cleared,
    read_cleared_placeholder,
    tool_call_list,
    without_private_keys,
)
from penna.context.compact_truncation import (
    fit_tool_results,
    select_recent_tail,
    truncate_with_budget,
)
from penna.permission.checkpoint import Checkpoint
from penna.tools.base import ToolRegistry
from penna.tools.files.search import filter_rg_lines, glob_regex, glob_split, glob_target
from penna.tools.mcp import MCPError, MCPHttpClient, MCPManager
from penna.web.projection import (
    CheckpointMatcher,
    active_regular_checkpoints,
    match_checkpoint_for_turn,
)

# ---------------------------------------------------------------------------
# Shared deterministic Hypothesis profiles (fast, zero wall-clock flakiness)
# ---------------------------------------------------------------------------

_FAST_SETTINGS = settings(
    derandomize=True,
    deadline=None,
    max_examples=50,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    min_size=0,
    max_size=120,
)

_SAFE_NONEMPTY = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    min_size=1,
    max_size=40,
)


# ---------------------------------------------------------------------------
# 1. context.compact_clearing
# ---------------------------------------------------------------------------


def _msg_strategy() -> st.SearchStrategy[dict[str, object]]:
    image_part = st.just({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
    text_part = _SAFE_TEXT.map(lambda t: {"type": "text", "text": t})
    content_strat: st.SearchStrategy[object] = st.one_of(
        _SAFE_TEXT,
        st.just(""),
        st.lists(st.one_of(text_part, image_part), min_size=1, max_size=3),
    )
    role_strat = st.sampled_from(["user", "assistant", "tool", "system"])
    base = st.fixed_dictionaries({"role": role_strat, "content": content_strat})
    return st.tuples(
        base,
        st.booleans(),
        st.booleans(),
        st.text(alphabet="abc123", min_size=1, max_size=6),
    ).map(
        lambda tup: {
            **tup[0],
            **({"_internal": tup[3]} if tup[1] else {}),
            **({"tool_call_id": f"call_{tup[3]}"} if tup[0]["role"] == "tool" and tup[2] else {}),
        }
    )


def _conversation_strategy(
    *,
    min_turns: int = 1,
    max_turns: int = 5,
    min_tool_len: int = 0,
    max_tool_len: int = 900,
) -> st.SearchStrategy[list[dict[str, object]]]:
    tool_names = st.sampled_from(["Read", "Bash", "Grep", *KEPT_TOOLS])

    @st.composite
    def _build(draw: st.DrawFn) -> list[dict[str, object]]:
        msgs: list[dict[str, object]] = []
        cid_seq = 0
        n_turns = draw(st.integers(min_value=min_turns, max_value=max_turns))
        for t in range(n_turns):
            user_txt = draw(st.text(alphabet="abcdef 0123456789\n", min_size=1, max_size=80))
            msgs.append({"role": "user", "content": f"u{t}: {user_txt}"})
            n_rounds = draw(st.integers(min_value=0, max_value=2))
            for r in range(n_rounds):
                n_calls = draw(st.integers(min_value=1, max_value=2))
                tcs: list[dict[str, object]] = []
                results: list[dict[str, object]] = []
                for _ in range(n_calls):
                    cid_seq += 1
                    cid = f"c{cid_seq}"
                    name = draw(tool_names)
                    args_obj: dict[str, object] = (
                        {"file_path": f"src/f{cid_seq}.py", "offset": 1, "limit": 50}
                        if name == "Read"
                        else {"command": f"echo {cid_seq}"}
                    )
                    tcs.append({
                        "id": cid,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args_obj)},
                    })
                    body_len = draw(st.integers(min_value=min_tool_len, max_value=max_tool_len))
                    is_numbered = name == "Read" and draw(st.booleans())
                    if is_numbered and body_len > 0:
                        lines = [f"{ln}\tline_{ln}_" + ("x" * 20) for ln in range(1, max(2, body_len // 28) + 1)]
                        content = "\n".join(lines)
                    else:
                        unit = draw(st.sampled_from(["a", "中", "0", "err line\n"]))
                        content = (unit * (body_len // len(unit) + 1))[:body_len]
                    results.append({"role": "tool", "tool_call_id": cid, "content": content})
                msgs.append({"role": "assistant", "content": "", "tool_calls": tcs})
                is_last_unread = (
                    t == n_turns - 1
                    and r == n_rounds - 1
                    and draw(st.booleans())
                )
                msgs.extend(results)
                if not is_last_unread:
                    msgs.append({"role": "assistant", "content": f"done {t}.{r}"})
        return msgs

    return _build()


@_FAST_SETTINGS
@given(
    initial=st.lists(_msg_strategy(), min_size=0, max_size=8),
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("append"), _msg_strategy()),
            st.tuples(st.just("replace_dict"), st.integers(min_value=0, max_value=10), _msg_strategy()),
            st.tuples(st.just("replace_content"), st.integers(min_value=0, max_value=10), _SAFE_TEXT),
            st.tuples(st.just("add_private"), st.integers(min_value=0, max_value=10), _SAFE_NONEMPTY),
            st.tuples(st.just("pop_prefix"), st.integers(min_value=1, max_value=3)),
            st.tuples(st.just("clear_memo"), st.none()),
        ),
        min_size=1,
        max_size=20,
    ),
    model_view=st.booleans(),
    start_raw=st.integers(min_value=0, max_value=10),
)
def test_message_token_memo_equivalence_under_edits(
    initial: list[dict[str, object]],
    ops: list[tuple[object, ...]],
    model_view: bool,
    start_raw: int,
) -> None:
    """MessageTokenMemo matches cold estimate_tokens across append/replace/pop/clear sequences."""
    msgs: list[dict[str, object]] = [dict(m) for m in initial]
    memo = MessageTokenMemo(model_view=model_view)

    def _cold(seq: list[dict[str, object]]) -> int:
        if model_view:
            return estimate_tokens([without_private_keys(m) for m in seq])
        return estimate_tokens(seq)

    def _cold_one(m: dict[str, object]) -> int:
        return estimate_message(without_private_keys(m) if model_view else m)

    assert memo.total(msgs) == _cold(msgs)
    for op in ops:
        kind = op[0]
        if kind == "append":
            assert isinstance(op[1], dict)
            msgs.append(dict(op[1]))
        elif kind == "replace_dict" and msgs:
            assert isinstance(op[1], int)
            assert isinstance(op[2], dict)
            msgs[op[1] % len(msgs)] = dict(op[2])
        elif kind == "replace_content" and msgs:
            assert isinstance(op[1], int)
            msgs[op[1] % len(msgs)]["content"] = op[2]
        elif kind == "add_private" and msgs:
            # Replace dict (or add a fresh key changing len) per MessageTokenMemo's identity/len/content key contract.
            assert isinstance(op[1], int)
            idx = op[1] % len(msgs)
            msgs[idx] = {**msgs[idx], "_meta": op[2]}
        elif kind == "pop_prefix" and msgs:
            assert isinstance(op[1], int)
            del msgs[: min(op[1], len(msgs))]
        elif kind == "clear_memo":
            memo.clear()

        assert memo.total(msgs) == _cold(msgs)
        if msgs:
            start = start_raw % (len(msgs) + 1)
            assert memo.total(msgs, start=start) == _cold(msgs[start:])
            for m in msgs:
                est = memo.estimate_one(m)
                assert est >= 0
                assert est == _cold_one(m)


def _pairing_signature(messages: list[dict[str, object]]) -> list[tuple[str, tuple[str, ...], str]]:
    sig: list[tuple[str, tuple[str, ...], str]] = []
    for m in messages:
        role = str(m.get("role") or "")
        tc_ids = tuple(str(tc.get("id") or "") for tc in tool_call_list(m.get("tool_calls")))
        result_id = str(m.get("tool_call_id") or "")
        sig.append((role, tc_ids, result_id))
    return sig


@_FAST_SETTINGS
@given(
    messages=_conversation_strategy(min_turns=1, max_turns=6, min_tool_len=0, max_tool_len=1200),
    keep=st.integers(min_value=0, max_value=6),
    use_paths=st.booleans(),
)
def test_clear_old_tool_outputs_pairing_and_idempotence(
    messages: list[dict[str, object]],
    keep: int,
    use_paths: bool,
) -> None:
    """clear_old_tool_outputs preserves tool-call/result pairing IDs and is idempotent."""
    before_sig = _pairing_signature(messages)
    path_for: Callable[[str], str] | None = (lambda cid: f"/tmp/spill/{cid}.txt") if use_paths else None

    first_cleared = clear_old_tool_outputs(
        messages,
        keep=keep,
        path_for=path_for,
        externalize_inputs=False,
    )
    after_first_sig = _pairing_signature(messages)
    assert after_first_sig == before_sig

    # Verify every cleared tool result is now a valid cleared placeholder.
    cleared_ids = set(first_cleared)
    for m in messages:
        if m.get("role") == "tool" and str(m.get("tool_call_id") or "") in cleared_ids:
            assert is_cleared(m.get("content"))

    snapshot = [dict(m) for m in messages]
    second_cleared = clear_old_tool_outputs(
        messages,
        keep=keep,
        path_for=path_for,
        externalize_inputs=False,
    )
    assert second_cleared == []
    assert messages == snapshot
    assert _pairing_signature(messages) == before_sig


@_FAST_SETTINGS
@given(
    file_path=st.one_of(st.just(""), st.just("?"), st.from_regex(r"[a-z]{1,8}/[a-z]{1,8}\.py", fullmatch=True)),
    pages=st.one_of(st.just(""), st.just("1-3")),
    offset=st.integers(min_value=1, max_value=500),
    limit=st.integers(min_value=1, max_value=200),
    brief=st.booleans(),
    numbered=st.booleans(),
    body=st.text(alphabet="abc def\n0123\t中", min_size=0, max_size=300),
    digest_limit=st.integers(min_value=0, max_value=120),
)
def test_read_cleared_placeholder_round_trip_and_digest_oracle(
    file_path: str,
    pages: str,
    offset: int,
    limit: int,
    brief: bool,
    numbered: bool,
    body: str,
    digest_limit: int,
) -> None:
    """read_cleared_placeholder always passes is_cleared and round-trips file pointers."""
    assert bounded_digest(body, digest_limit) == " ".join(body.split())[:digest_limit]
    content = (
        "\n".join(f"{i}\tline {i} {body[:20]}" for i in range(offset, offset + 4))
        if numbered
        else body
    )
    args: dict[str, object] = {"file_path": file_path, "pages": pages, "offset": offset, "limit": limit}
    ph = read_cleared_placeholder(args, content, brief=brief)
    assert is_cleared(ph) is True
    if file_path and file_path != "?":
        assert ph.startswith(POINTER_HEAD)
        assert ph.endswith(POINTER_END)
        assert f'path="{file_path}"' in ph
        assert 'kind="file_read"' in ph
        if numbered:
            assert f'lines="{offset}-{offset + 3}"' in ph
    else:
        assert ph.startswith(clearing_mod._CLEARED_HEAD)
        assert not ph.startswith(POINTER_HEAD)


# ---------------------------------------------------------------------------
# 2. context.compact_truncation
# ---------------------------------------------------------------------------


@_FAST_SETTINGS
@given(
    core_text=st.lists(
        st.sampled_from(["a", "b", " ", "\n", "中", "error: boom\n", "failed: x\n"]),
        min_size=0,
        max_size=40,
    ).map("".join),
    include_pointer=st.booleans(),
    head=st.integers(min_value=0, max_value=180),
    tail=st.integers(min_value=0, max_value=180),
    placeholder=st.just("[omitted]"),
)
def test_truncate_with_budget_pointer_and_idempotence(
    core_text: str,
    include_pointer: bool,
    head: int,
    tail: int,
    placeholder: str,
) -> None:
    """truncate_with_budget never crashes, preserves trailing pointers, and is idempotent on bounded text."""
    pointer_block = (
        '<context-pointer path="/tmp/spill.txt" kind="tool_output">\n'
        "Use Read(offset, limit) or Grep on path to inspect.\n"
        "</context-pointer>"
    )
    orig = f"{core_text}\n{pointer_block}" if include_pointer else core_text

    res = truncate_with_budget(orig, head, tail, placeholder)
    assert isinstance(res, str)

    if include_pointer and (head > 0 or tail > 0):
        assert res.endswith(pointer_block)

    if head + tail > 0 and len(core_text) <= head + tail + 60:
        assert res == orig
        assert truncate_with_budget(res, head, tail, placeholder) == res
    elif head == 0 and tail == 0:
        assert res.endswith(placeholder)
        if "error" not in core_text.lower() and "failed" not in core_text.lower():
            assert res == placeholder


def _tool_ids_present(messages: list[dict[str, object]]) -> set[str]:
    ids: set[str] = set()
    for m in messages:
        if m.get("role") == "assistant":
            for tc in tool_call_list(m.get("tool_calls")):
                ids.add(str(tc.get("id") or ""))
    return ids


@_FAST_SETTINGS
@given(
    messages=_conversation_strategy(min_turns=1, max_turns=6, min_tool_len=10, max_tool_len=240),
    keep_turns=st.integers(min_value=0, max_value=6),
    budget_a=st.integers(min_value=1, max_value=5000),
    budget_b=st.integers(min_value=1, max_value=5000),
)
def test_select_recent_tail_suffix_pairing_and_monotonicity(
    messages: list[dict[str, object]],
    keep_turns: int,
    budget_a: int,
    budget_b: int,
) -> None:
    """select_recent_tail returns a paired suffix monotonic in positive token budgets."""
    assert select_recent_tail([], keep_turns, budget_a) == []
    assert select_recent_tail(messages, 0, budget_a) == []

    lo, hi = (budget_a, budget_b) if budget_a <= budget_b else (budget_b, budget_a)
    tail_lo = select_recent_tail(messages, keep_turns, lo, max_tail_rounds=0)
    tail_hi = select_recent_tail(messages, keep_turns, hi, max_tail_rounds=0)

    for tail in (tail_lo, tail_hi):
        if tail:
            assert tail == messages[-len(tail):]
            seen_calls = _tool_ids_present(tail)
            for m in tail:
                if m.get("role") == "tool":
                    assert str(m.get("tool_call_id") or "") in seen_calls

    assert len(tail_lo) <= len(tail_hi)

    # fit_tool_results mutates in place while keeping exact message count and pairing IDs.
    before_fit_len = len(messages)
    before_fit_sig = _pairing_signature(messages)
    fit_tool_results(messages, max_tokens=hi)
    assert len(messages) == before_fit_len
    assert _pairing_signature(messages) == before_fit_sig


# ---------------------------------------------------------------------------
# 3. web.projection
# ---------------------------------------------------------------------------


def _oracle_is_cut(cp: Checkpoint, branch_cuts: list[tuple[int, int]]) -> bool:
    pos = cp.msg_index if cp.msg_index is not None else cp.turn
    return any(cp.epoch <= cut_ep and pos >= cut_at for cut_ep, cut_at in branch_cuts)


def _oracle_active_regular(
    checkpoints: list[Checkpoint],
    branch_cuts: list[tuple[int, int]],
) -> list[Checkpoint]:
    kept_rev: list[Checkpoint] = []
    min_idx: int | None = None
    for cp in reversed(checkpoints):
        if cp.undo or _oracle_is_cut(cp, branch_cuts):
            continue
        if cp.msg_index is not None:
            if min_idx is not None and min_idx <= cp.msg_index:
                continue
            min_idx = cp.msg_index
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


def _oracle_match(
    target: int,
    checkpoints: list[Checkpoint],
    branch_cuts: list[tuple[int, int]],
) -> Checkpoint | None:
    active = _oracle_active_regular(checkpoints, branch_cuts)
    indexed = [cp for cp in active if cp.msg_index is not None]
    for cp in indexed:
        if cp.msg_index == target:
            return cp
    after_indexed = [cp for cp in indexed if cp.msg_index is not None and cp.msg_index > target]
    if after_indexed:
        return min(after_indexed, key=lambda cp: cp.msg_index if cp.msg_index is not None else 0)
    legacy = [cp for cp in active if cp.msg_index is None and cp.turn >= target]
    if legacy:
        return min(legacy, key=lambda cp: (cp.turn, -cp.id))
    return None


@st.composite
def _checkpoint_list_strategy(draw: st.DrawFn) -> list[Checkpoint]:
    n = draw(st.integers(min_value=0, max_value=20))
    ids = draw(st.lists(st.integers(min_value=1, max_value=200), min_size=n, max_size=n, unique=True))
    out: list[Checkpoint] = []
    for cp_id in ids:
        turn = draw(st.integers(min_value=0, max_value=12))
        msg_index = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=12)))
        undo = draw(st.booleans())
        epoch = draw(st.integers(min_value=0, max_value=5))
        out.append(
            Checkpoint(
                id=cp_id,
                tree_sha=f"{cp_id:040x}",
                label=f"cp-{cp_id}",
                turn=turn,
                msg_index=msg_index,
                undo=undo,
                epoch=epoch,
            )
        )
    return out


@_FAST_SETTINGS
@given(
    checkpoints=_checkpoint_list_strategy(),
    branch_cuts=st.lists(
        st.tuples(st.integers(min_value=0, max_value=6), st.integers(min_value=0, max_value=14)),
        min_size=0,
        max_size=6,
    ),
    targets=st.lists(st.integers(min_value=-1, max_value=14), min_size=1, max_size=8),
)
def test_active_regular_checkpoints_and_matcher_priority(
    checkpoints: list[Checkpoint],
    branch_cuts: list[tuple[int, int]],
    targets: list[int],
) -> None:
    """active_regular_checkpoints, match_checkpoint_for_turn, and CheckpointMatcher match the strict oracle."""
    active = active_regular_checkpoints(checkpoints, branch_cuts)
    assert active == _oracle_active_regular(checkpoints, branch_cuts)

    # No undo or branch-cut checkpoints may survive.
    for cp in active:
        assert not cp.undo
        assert not _oracle_is_cut(cp, branch_cuts)

    # Indexed checkpoints must have strictly increasing msg_index.
    indexed_positions = [cp.msg_index for cp in active if cp.msg_index is not None]
    assert indexed_positions == sorted(indexed_positions)
    assert len(indexed_positions) == len(set(indexed_positions))

    matcher = CheckpointMatcher(checkpoints, branch_cuts)
    for target in targets:
        expected = _oracle_match(target, checkpoints, branch_cuts)
        got_fn = match_checkpoint_for_turn(target, checkpoints, branch_cuts)
        got_cls = matcher.match(target)
        assert got_fn == expected
        assert got_cls == expected


# ---------------------------------------------------------------------------
# 4. tools.files.search
# ---------------------------------------------------------------------------


_GLOB_META = re.compile(r"[*?\[]")


@st.composite
def _glob_parts_and_sample(draw: st.DrawFn) -> tuple[list[str], str]:
    lit_strat = st.from_regex(r"[a-zA-Z0-9_.+-]{1,6}", fullmatch=True).filter(
        lambda s: s not in (".", "..")
    )
    n_parts = draw(st.integers(min_value=1, max_value=5))
    parts: list[str] = []
    concrete_parts: list[str] = []
    for i in range(n_parts):
        kind = draw(st.sampled_from(["lit", "star", "qmark", "globstar", "class", "negclass"]))
        if kind == "lit":
            seg = draw(lit_strat)
            parts.append(seg)
            concrete_parts.append(seg)
        elif kind == "star":
            pre = draw(st.sampled_from(["", "p"]))
            suf = draw(st.sampled_from(["", ".py"]))
            parts.append(f"{pre}*{suf}")
            fill = draw(st.sampled_from(["", "abc", "x_1"]))
            concrete_parts.append(f"{pre}{fill}{suf}")
        elif kind == "qmark":
            parts.append("a?b")
            concrete_parts.append("a" + draw(st.sampled_from(["x", "0", "_"])) + "b")
        elif kind == "globstar":
            parts.append("**")
            if i == n_parts - 1:
                concrete_parts.append(draw(st.sampled_from(["f.txt", "d/f.txt", "a/b/c"])))
            else:
                extra = draw(st.sampled_from([[], ["d1"], ["d1", "d2"]]))
                concrete_parts.extend(extra)
        elif kind == "class":
            parts.append("[ab]x")
            concrete_parts.append(draw(st.sampled_from(["ax", "bx"])))
        else:
            parts.append("[!z]y")
            concrete_parts.append(draw(st.sampled_from(["ay", "9y", "_y"])))
    return parts, "/".join(concrete_parts)


@_FAST_SETTINGS
@given(data=_glob_parts_and_sample())
def test_glob_split_and_glob_regex_invariants(data: tuple[list[str], str]) -> None:
    """glob_split yields a metachar-free prefix and glob_regex compiles and matches concrete paths."""
    parts, concrete_path = data
    base = Path("/virtual/root")
    prefix, tail = glob_split(base, parts)

    assert len(tail) >= 1
    assert prefix.joinpath(*tail) == base.joinpath(*parts)
    added_parts = parts[: len(parts) - len(tail)]
    for seg in added_parts:
        assert _GLOB_META.search(seg) is None

    rx = glob_regex(parts)
    assert rx.fullmatch(concrete_path) is not None

    # Also confirm tail regex matches the remaining concrete suffix when prefix is stripped.
    tail_rx = glob_regex(tail)
    tail_concrete = concrete_path
    for seg in added_parts:
        assert tail_concrete.startswith(seg + "/")
        tail_concrete = tail_concrete[len(seg) + 1 :]
    assert tail_rx.fullmatch(tail_concrete) is not None

    # glob_target must resolve cleanly for simple literal-prefix patterns.
    target = glob_target({"path": ".", "pattern": "/".join(parts)}, Path.cwd())
    assert isinstance(target, Path)


@_FAST_SETTINGS
@given(
    mode=st.sampled_from(["files_only", "count", "content", "context"]),
    entries=st.lists(
        st.tuples(
            st.sampled_from(["ok_a.py", "sub/ok_b.py", ".env", ".penna/settings.local.json", "secret.key", "--"]),
            st.integers(min_value=1, max_value=40),
        ),
        min_size=0,
        max_size=25,
    ),
)
def test_filter_rg_lines_subsequence_across_modes(
    tmp_path: Path,
    mode: str,
    entries: list[tuple[str, int]],
) -> None:
    """filter_rg_lines drops denied/secret/local-settings lines and keeps allowed lines in order."""
    (tmp_path / "sub").mkdir(exist_ok=True)
    (tmp_path / ".penna").mkdir(exist_ok=True)
    for rel in ("ok_a.py", "sub/ok_b.py", ".env", ".penna/settings.local.json", "secret.key"):
        (tmp_path / rel).write_text("line\n", encoding="utf-8")

    files_only = mode == "files_only"
    count = mode == "count"
    context = 2 if mode == "context" else 0
    denied_target = (tmp_path / "secret.key").resolve()

    def _denied(p: Path) -> bool:
        return p.resolve() == denied_target

    raw_lines: list[str] = []
    expected_allowed: list[str] = []
    for name, lineno in entries:
        if name == "--":
            raw_lines.append("--")
            continue
        if files_only:
            ln = name
        elif count:
            ln = f"{name}:{lineno}"
        elif context:
            sep = ":" if lineno % 2 == 0 else "-"
            ln = f"{name}{sep}{lineno}{sep}match text"
        else:
            ln = f"{name}:{lineno}:match text"
        raw_lines.append(ln)
        if name in ("ok_a.py", "sub/ok_b.py"):
            expected_allowed.append(ln)

    out = filter_rg_lines(
        raw_lines,
        tmp_path,
        tmp_path,
        files_only=files_only,
        count=count,
        context=context,
        denied=_denied,
    )

    non_sep = [ln for ln in out if ln != "--"]
    assert non_sep == expected_allowed
    if out:
        assert out[0] != "--"
        assert out[-1] != "--"
        assert all(not (out[i] == "--" and out[i + 1] == "--") for i in range(len(out) - 1))


# ---------------------------------------------------------------------------
# 5. tools.mcp.client (state machine + close idempotence)
# ---------------------------------------------------------------------------


def _jsonrpc_resp(rid: object, result: dict[str, object], sid: str = "s1") -> httpx.Response:
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": rid, "result": result},
        headers={"content-type": "application/json", "mcp-session-id": sid},
    )


class _FaultyMcpTransport(httpx.AsyncBaseTransport):
    """Minimal httpx transport stub with programmable tool sets, cursor cycles, and close errors."""

    def __init__(
        self,
        *,
        tool_sets: dict[str, list[str]],
        cursor_cycle: dict[str, bool],
        fail_init: dict[str, bool],
        fail_list: dict[str, bool],
        fail_notify: dict[str, bool],
        fail_close: dict[str, bool],
    ) -> None:
        self.tool_sets = tool_sets
        self.cursor_cycle = cursor_cycle
        self.fail_init = fail_init
        self.fail_list = fail_list
        self.fail_notify = fail_notify
        self.fail_close = fail_close
        self.close_calls = 0

    def _server_from_req(self, req: httpx.Request) -> str:
        return req.url.host.split(".", 1)[0]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        srv = self._server_from_req(request)
        if request.method == "DELETE":
            if self.fail_close.get(srv):
                raise httpx.ConnectError("simulated delete failure")
            return httpx.Response(204)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            if self.fail_notify.get(srv):
                return httpx.Response(500, text="notify failed")
            return httpx.Response(202)
        if method == "initialize":
            if self.fail_init.get(srv):
                return httpx.Response(500, text="init failed")
            return _jsonrpc_resp(rid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}, sid=f"sid-{srv}")
        if method == "tools/list":
            if self.fail_list.get(srv):
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "boom"}})
            names = self.tool_sets.get(srv, [])
            if self.cursor_cycle.get(srv) and names:
                cursor = (body.get("params") or {}).get("cursor")
                if cursor is None:
                    return _jsonrpc_resp(rid, {"tools": [{"name": names[0], "description": "d"}], "nextCursor": "c1"})
                if cursor == "c1":
                    rest = [{"name": n, "description": "d"} for n in names[1:]]
                    return _jsonrpc_resp(rid, {"tools": rest, "nextCursor": "c1"})
            return _jsonrpc_resp(rid, {"tools": [{"name": n, "description": "d"} for n in names]})
        return _jsonrpc_resp(rid, {})

    async def aclose(self) -> None:
        self.close_calls += 1
        if any(self.fail_close.values()):
            raise RuntimeError("simulated transport aclose failure")


_MCP_SERVERS = ("alpha", "beta")


class _MCPManagerStateMachine(RuleBasedStateMachine):
    """Stateful property test over MCPManager lifecycle, tool registry, and activation slots."""

    def __init__(self) -> None:
        super().__init__()
        self._runner = asyncio.Runner()
        self.tool_sets: dict[str, list[str]] = {s: [] for s in _MCP_SERVERS}
        self.cursor_cycle: dict[str, bool] = {s: False for s in _MCP_SERVERS}
        self.fail_init: dict[str, bool] = {s: False for s in _MCP_SERVERS}
        self.fail_list: dict[str, bool] = {s: False for s in _MCP_SERVERS}
        self.fail_notify: dict[str, bool] = {s: False for s in _MCP_SERVERS}
        self.fail_close: dict[str, bool] = {s: False for s in _MCP_SERVERS}
        self.transport = _FaultyMcpTransport(
            tool_sets=self.tool_sets,
            cursor_cycle=self.cursor_cycle,
            fail_init=self.fail_init,
            fail_list=self.fail_list,
            fail_notify=self.fail_notify,
            fail_close=self.fail_close,
        )
        self.configs: dict[str, dict[str, object]] = {
            s: {"transport": "streamable_http", "url": f"https://{s}.example/mcp"}
            for s in _MCP_SERVERS
        }
        self.registry = ToolRegistry(max_activated=3)
        self.manager = MCPManager(self.configs, http_transport=self.transport)
        self.expected_tools: dict[str, set[str]] = {}

    @initialize()
    def init_ok(self) -> None:
        pass

    @rule(
        server=st.sampled_from(_MCP_SERVERS),
        tools=st.lists(st.sampled_from(["t1", "t2", "t3"]), max_size=3, unique=True),
        disabled=st.booleans(),
        cycle=st.booleans(),
        bad_init=st.booleans(),
        bad_list=st.booleans(),
        bad_close=st.booleans(),
    )
    def start_one(
        self,
        server: str,
        tools: list[str],
        disabled: bool,
        cycle: bool,
        bad_init: bool,
        bad_list: bool,
        bad_close: bool,
    ) -> None:
        self.tool_sets[server] = tools
        self.cursor_cycle[server] = cycle
        self.fail_init[server] = bad_init
        self.fail_list[server] = bad_list
        self.fail_close[server] = bad_close
        cfg = {**self.configs[server], **({"disabled": True} if disabled else {})}
        st_res = self._runner.run(self.manager.start_one(server, cfg, self.registry))
        if disabled:
            self.expected_tools.pop(server, None)
            assert not st_res.connected
        elif not bad_init and not bad_list:
            assert st_res.connected
            self.expected_tools[server] = {f"mcp__{server}__{n}" for n in tools}
        # Note: on transient start_one failure for a previously connected server,
        # MCPManager keeps the existing healthy client and its tools until replaced/dropped.

    @rule(
        server=st.sampled_from(_MCP_SERVERS),
        tools=st.lists(st.sampled_from(["t1", "t2", "t4"]), max_size=3, unique=True),
        bad_init=st.booleans(),
        bad_list=st.booleans(),
    )
    def reconnect(self, server: str, tools: list[str], bad_init: bool, bad_list: bool) -> None:
        self.tool_sets[server] = tools
        self.fail_init[server] = bad_init
        self.fail_list[server] = bad_list
        self._runner.run(self.manager.reconnect(self.registry, server))
        if not bad_init and not bad_list:
            self.expected_tools[server] = {f"mcp__{server}__{n}" for n in tools}
        else:
            self.expected_tools.pop(server, None)

    @rule(server=st.sampled_from(_MCP_SERVERS))
    def drop_server(self, server: str) -> None:
        self.manager.drop_server(server, self.registry)
        self.expected_tools.pop(server, None)
        # Drain any scheduled close task synchronously so teardown stays clean.
        self._runner.run(asyncio.sleep(0))

    @rule(server=st.sampled_from(_MCP_SERVERS))
    def activate_server_tools(self, server: str) -> None:
        names = [n for n in self.registry.names() if n.startswith(f"mcp__{server}__")]
        if names:
            self.registry.activate(names)

    @rule(server=st.sampled_from(_MCP_SERVERS), bad_notify=st.booleans())
    def notify_and_list(self, server: str, bad_notify: bool) -> None:
        client = self.manager.clients.get(server)
        if client is None:
            return
        self.fail_notify[server] = bad_notify
        try:
            self._runner.run(client.notify("notifications/initialized"))
        except (MCPError, httpx.HTTPError, OSError, TimeoutError):
            pass
        self.fail_list[server] = False
        listed = self._runner.run(client.list_tools())
        assert len(listed) <= int_constant("IO_FANOUT") + 100

    @rule()
    def close_all(self) -> None:
        self._runner.run(self.manager.close_all())
        for srv in _MCP_SERVERS:
            self.manager._unregister_server_tools(srv, self.registry)
            self.expected_tools.pop(srv, None)

    @invariant()
    def registry_and_slots_consistent(self) -> None:
        reg_names = set(self.registry.names())
        for srv in _MCP_SERVERS:
            prefix = f"mcp__{srv}__"
            actual = {n for n in reg_names if n.startswith(prefix)}
            expected = self.expected_tools.get(srv, set())
            if srv not in self.manager.clients:
                assert actual == set(), f"stale tools for stopped server {srv}: {actual}"
            else:
                assert actual == expected, f"tool mismatch for {srv}: {actual} != {expected}"
        assert 0 <= self.registry.activated_count <= self.registry.max_activated
        assert set(self.registry._activated).issubset(reg_names)

    def teardown(self) -> None:
        try:
            # Close twice to verify idempotence even under injected close failures.
            self._runner.run(self.manager.close_all())
            self._runner.run(self.manager.close_all())
            assert not self.manager.clients
        finally:
            self._runner.close()


_MCPManagerStateMachine.TestCase.settings = settings(
    derandomize=True,
    deadline=None,
    max_examples=25,
    stateful_step_count=12,
)
TestMCPManagerStateMachine = _MCPManagerStateMachine.TestCase


@_FAST_SETTINGS
@given(
    fail_delete=st.booleans(),
    fail_aclose=st.booleans(),
    extra_closes=st.integers(min_value=1, max_value=3),
    cycle=st.booleans(),
)
def test_mcp_http_client_close_idempotent_and_cursor_cycle_safe(
    fail_delete: bool,
    fail_aclose: bool,
    extra_closes: int,
    cycle: bool,
) -> None:
    """MCPHttpClient.close() is idempotent and non-throwing, and list_tools terminates on cycles."""
    transport = _FaultyMcpTransport(
        tool_sets={"cyc": ["x", "y"]},
        cursor_cycle={"cyc": cycle},
        fail_init={"cyc": False},
        fail_list={"cyc": False},
        fail_notify={"cyc": False},
        fail_close={"cyc": fail_delete or fail_aclose},
    )

    async def _run() -> None:
        client = MCPHttpClient("cyc", "https://cyc.example/mcp", transport=transport)
        await client.start()
        await client.initialize()
        tools = await client.list_tools()
        assert [t["name"] for t in tools] == ["x", "y"]
        for _ in range(extra_closes):
            await client.close()
        assert not client.running

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. context.settings — multi-scope atomic write & rollback
# ---------------------------------------------------------------------------


_SCOPE_NAMES: tuple[settings_mod.Scope, ...] = ("user", "project", "local")
_ROLE_NAMES = ("lead", "subagent", "compact", "memory")
_ENCODINGS = ("utf-8", "utf-8-sig", "utf-16-le-bom", "utf-16-be-bom")


def _encode_json_text(text: str, enc_kind: str) -> bytes:
    if enc_kind == "utf-8":
        return text.encode("utf-8")
    if enc_kind == "utf-8-sig":
        return text.encode("utf-8-sig")
    if enc_kind == "utf-16-le-bom":
        return codecs.BOM_UTF16_LE + text.encode("utf-16-le")
    return codecs.BOM_UTF16_BE + text.encode("utf-16-be")


def _decode_json_bytes(raw: bytes) -> dict[str, object]:
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    data = json.loads(text)
    assert isinstance(data, dict)
    return data


@st.composite
def _settings_scenario_strategy(draw: st.DrawFn) -> dict[str, object]:
    op = draw(st.sampled_from(["delete", "rename"]))
    present = {s: draw(st.booleans()) for s in _SCOPE_NAMES}
    encodings = {s: draw(st.sampled_from(_ENCODINGS)) for s in _SCOPE_NAMES}
    owners = draw(st.lists(st.sampled_from(_SCOPE_NAMES), min_size=1, max_size=3, unique=True))
    for s in owners:
        present[s] = True
    refs: dict[str, dict[str, str]] = {}
    fallbacks: dict[str, list[str]] = {}
    for s in _SCOPE_NAMES:
        if not present[s]:
            continue
        r_map: dict[str, str] = {}
        for role in _ROLE_NAMES:
            if draw(st.booleans()):
                r_map[role] = "alpha" if draw(st.booleans()) else "other"
        if r_map:
            refs[s] = r_map
        if draw(st.booleans()):
            fallbacks[s] = draw(
                st.lists(st.sampled_from(["alpha", "other"]), min_size=1, max_size=3)
            )
    target_scope = draw(st.sampled_from(owners)) if op == "rename" else draw(
        st.one_of(st.none(), st.sampled_from(_SCOPE_NAMES))
    )
    fail_idx = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=2)))
    return {
        "op": op,
        "present": present,
        "encodings": encodings,
        "owners": owners,
        "refs": refs,
        "fallbacks": fallbacks,
        "target_scope": target_scope,
        "fail_idx": fail_idx,
    }


@_FAST_SETTINGS
@given(scenario=_settings_scenario_strategy())
def test_multi_scope_atomic_write_and_rollback(
    tmp_path: Path,
    scenario: dict[str, object],
) -> None:
    """Multi-scope delete/rename updates references consistently or rolls back byte-for-byte on failure."""
    case_dir = tmp_path / "case"
    case_dir.mkdir(exist_ok=True)
    # Remove any leftover files from previous Hypothesis examples using the same tmp_path.
    for child in list(case_dir.iterdir()):
        child.unlink()

    scope_paths: dict[settings_mod.Scope, Path] = {
        s: case_dir / f"{s}.json" for s in _SCOPE_NAMES
    }
    present = scenario["present"]
    encodings = scenario["encodings"]
    owners = scenario["owners"]
    refs = scenario["refs"]
    fallbacks = scenario["fallbacks"]
    assert isinstance(present, dict)
    assert isinstance(encodings, dict)
    assert isinstance(owners, list)
    assert isinstance(refs, dict)
    assert isinstance(fallbacks, dict)

    orig_bytes: dict[settings_mod.Scope, bytes | None] = {}
    for s in _SCOPE_NAMES:
        p = scope_paths[s]
        if not present[s]:
            orig_bytes[s] = None
            continue
        models: dict[str, object] = {}
        nodes: dict[str, object] = {"other": {"base_url": "http://127.0.0.1:8080/v1", "model": "m0"}}
        if s in owners:
            nodes["alpha"] = {"base_url": "http://127.0.0.1:8081/v1", "model": "m1"}
        models["nodes"] = nodes
        if s in refs:
            models["routing"] = dict(refs[s])
        if s in fallbacks:
            models["fallback_order"] = list(fallbacks[s])
        raw = _encode_json_text(json.dumps({"models": models}, ensure_ascii=False, indent=2), encodings[s])
        p.write_bytes(raw)
        orig_bytes[s] = raw

    fail_idx = scenario["fail_idx"]
    real_replace = os.replace
    forward_writes = 0
    injected_failure = False

    def _faulty_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal forward_writes, injected_failure
        dst_path = Path(dst)
        if dst_path.parent == case_dir and dst_path.suffix == ".json" and not injected_failure:
            if isinstance(fail_idx, int) and forward_writes == fail_idx:
                injected_failure = True
                raise OSError("injected disk full")
            forward_writes += 1
        real_replace(src, dst)

    op = scenario["op"]
    target_scope = scenario["target_scope"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings_mod.os, "replace", _faulty_replace)
        if op == "delete":
            typed_target: settings_mod.Scope | None = None
            if target_scope in _SCOPE_NAMES:
                typed_target = target_scope
            res = settings_mod.delete_node_across_scopes(
                "alpha",
                case_dir,
                home=case_dir,
                target_scope=typed_target,
                scope_paths=scope_paths,
            )
            ok = res.ok
        else:
            assert isinstance(target_scope, str)
            ok, _err = settings_mod.rename_node_across_scopes(
                "alpha",
                "beta",
                {"base_url": "http://127.0.0.1:8081/v1", "model": "m2"},
                target_scope,
                case_dir,
                home=case_dir,
                scope_paths=scope_paths,
            )

    # Zero stray temporary files may remain regardless of success or rollback.
    stray_tmps = [p for p in case_dir.iterdir() if p.name.endswith(".tmp") or ".tmp" in p.name]
    assert stray_tmps == []

    if injected_failure:
        assert not ok
        for s in _SCOPE_NAMES:
            p = scope_paths[s]
            expected_raw = orig_bytes[s]
            if expected_raw is None:
                assert not p.exists(), f"{s} should not exist after rollback"
            else:
                assert p.read_bytes() == expected_raw, f"{s} bytes mismatch after rollback"
    else:
        assert ok
        ordered_owners = [s for s in _SCOPE_NAMES if s in owners]
        if op == "delete":
            del_scope = target_scope if target_scope is not None else ordered_owners[-1]
            remaining_owners = [s for s in ordered_owners if s != del_scope]
            if not remaining_owners:
                assert settings_mod.find_node_route_references("alpha", case_dir, home=case_dir, scope_paths=scope_paths) == []
                for s in _SCOPE_NAMES:
                    if scope_paths[s].exists():
                        doc = _decode_json_bytes(scope_paths[s].read_bytes())
                        models_doc = doc.get("models")
                        if isinstance(models_doc, dict):
                            fb_doc = models_doc.get("fallback_order")
                            if isinstance(fb_doc, list):
                                assert "alpha" not in fb_doc
            else:
                assert settings_mod.node_owning_scope("alpha", case_dir, home=case_dir, scope_paths=scope_paths) == remaining_owners[-1]
        else:
            assert target_scope in _SCOPE_NAMES
            remaining_owners = [s for s in ordered_owners if s != target_scope]
            target_doc = _decode_json_bytes(scope_paths[target_scope].read_bytes())
            target_models = target_doc.get("models")
            assert isinstance(target_models, dict)
            target_nodes = target_models.get("nodes")
            assert isinstance(target_nodes, dict)
            assert "beta" in target_nodes
            assert "alpha" not in target_nodes
            if not remaining_owners:
                assert settings_mod.find_node_route_references("alpha", case_dir, home=case_dir, scope_paths=scope_paths) == []
                new_refs = settings_mod.find_node_route_references("beta", case_dir, home=case_dir, scope_paths=scope_paths)
                expected_ref_count = sum(
                    1 for s_refs in refs.values() for v in s_refs.values() if v == "alpha"
                )
                assert len(new_refs) == expected_ref_count
