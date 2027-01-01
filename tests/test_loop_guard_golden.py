"""Deterministic golden snapshot tests for Tiered Loop Guard verdicts and state persistence."""

from __future__ import annotations

import ast
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from penna.config.defaults import without_overrides
from penna.runtime.core.loop_guard import (
    CompactionBreak,
    LoopBreak,
    LoopGuard,
    LoopGuardConfig,
    LoopIntercept,
    LoopJudgeVerdict,
    StepDigest,
    build_llm_judge_prompt,
    parse_llm_judge_verdict,
    should_run_llm_judge,
)
from penna.tools.files import READ_DEDUP_PREFIX

GOLDEN_PATH = Path(__file__).resolve().parent / "fixtures" / "golden" / "loop_guard_verdicts.golden.json"


def _ser_intercept(item: LoopIntercept | None) -> dict[str, Any] | None:
    if item is None:
        return None
    data = asdict(item)
    data["steps"] = list(item.steps)
    return data


def _ser_break(item: LoopBreak | CompactionBreak | None) -> dict[str, Any] | None:
    return asdict(item) if item is not None else None


def _ser_verdict(item: LoopJudgeVerdict | None) -> dict[str, Any] | None:
    return asdict(item) if item is not None else None


def _build_tier1_snapshot() -> dict[str, Any]:
    # 1. Identical repeat & Read dedup stub
    g_repeat = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, max_identical_calls=3))
    r1 = g_repeat.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20})
    g_repeat.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\talpha\n2\tbeta")
    r2 = g_repeat.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20})
    g_repeat.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, f"{READ_DEDUP_PREFIX} lines 1-20")
    r3_boundary = g_repeat.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20})
    g_repeat.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, f"{READ_DEDUP_PREFIX} lines 1-20")
    r4_trigger = g_repeat.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20})

    # Different output breaks repeat streak
    g_diff = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, max_identical_calls=3))
    for i in range(3):
        g_diff.record_call("Bash", {"command": "echo x"}, f"out-{i}")
    diff_non_trigger = g_diff.check_before_call("Bash", {"command": "echo x"})

    # 2. Repeated error
    g_err = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, max_identical_calls=3))
    e_before = []
    for _ in range(3):
        e_before.append(_ser_intercept(g_err.check_before_call("Bash", {"command": "bad"})))
        g_err.record_error("Bash", {"command": "bad"}, "exit 1: boom")
    e_trigger = _ser_intercept(g_err.check_before_call("Bash", {"command": "bad"}))

    # 3. Suffix cycle period 2 (ping_pong) and period 3 (cycle_3)
    g_p2 = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, max_cycle_period=6))
    for _ in range(2):
        g_p2.record_call("Read", {"file_path": "a.py"}, "1\ta")
        g_p2.record_call("Read", {"file_path": "b.py"}, "1\tb")
    p2_trigger = _ser_intercept(g_p2.check_before_call("Read", {"file_path": "a.py"}))
    p2_non_trigger = _ser_intercept(g_p2.check_before_call("Read", {"file_path": "c.py"}))

    g_p3 = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False, max_cycle_period=6))
    for _ in range(2):
        g_p3.record_call("Read", {"file_path": "a.py"}, "1\ta")
        g_p3.record_call("Read", {"file_path": "b.py"}, "1\tb")
        g_p3.record_call("Read", {"file_path": "c.py"}, "1\tc")
    p3_trigger = _ser_intercept(g_p3.check_before_call("Read", {"file_path": "a.py"}))
    p3_non_trigger = _ser_intercept(g_p3.check_before_call("Read", {"file_path": "b.py"}))

    # Rules disabled
    g_off = LoopGuard(LoopGuardConfig(rules=False, state=False, llm=False, max_identical_calls=2))
    for _ in range(3):
        g_off.record_call("Bash", {"command": "echo y"}, "same")
    off_check = _ser_intercept(g_off.check_before_call("Bash", {"command": "echo y"}))

    # 4. Permission denial
    g_perm = LoopGuard(LoopGuardConfig(rules=True))
    perm_mode = asdict(g_perm.record_permission_denial("Bash", "mode", is_interactive_lead=True))
    perm_hook_1 = asdict(g_perm.record_permission_denial("Bash", "hook", is_interactive_lead=False))
    perm_hook_2 = asdict(g_perm.record_permission_denial("Bash", "hook", is_interactive_lead=False))
    perm_hook_3 = asdict(g_perm.record_permission_denial("Bash", "hook", is_interactive_lead=True))
    g_perm.record_allowed()
    perm_after_allow = asdict(g_perm.record_permission_denial("Bash", "hook", is_interactive_lead=False))

    # 5. Format error
    g_fmt = LoopGuard(LoopGuardConfig(rules=True))
    fmt_1 = _ser_break(g_fmt.record_format_error("Read", "bad json 1"))
    fmt_2 = _ser_break(g_fmt.record_format_error("Read", "bad json 2"))
    fmt_3 = _ser_break(g_fmt.record_format_error("Read", "bad json 3"))
    g_fmt.reset_format_errors()
    fmt_after_reset = _ser_break(g_fmt.record_format_error("Read", "bad json 4"))

    # 6. record_intercept (rule vs state escalation)
    g_int_rule = LoopGuard(LoopGuardConfig(rules=True, max_loop_intercepts=2))
    rule_ic = LoopIntercept("Bash", 3, (1, 2, 3), "same", "repeated", kind="identical_repeat", tier="rule")
    int_rule_seq = [_ser_break(g_int_rule.record_intercept(rule_ic)) for _ in range(3)]

    g_int_state = LoopGuard(LoopGuardConfig(state=True, max_loop_intercepts=2))
    state_ic = LoopIntercept("Read", 3, (2, 4, 6), "summary", "overlap", kind="state_read_saturation", tier="state")
    int_state_seq = [_ser_break(g_int_state.record_intercept(state_ic)) for _ in range(3)]

    # 7. record_circuit_open
    g_cb = LoopGuard(LoopGuardConfig(rules=True, max_loop_intercepts=2))
    cb_seq = [_ser_break(g_cb.record_circuit_open("Bash", failures=3 + i)) for i in range(3)]

    return {
        "identical_repeat": {
            "before_1": _ser_intercept(r1),
            "before_2": _ser_intercept(r2),
            "before_3_boundary": _ser_intercept(r3_boundary),
            "before_4_trigger": _ser_intercept(r4_trigger),
            "diff_output_non_trigger": _ser_intercept(diff_non_trigger),
            "rules_disabled": off_check,
        },
        "repeated_error": {"before_steps": e_before, "trigger": e_trigger},
        "suffix_cycle": {
            "period_2_trigger": p2_trigger,
            "period_2_non_trigger": p2_non_trigger,
            "period_3_trigger": p3_trigger,
            "period_3_non_trigger": p3_non_trigger,
        },
        "permission_denial": {
            "mode": perm_mode,
            "hook_1": perm_hook_1,
            "hook_2": perm_hook_2,
            "hook_3": perm_hook_3,
            "after_allowed": perm_after_allow,
        },
        "format_error": {
            "step_1": fmt_1,
            "step_2": fmt_2,
            "step_3": fmt_3,
            "after_reset": fmt_after_reset,
        },
        "record_intercept": {"rule_escalation": int_rule_seq, "state_escalation": int_state_seq},
        "record_circuit_open": cb_seq,
    }


def _build_tier2_snapshot() -> dict[str, Any]:
    # 1. Read interval overlap saturation & non-triggering boundary
    g_read = LoopGuard(
        LoopGuardConfig(
            rules=False,
            state=True,
            llm=False,
            state_window=12,
            state_repeat_threshold=3,
            read_overlap_ratio=0.8,
        )
    )
    # Non-overlapping reads on b.py do not saturate
    g_read.record_call("Read", {"file_path": "b.py", "offset": 1, "limit": 50}, "1\tx\n50\ty")
    g_read.record_call("Read", {"file_path": "b.py", "offset": 51, "limit": 50}, "51\tx\n100\ty")
    g_read.record_call("Read", {"file_path": "b.py", "offset": 101, "limit": 50}, "101\tx\n150\ty")
    non_overlap_sat = _ser_intercept(g_read.check_state_saturation())

    # Overlapping reads on a.py: 1-50 (novel), then 3 redundant overlapping reads
    g_read.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "1\ta\n50\tz")
    g_read.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 25}, "1\ta\n25\tb")
    g_read.record_call("Read", {"file_path": "a.py", "offset": 10, "limit": 30}, "10\tc\n39\td")
    read_boundary = _ser_intercept(g_read.check_state_saturation())
    g_read.record_call("Read", {"file_path": "a.py", "offset": 20, "limit": 30}, "20\te\n49\tf")
    read_trigger = _ser_intercept(g_read.check_state_saturation())
    read_steer = _ser_break(g_read.consume_state_steer())
    after_steer_check = _ser_intercept(g_read.check_state_saturation())

    # 2. Search saturation
    g_search2 = LoopGuard(
        LoopGuardConfig(rules=False, state=True, llm=False, state_window=12, state_repeat_threshold=3)
    )
    g_search2.record_call("Grep", {"path": "a.py", "pattern": "needle"}, "a.py:1:needle")
    g_search2.record_call("Grep", {"path": "a.py", "pattern": "needle"}, "a.py:1:needle")
    search_2_boundary = _ser_intercept(g_search2.check_state_saturation())
    g_search2.record_call("Grep", {"path": "a.py", "pattern": "needle"}, "a.py:1:needle")
    search_3_trigger = _ser_intercept(g_search2.check_state_saturation())

    # 3. Readonly density saturation
    g_dens = LoopGuard(
        LoopGuardConfig(
            rules=False,
            state=True,
            llm=False,
            state_window=12,
            state_repeat_threshold=5,
            state_density_window=4,
            state_density_ratio=0.5,
        )
    )
    g_dens.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "1\ta\n50\tb")
    g_dens.record_call("Grep", {"path": "b.py", "pattern": "p1"}, "b.py:1:p1")
    g_dens.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\ta\n20\tc")
    dens_boundary = _ser_intercept(g_dens.check_state_saturation())
    g_dens.record_call("Grep", {"path": "b.py", "pattern": "p1"}, "b.py:1:p1")
    dens_trigger = _ser_intercept(g_dens.check_state_saturation())

    # 4. Mutation invalidation
    g_mut = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    g_mut.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 30}, "1\ta\n30\tb")
    g_mut.record_call("Read", {"file_path": "b.py", "offset": 1, "limit": 30}, "1\tc\n30\td")
    intervals_before_edit = g_mut.read_intervals
    g_mut.record_call("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}, "edited", mutates=True)
    intervals_after_edit_a = g_mut.read_intervals
    g_mut.record_call("Bash", {"command": "touch b.py"}, "done", mutates=True)
    intervals_after_bash = g_mut.read_intervals

    # 5. Compaction invalidation (micro vs clear vs summary) + thrashing
    g_cmp = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False, max_compactions_without_progress=2))
    g_cmp.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\ta\n20\tb")
    g_cmp.record_call("Bash", {"command": "pwd"}, "/repo")
    cmp_micro = _ser_break(g_cmp.record_compaction("micro", 1000, 700))
    intervals_after_micro = g_cmp.read_intervals
    cmp_clear = _ser_break(g_cmp.record_compaction("clear", 1000, 1000))
    cmp_sum_1 = _ser_break(g_cmp.record_compaction("summary", 1000, 900))
    cmp_sum_2 = _ser_break(g_cmp.record_compaction("summary", 1000, 900))
    cmp_sum_3 = _ser_break(g_cmp.record_compaction("summary", 1000, 900))
    cmp_sum_4 = _ser_break(g_cmp.record_compaction("summary", 1000, 900))

    g_inv = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    g_inv.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\ta\n20\tb")
    g_inv.record_call("Bash", {"command": "pwd"}, "repo")
    g_inv.record_error("Bash", {"command": "bad"}, "err")
    g_inv.invalidate_on_compaction("micro")
    inv_after_micro = g_inv.export_state()
    g_inv.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\ta\n20\tb")
    g_inv.invalidate_on_compaction("clear")
    inv_after_clear = g_inv.export_state()
    g_inv.invalidate_on_compaction("summary")
    inv_after_summary = g_inv.export_state()

    # 6. reset_progress_on_steering
    g_rst = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    g_rst.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\ta\n20\tb")
    g_rst.record_format_error("Read", "oops")
    g_rst.reset_progress_on_steering(preserve_cross_wake=True)
    after_preserve = g_rst.export_state()
    g_rst.reset_progress_on_steering(preserve_cross_wake=False)
    after_full_reset = g_rst.export_state()

    return {
        "read_saturation": {
            "non_overlap_sat": non_overlap_sat,
            "boundary_2_redundant": read_boundary,
            "trigger_3_redundant": read_trigger,
            "consume_steer": read_steer,
            "after_steer": after_steer_check,
        },
        "search_saturation": {
            "boundary_2": search_2_boundary,
            "trigger_3": search_3_trigger,
        },
        "readonly_density": {
            "boundary_3": dens_boundary,
            "trigger_4": dens_trigger,
        },
        "mutation_invalidation": {
            "before_edit": intervals_before_edit,
            "after_edit_a": intervals_after_edit_a,
            "after_bash": intervals_after_bash,
        },
        "compaction": {
            "micro": cmp_micro,
            "intervals_after_micro": intervals_after_micro,
            "clear": cmp_clear,
            "summary_1": cmp_sum_1,
            "summary_2": cmp_sum_2,
            "summary_3": cmp_sum_3,
            "summary_4": cmp_sum_4,
            "inv_after_micro": inv_after_micro,
            "inv_after_clear": inv_after_clear,
            "inv_after_summary": inv_after_summary,
        },
        "reset_steering": {
            "after_preserve": after_preserve,
            "after_full_reset": after_full_reset,
        },
    }


def _build_tier3_snapshot() -> dict[str, Any]:
    # 1. should_run_llm_judge standalone
    standalone_checks = {
        "zero_turns": should_run_llm_judge(0, single_slot=False, lower_layers_enabled=True),
        "multi_below": should_run_llm_judge(7, single_slot=False, lower_layers_enabled=True),
        "multi_at": should_run_llm_judge(8, single_slot=False, lower_layers_enabled=True),
        "single_below": should_run_llm_judge(11, single_slot=True, lower_layers_enabled=True),
        "single_at": should_run_llm_judge(12, single_slot=True, lower_layers_enabled=True),
        "peeled_single_cap_10": should_run_llm_judge(
            10, single_slot=True, lower_layers_enabled=False, single_slot_interval=15
        ),
        "cooldown_blocked": should_run_llm_judge(
            10, single_slot=False, lower_layers_enabled=True, turns_since_last_judge=3
        ),
        "cooldown_elapsed": should_run_llm_judge(
            10, single_slot=False, lower_layers_enabled=True, turns_since_last_judge=8
        ),
    }

    # LoopGuard method should_run_llm_judge + on_turn_completed + record_llm_judge_run
    g_llm = LoopGuard(
        LoopGuardConfig(
            rules=True,
            state=True,
            llm=True,
            llm_multi_slot_interval=3,
            llm_single_slot_interval=5,
            llm_min_confidence=0.75,
            max_loop_intercepts=2,
        )
    )
    turn_progression: list[dict[str, Any]] = []
    for t in range(1, 5):
        noprogress = g_llm.on_turn_completed()
        turn_progression.append(
            {
                "turn": t,
                "turns_without_progress": noprogress,
                "multi": g_llm.should_run_llm_judge(single_slot=False),
                "single": g_llm.should_run_llm_judge(single_slot=True),
            }
        )
    g_llm.record_llm_judge_run()
    after_judge_run_multi = g_llm.should_run_llm_judge(single_slot=False)

    # 2. build_llm_judge_prompt
    sample_digest = StepDigest(
        step=1,
        tool_name="Read",
        args_brief="file_path=a.py",
        status="ok",
        digest="1\talpha",
        novel=True,
        redundant=False,
        mutates=False,
        target_path="a.py",
        search_key=None,
        result_hash="abc123",
    )
    sample_dict: dict[str, object] = {
        "step": 2,
        "tool": "Grep",
        "args": "pattern=foo, path=a.py",
        "status": "ok",
        "digest": "a.py:1:foo",
        "redundant": True,
    }
    standalone_prompt = build_llm_judge_prompt("Fix bug in a.py", [sample_digest, sample_dict])
    g_llm.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 10}, "1\tx")
    method_prompt = g_llm.build_llm_judge_prompt("Investigate a.py")

    # 3. parse_llm_judge_verdict
    parse_cases = {
        "plain_json": _ser_verdict(
            parse_llm_judge_verdict('{"stuck": true, "confidence": 0.9, "reason": "looping", "suggested_pivot": "edit a.py"}')
        ),
        "fenced_json": _ser_verdict(
            parse_llm_judge_verdict('Analysis:\n```json\n{"stuck": false, "confidence": 0.4, "reason": "ok", "suggested_pivot": ""}\n```')
        ),
        "malformed": _ser_verdict(parse_llm_judge_verdict("{bad json")),
        "bool_confidence": _ser_verdict(parse_llm_judge_verdict('{"stuck": true, "confidence": true}')),
        "out_of_range": _ser_verdict(parse_llm_judge_verdict('{"stuck": true, "confidence": 1.5}')),
        "nan_confidence": _ser_verdict(parse_llm_judge_verdict('{"stuck": true, "confidence": NaN}')),
        "non_str_reason": _ser_verdict(parse_llm_judge_verdict('{"stuck": true, "confidence": 0.8, "reason": 123}')),
        "empty": _ser_verdict(parse_llm_judge_verdict("   ")),
    }

    # 4. record_llm_verdict
    v_non_stuck = LoopJudgeVerdict(stuck=False, confidence=0.95, reason="making progress", suggested_pivot="")
    v_low_conf = LoopJudgeVerdict(stuck=True, confidence=0.5, reason="unsure", suggested_pivot="try b.py")
    v_stuck = LoopJudgeVerdict(stuck=True, confidence=0.88, reason="repeating reads", suggested_pivot="edit a.py")

    res_non_stuck = _ser_break(g_llm.record_llm_verdict(v_non_stuck))
    res_low_conf = _ser_break(g_llm.record_llm_verdict(v_low_conf))
    res_warn_1 = _ser_break(g_llm.record_llm_verdict(v_stuck))
    res_warn_2 = _ser_break(g_llm.record_llm_verdict(v_stuck))
    res_break_3 = _ser_break(g_llm.record_llm_verdict(v_stuck))

    return {
        "should_run_standalone": standalone_checks,
        "turn_progression": turn_progression,
        "after_judge_run_multi": after_judge_run_multi,
        "standalone_prompt": standalone_prompt,
        "method_prompt": method_prompt,
        "parse_cases": parse_cases,
        "verdict_decisions": {
            "non_stuck": res_non_stuck,
            "low_confidence": res_low_conf,
            "stuck_warn_1": res_warn_1,
            "stuck_warn_2": res_warn_2,
            "stuck_break_3": res_break_3,
        },
    }


def _build_persistence_snapshot() -> dict[str, Any]:
    guard = LoopGuard(
        LoopGuardConfig(
            rules=True,
            state=True,
            llm=True,
            window_size=12,
            max_identical_calls=3,
            max_compactions_without_progress=2,
            max_loop_intercepts=2,
        )
    )
    guard.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 20}, "1\talpha\n20\tomega")
    guard.record_call("Grep", {"path": "b.py", "pattern": "helper"}, "b.py:5:def helper():")
    guard.record_error("Bash", {"command": "pytest"}, "failed exit 1")
    guard.record_call("Read", {"file_path": "a.py", "offset": 5, "limit": 10}, "5\tmid\n14\tend")
    guard.on_turn_completed()
    guard.record_compaction("micro", 2000, 1200)
    guard.record_call("Read", {"file_path": "c.py", "offset": 1, "limit": 10}, "1\tc")
    guard.record_permission_denial("Bash", "hook", is_interactive_lead=False)
    guard.record_format_error("Edit", "missing new_string")

    exported = guard.export_state()
    restored = LoopGuard(
        LoopGuardConfig(
            rules=True,
            state=True,
            llm=True,
            window_size=12,
            max_identical_calls=3,
            max_compactions_without_progress=2,
            max_loop_intercepts=2,
        )
    )
    restored.import_state(exported)
    re_exported = restored.export_state()
    return {
        "exported": exported,
        "roundtrip_equal": re_exported == exported,
    }


def build_golden_snapshot() -> dict[str, Any]:
    with without_overrides():
        return {
            "tier1": _build_tier1_snapshot(),
            "tier2": _build_tier2_snapshot(),
            "tier3": _build_tier3_snapshot(),
            "persistence": _build_persistence_snapshot(),
        }


def test_loop_guard_matches_golden_snapshot() -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    actual = json.loads(json.dumps(build_golden_snapshot(), ensure_ascii=False))
    assert actual == expected


def test_loop_guard_persistence_round_trip() -> None:
    snap = _build_persistence_snapshot()
    assert snap["roundtrip_equal"] is True


def test_loop_guard_policy_has_zero_io_or_async_imports() -> None:
    policy_path = (
        Path(__file__).resolve().parents[1] / "src" / "penna" / "runtime" / "core" / "loop_guard_policy.py"
    )
    tree = ast.parse(policy_path.read_text(encoding="utf-8"), filename=str(policy_path))
    forbidden = frozenset({"asyncio", "pathlib", "shutil", "subprocess", "httpx", "urllib"})
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in forbidden:
                    offenders.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in forbidden:
                offenders.append(f"line {node.lineno}: from {node.module} import ...")
    assert offenders == [], f"Forbidden I/O or async imports in loop_guard_policy.py: {offenders}"


if __name__ == "__main__":
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(
        json.dumps(build_golden_snapshot(), indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {GOLDEN_PATH}")
