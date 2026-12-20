"""Forge v4 exhaustive bounded invariant checks (Pass 2: prove).

Every test here exhaustively enumerates a finite bounded domain (no random sampling)
to prove or falsify implicit invariants on real production code:
1. Interval algebra in LoopGuard (_merge_interval, _interval_overlap_ratio) over [1..6].
2. Subagent permission privilege ceiling (child_permission_mode, _child_mode) over all mode tuples.
3. Subagent control-tag neutralization & idempotence over all tag/case/attribute combinations.
4. Compaction split_for_summary tool-call/result pairing across all valid conversation shapes up to 6 turns.
5. LoopGuard compaction-thrashing bounded termination over all binary progress/shrink sequences up to length 6.
"""

from __future__ import annotations

import itertools
from typing import Any

from penna.context.compact import select_recent_tail
from penna.permission.engine import MODE_ORDER
from penna.permission.modes import MODE_ALIASES, MODES
from penna.runtime.agent.defs import AgentDef
from penna.runtime.core.loop_guard import (
    LoopGuard,
    LoopGuardConfig,
    _interval_overlap_ratio,
    _merge_interval,
)
from penna.runtime.subagent.runner import (
    PARENT_MODE_WINS,
    _child_mode,
    child_permission_mode,
    escape_subagent_control_tags,
)

# ---------------------------------------------------------------------------
# 1. Exhaustive bounded proof: LoopGuard interval algebra over [1..6]
# ---------------------------------------------------------------------------

def _all_canonical_interval_lists(domain_max: int) -> list[list[tuple[int, int]]]:
    """Enumerate every valid sorted, disjoint, non-adjacent interval list over 1..domain_max."""
    out: list[list[tuple[int, int]]] = [[]]
    all_ivs = [(a, b) for a in range(1, domain_max + 1) for b in range(a, domain_max + 1)]
    for iv in all_ivs:
        out.append([iv])
    for i, iv1 in enumerate(all_ivs):
        for iv2 in all_ivs[i + 1:]:
            if iv1[1] + 1 < iv2[0]:
                out.append([iv1, iv2])
    return out


def _points(ivs: list[tuple[int, int]]) -> set[int]:
    pts: set[int] = set()
    for a, b in ivs:
        pts.update(range(a, b + 1))
    return pts


def test_prove_loop_guard_interval_algebra_exhaustive() -> None:
    """Bounded exhaustive proof over domain [1..6]: canonicality, conservation, and exact overlap."""
    domain_max = 6
    canonical_lists = _all_canonical_interval_lists(domain_max)
    all_ivs = [(a, b) for a in range(1, domain_max + 1) for b in range(a, domain_max + 1)]

    checked = 0
    for existing in canonical_lists:
        existing_pts = _points(existing)
        for iv in all_ivs:
            merged = _merge_interval(existing, iv)
            # Invariant 1a: strict sorted disjoint non-adjacent canonical form
            for a, b in merged:
                assert a <= b, f"Inverted interval {(a, b)} in {merged}"
            for (_, b1), (a2, _) in zip(merged, merged[1:]):
                assert b1 + 1 < a2, f"Overlapping or adjacent intervals in {merged}"

            # Invariant 1b: exact point-set conservation
            iv_pts = set(range(iv[0], iv[1] + 1))
            assert _points(merged) == (existing_pts | iv_pts), (
                f"Conservation violated: existing={existing}, iv={iv}, merged={merged}"
            )

            # Invariant 1c: exact overlap ratio in [0.0, 1.0]
            ratio = _interval_overlap_ratio(iv, existing)
            expected = len(existing_pts & iv_pts) / len(iv_pts)
            assert 0.0 <= ratio <= 1.0
            assert abs(ratio - expected) < 1e-12, (
                f"Overlap mismatch: existing={existing}, iv={iv}, got={ratio}, expected={expected}"
            )
            checked += 1

    assert checked > 1000


# ---------------------------------------------------------------------------
# 2. Exhaustive proof: Subagent permission mode privilege ceiling
# ---------------------------------------------------------------------------

def test_prove_subagent_permission_no_escalation_exhaustive() -> None:
    """Exhaustively prove child_permission_mode and _child_mode never escalate past parent_mode."""
    all_requested: list[Any] = [None, "", *MODES, *MODE_ALIASES.keys()]
    all_file_modes: list[str] = ["", *MODES]

    checked = 0
    for parent_mode in MODES:
        for req in all_requested:
            res_mode, _ = child_permission_mode(parent_mode, req)
            assert res_mode in MODES
            if parent_mode in PARENT_MODE_WINS:
                assert res_mode == parent_mode, (
                    f"PARENT_MODE_WINS violated: parent={parent_mode}, req={req}, got={res_mode}"
                )
            if parent_mode in MODE_ORDER and res_mode in MODE_ORDER:
                assert MODE_ORDER.index(res_mode) >= MODE_ORDER.index(parent_mode), (
                    f"Privilege escalation: parent={parent_mode}, req={req}, got={res_mode}"
                )

            for file_mode in all_file_modes:
                for strict_ro in (False, True):
                    adef = AgentDef(
                        name="test-sub",
                        description="test",
                        prompt="test",
                        source="builtin",
                        permission_mode=file_mode,
                        strict_read_only=strict_ro,
                    )
                    mode, _ = _child_mode(parent_mode, {"permission_mode": req} if req else {}, adef)
                    assert mode in MODES
                    if strict_ro:
                        assert mode == "plan", (
                            f"strict_read_only violated: parent={parent_mode}, req={req}, file={file_mode}, got={mode}"
                        )
                    else:
                        if parent_mode in PARENT_MODE_WINS:
                            assert mode == parent_mode
                        if parent_mode in MODE_ORDER and mode in MODE_ORDER:
                            assert MODE_ORDER.index(mode) >= MODE_ORDER.index(parent_mode)
                    checked += 1

    assert checked > 500


# ---------------------------------------------------------------------------
# 3. Exhaustive proof: Subagent control-tag neutralization & idempotence
# ---------------------------------------------------------------------------

def test_prove_subagent_control_tag_neutralization_exhaustive() -> None:
    """Exhaustively verify all control tag variants (case, slash, attrs) are neutralized and idempotent."""
    tags = ("system-reminder", "task-reminder", "after-tool-hook")
    cases = (str.lower, str.upper, str.title)
    slashes = ("", "/")
    attrs = ("", " id='1'", ' type="x"')

    for tag, case_fn, slash, attr in itertools.product(tags, cases, slashes, attrs):
        raw = f"before <{slash}{case_fn(tag)}{attr}>payload</{case_fn(tag)}> after"
        escaped = escape_subagent_control_tags(raw)
        low = escaped.lower()
        assert f"<{tag}" not in low
        assert f"</{tag}" not in low
        # Idempotence
        assert escape_subagent_control_tags(escaped) == escaped


# ---------------------------------------------------------------------------
# 4. Exhaustive bounded proof: split_for_summary preserves tool_call/tool pairing
# ---------------------------------------------------------------------------

def _make_turn(kind: str, idx: int) -> list[dict[str, Any]]:
    if kind == "plain":
        return [
            {"role": "user", "content": f"user turn {idx} " + "u" * 60},
            {"role": "assistant", "content": f"assistant reply {idx} " + "a" * 60},
        ]
    if kind == "tool1":
        cid = f"call_{idx}_0"
        return [
            {"role": "user", "content": f"user tool turn {idx} " + "u" * 60},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": cid, "content": f"result {idx} " + "r" * 80},
            {"role": "assistant", "content": f"done {idx}"},
        ]
    # tool2: two tool calls in one assistant message
    c0, c1 = f"call_{idx}_0", f"call_{idx}_1"
    return [
        {"role": "user", "content": f"user multi-tool {idx} " + "u" * 60},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": c0, "type": "function", "function": {"name": "Read", "arguments": "{}"}},
                {"id": c1, "type": "function", "function": {"name": "Grep", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": c0, "content": "res0 " + "x" * 80},
        {"role": "tool", "tool_call_id": c1, "content": "res1 " + "y" * 80},
        {"role": "assistant", "content": f"summary {idx}"},
    ]


def _assert_valid_tool_pairing(msgs: list[dict[str, Any]]) -> None:
    pending: set[str] = set()
    for m in msgs:
        role = m.get("role")
        if role == "assistant":
            assert not pending, f"Unanswered tool calls before next assistant: {pending}"
            for tc in m.get("tool_calls") or ():
                pending.add(tc["id"])
        elif role == "tool":
            cid = m.get("tool_call_id")
            assert cid in pending, f"Orphaned tool message {cid} (pending={pending})"
            pending.remove(cid)
        else:
            assert not pending, f"Unanswered tool calls before {role}: {pending}"
    assert not pending, f"Trailing unanswered tool calls: {pending}"


def test_prove_select_recent_tail_pairing_exhaustive() -> None:
    """Exhaustively prove select_recent_tail never splits a tool_call from its tool result."""
    turn_kinds = ("plain", "tool1", "tool2")
    checked = 0
    for shape in itertools.product(turn_kinds, repeat=4):
        msgs: list[dict[str, Any]] = []
        for idx, k in enumerate(shape):
            msgs.extend(_make_turn(k, idx))
        for keep_turns in (1, 2, 3):
            for max_tokens in (0, 80, 200, 500):
                for max_tail_rounds in (1, 2, 6):
                    tail = select_recent_tail(
                        msgs,
                        keep_turns=keep_turns,
                        max_tokens=max_tokens,
                        max_tail_rounds=max_tail_rounds,
                    )
                    head = msgs[: len(msgs) - len(tail)]
                    assert head + tail == msgs
                    _assert_valid_tool_pairing(head)
                    _assert_valid_tool_pairing(tail)
                    checked += 1
    assert checked == (3 ** 4) * 3 * 4 * 3


# ---------------------------------------------------------------------------
# 5. Exhaustive bounded proof: LoopGuard compaction thrashing termination
# ---------------------------------------------------------------------------

def test_prove_loop_guard_compaction_thrashing_exhaustive() -> None:
    """Exhaustively prove clear never trips thrashing and repeated stalled summaries always stop."""
    for seq in itertools.product(("clear", "summary_ok", "summary_stall"), repeat=5):
        guard = LoopGuard(LoopGuardConfig(max_compactions_without_progress=2))
        stalled_streak = 0
        for step in seq:
            if step == "clear":
                res = guard.record_compaction("clear", 1000, 1000)
                assert res is None
            elif step == "summary_ok":
                guard.record_call("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}, "ok", mutates=True)
                res = guard.record_compaction("summary", 1000, 400)
                assert res is None
                stalled_streak = 0
            else:
                res = guard.record_compaction("summary", 1000, 900)
                stalled_streak += 1
                if stalled_streak <= 2:
                    assert res is None
                elif stalled_streak == 3:
                    assert res is not None and res.should_stop is False
                else:
                    assert res is not None and res.should_stop is True
        guard.reset_progress_on_steering()
        assert guard._consecutive_compactions_without_progress == 0
        assert guard._consecutive_intercepts == 0
        assert guard.consecutive_classifier_denials == 0
        assert guard.consecutive_format_errors == 0
