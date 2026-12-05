"""scripts/bench_session.py 的指標計算：用假的逐次呼叫清單與假的 trace 驗證，不連伺服器、不跑 penna。"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_session", ROOT / "scripts" / "bench_session.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bench = _load_bench()


def call(seq: int, *, prompt: int, cached: int, turn: int = 1, role: str = "turn", agent: str = "lead",
         system: str = "S1", tools: str = "T1", messages: tuple[str, ...] = ("m1",), completion: int = 10,
         error: str = "", usage: bool = True) -> dict[str, Any]:
    return {"seq": seq, "turn": turn, "role": role, "agent": agent, "prompt_tokens": prompt if usage else 0,
            "cached_tokens": cached if usage else 0, "completion_tokens": completion, "has_usage": usage,
            "duration_s": 2.0, "error": error, "prompt_sha": system, "tools_sha": tools,
            "message_shas": list(messages)}


def session_calls() -> list[dict[str, Any]]:
    """一段對話的呼叫：冷啟動、正常增長、記憶寫入改系統提示、延遲工具啟用改工具清單與系統提示、一次壓縮、一次記憶挑選。"""
    return [
        call(1, prompt=1000, cached=0, turn=1, messages=("m1",)),                                   # 冷啟動
        call(2, prompt=1100, cached=950, turn=1, messages=("m1", "a1", "t1")),                      # 正常
        call(3, prompt=1300, cached=1100, turn=2, messages=("m1", "a1", "t1", "a2", "u2")),         # 正常
        call(4, prompt=1500, cached=100, turn=4, system="S2",
             messages=("m1", "a1", "t1", "a2", "u2", "a3", "u3")),                                  # 記憶索引變了：重置
        call(5, prompt=600, cached=0, turn=5, role="memory_select", messages=("x",)),                # 側呼叫：算成本，不算重置
        call(6, prompt=1700, cached=0, turn=5, system="S3", tools="T2",
             messages=("m1", "a1", "t1", "a2", "u2", "a3", "u3", "a4", "u5")),                      # 工具清單與系統提示都變：重置
        call(7, prompt=1900, cached=1800, turn=5,
             messages=("m1", "a1", "t1", "a2", "u2", "a3", "u3", "a4", "u5", "a5", "t5"), system="S3", tools="T2"),
        call(8, prompt=500, cached=0, turn=6, system="S3", tools="T2", messages=("sum", "u6")),     # 訊息被改寫（壓縮）：不算重置
        call(9, prompt=900, cached=850, turn=6, role="turn", agent="lead.sub1", system="Z", tools="Z",
             messages=("z1",)),                                                                      # 子 agent 自己的對話鏈：第一次是冷啟動
    ]


def test_uncached_is_prompt_minus_cached_over_every_call():
    summary, calls = bench.analyze(session_calls(), turns_total=6, turns_completed=6, tool_calls=9, tool_errors=1,
                                   wall_s=12.34)
    assert [c["uncached"] for c in calls] == [1000, 150, 200, 1400, 600, 1700, 100, 500, 50]
    assert summary["uncached_prompt_tokens"] == 5700
    assert summary["uncached_excl_first"] == 4700           # 扣掉第一次（冷）呼叫
    assert summary["uncached_main"] == 5050                 # lead 的 7 次主呼叫
    assert summary["uncached_side"] == 600 + 50              # 記憶挑選與子 agent 的回合
    assert summary["model_calls"] == 9 and summary["main_calls"] == 7 and summary["side_calls"] == 2
    assert summary["calls_by_role"] == {"main": 7, "memory_select": 1, "subagent": 1}
    assert summary["wall_s"] == 12.3 and summary["model_time_s"] == 18.0
    assert (summary["turns_completed"], summary["tool_calls"], summary["tool_errors"]) == (6, 9, 1)
    assert summary["first_call_prompt"] == 1000 and summary["first_call_cached"] == 0


def test_reset_means_the_conversation_extended_but_the_cache_missed_and_the_cause_comes_from_hashes():
    summary, calls = bench.analyze(session_calls(), turns_total=6, turns_completed=6, tool_calls=0, tool_errors=0,
                                   wall_s=0)
    by_seq = {c["seq"]: c for c in calls}
    assert by_seq[1]["cold"] and not by_seq[1]["reset"] and by_seq[1]["cause"] == "cold_start"
    assert not by_seq[2]["reset"] and not by_seq[3]["reset"]
    assert by_seq[4]["reset"] and by_seq[4]["cause"] == "system" and not by_seq[4]["tools_changed"]
    assert by_seq[6]["reset"] and by_seq[6]["cause"] == "tools+system"
    assert not by_seq[7]["reset"] and by_seq[7]["cause"] == ""
    assert by_seq[8]["miss"] and by_seq[8]["prefix_ok"] is False and not by_seq[8]["reset"]
    assert by_seq[8]["cause"] == "messages_rewritten"
    assert not by_seq[5]["reset"] and by_seq[5]["kind"] == "side"       # 側呼叫不參與對話鏈
    assert by_seq[9]["cold"] and by_seq[9]["kind"] == "side"             # 子 agent 另一條鏈，第一次呼叫是冷啟動
    assert summary["cache_resets"] == 2
    assert [(r["seq"], r["turn"], r["cause"]) for r in summary["resets"]] == [(4, 4, "system"), (6, 5, "tools+system")]
    assert summary["rewrite_misses"] == 1
    assert summary["tools_changes"] == 1 and summary["system_changes"] == 2


def test_unchanged_prompt_with_a_cache_miss_is_blamed_on_the_server():
    calls = [call(1, prompt=1000, cached=0), call(2, prompt=1200, cached=100, messages=("m1", "a1", "t1"))]
    summary, ann = bench.analyze(calls, turns_total=1, turns_completed=1, tool_calls=0, tool_errors=0, wall_s=1)
    assert ann[1]["reset"] and ann[1]["cause"] == "server_side"
    assert summary["cache_resets"] == 1


def test_a_hit_at_exactly_half_is_not_a_reset():
    calls = [call(1, prompt=1000, cached=0), call(2, prompt=2000, cached=1000, messages=("m1", "a1", "t1"))]
    summary, _ = bench.analyze(calls, turns_total=1, turns_completed=1, tool_calls=0, tool_errors=0, wall_s=1)
    assert summary["cache_resets"] == 0


def test_a_call_without_usage_is_a_model_error_and_does_not_advance_the_chain():
    calls = [call(1, prompt=1000, cached=0),
             call(2, prompt=0, cached=0, usage=False, error="ReadTimeout: x"),
             call(3, prompt=1200, cached=1000, messages=("m1", "a1", "t1")),
             call(4, prompt=0, cached=0, usage=False)]
    summary, ann = bench.analyze(calls, turns_total=1, turns_completed=1, tool_calls=0, tool_errors=0, wall_s=1)
    assert summary["model_errors"] == 2 and summary["calls_without_usage"] == 2
    assert [d["error"] for d in summary["error_details"]] == ["ReadTimeout: x", "no usage"]
    assert not ann[2]["reset"] and ann[2]["prev_seq"] == 1
    assert "usage_missing" in bench.validity_problems(summary, {})


def test_empty_run_is_invalid():
    summary, ann = bench.analyze([], turns_total=6, turns_completed=0, tool_calls=0, tool_errors=0, wall_s=0)
    assert ann == [] and summary["uncached_prompt_tokens"] == 0 and summary["uncached_excl_first"] == 0
    assert bench.validity_problems(summary, {}) == ["no_model_calls", "turns_incomplete"]


def test_validity_looks_at_outcomes_not_only_mechanism():
    summary, _ = bench.analyze(session_calls(), turns_total=6, turns_completed=6, tool_calls=3, tool_errors=0, wall_s=1)
    assert bench.validity_problems(summary, {"fixed": True, "memory_saved": True, "repomap_ok": True}) == []
    assert bench.validity_problems(summary, {"fixed": True, "memory_saved": None, "repomap_ok": None}) == []
    assert bench.validity_problems(summary, {"fixed": False, "memory_saved": True, "repomap_ok": False}) == [
        "outcome_fixed_failed", "outcome_repomap_ok_failed"]
    assert bench.validity_problems(summary, {}, temperature_ok=False, trace_failed=True, usage_gap=5) == [
        "temperature_not_zero", "trace_write_failed", "trace_usage_mismatch"]


def test_a_server_that_never_reports_cached_tokens_is_invalid():
    calls = [call(1, prompt=1000, cached=0), call(2, prompt=1200, cached=0, messages=("m1", "a1", "t1"))]
    summary, _ = bench.analyze(calls, turns_total=1, turns_completed=1, tool_calls=0, tool_errors=0, wall_s=1)
    assert summary["cached_always_zero"]
    assert "cached_tokens_always_zero" in bench.validity_problems(summary, {})


def test_reconcile_ignores_memory_selection_which_penna_does_not_track():
    calls = [call(1, prompt=1000, cached=0), call(2, prompt=600, cached=0, role="memory_select"),
             call(3, prompt=400, cached=0, role="compact")]
    assert bench.reconcile(calls, 1400) == 0
    assert bench.reconcile(calls, 1500) == 100       # 用量樹比 trace 多：trace 漏記了呼叫


def test_aggregate_gives_median_min_max():
    runs = [{"summary": {"uncached_prompt_tokens": v, "wall_s": w}} for v, w in ((10, 1.0), (30, 3.0), (20, 2.0), (50, 9.0))]
    agg = bench.aggregate(runs, ("uncached_prompt_tokens", "wall_s", "missing"))
    assert agg["uncached_prompt_tokens"] == {"median": 25.0, "min": 10, "max": 50}
    assert agg["wall_s"] == {"median": 2.5, "min": 1.0, "max": 9.0}
    assert "missing" not in agg


def test_system_change_names_the_block():
    base = "BASE\n\n<env>\nToday: x\n</env>\n\n<memory>\n## MEMORY.md (the index)\n(empty: nothing saved yet)\n</memory>\n\n" \
           "<deferred-tools>Load via ToolSearch: A, B, RepoMap</deferred-tools>\n\nPermission mode: bypassPermissions"
    memory_written = base.replace("(empty: nothing saved yet)", "- [Testing](feedback_testing.md) - pytest -q")
    diff = bench.describe_system_change(base, memory_written)
    assert diff["blocks"] == ["memory-index"]
    assert diff["added"] == ["- [Testing](feedback_testing.md) - pytest -q"]
    assert diff["removed"] == ["(empty: nothing saved yet)"]
    activated = base.replace("A, B, RepoMap", "A, B")
    assert bench.describe_system_change(base, activated)["blocks"] == ["deferred-tools"]
    assert bench.describe_system_change(base, base) == {"blocks": [], "removed": [], "added": [],
                                                        "chars_before": len(base), "chars_after": len(base)}


def test_tools_change_lists_added_removed_and_reorder():
    assert bench.describe_tools_change(["Read", "Bash"], ["Read", "Bash", "RepoMap"]) == {
        "added": ["RepoMap"], "removed": [], "reordered": False, "count_before": 2, "count_after": 3}
    assert bench.describe_tools_change(["Read", "Bash"], ["Bash", "Read"])["reordered"] is True


def fake_trace(tmp_path: Path) -> Path:
    trace = tmp_path / "trace"
    (trace / "prompts").mkdir(parents=True)
    (trace / "tools").mkdir()
    (trace / "prompts" / "S1.txt").write_text("<memory>\n## MEMORY.md (the index)\n(empty: nothing saved yet)\n</memory>",
                                              encoding="utf-8")
    (trace / "prompts" / "S2.txt").write_text("<memory>\n## MEMORY.md (the index)\n- [a](a.md) - x\n</memory>",
                                              encoding="utf-8")
    for sha, names in (("T1", ["Read", "ToolSearch"]), ("T2", ["Read", "ToolSearch", "RepoMap"])):
        (trace / "tools" / f"{sha}.json").write_text(
            json.dumps([{"type": "function", "function": {"name": n}} for n in names]), encoding="utf-8")
    usage = lambda p, c: {"prompt_tokens": p, "completion_tokens": 5, "cached_tokens": c}   # noqa: E731
    rows = [
        {"seq": 1, "type": "process_start"},
        {"seq": 2, "type": "request", "agent": "lead", "depth": 0},
        {"seq": 3, "type": "model_call", "agent": "lead", "role": "turn", "usage": usage(100, 0), "duration_s": 1.5,
         "sampling": {"temperature": 0.0}, "prompt_sha": "S1", "tools_sha": "T1", "message_shas": ["a"]},
        {"seq": 4, "type": "tool_result", "agent": "lead", "name": "Read", "is_error": False, "duration_s": 0.1},
        {"seq": 5, "type": "done", "agent": "lead", "stop_reason": "end_turn", "turns": 2},
        {"seq": 6, "type": "request", "agent": "lead", "depth": 0},
        {"seq": 7, "type": "request", "agent": "lead.sub1", "depth": 1},
        {"seq": 8, "type": "model_call", "agent": "lead", "role": "memory_select", "usage": usage(50, 0)},
        {"seq": 9, "type": "model_call", "agent": "lead", "role": "turn", "usage": usage(160, 10), "error": "",
         "sampling": {"temperature": 0.0}, "prompt_sha": "S2", "tools_sha": "T2", "message_shas": ["a", "b", "c"]},
        {"seq": 10, "type": "model_call", "agent": "lead", "role": "turn", "usage": {}, "error": "ReadTimeout: x"},
    ]
    (trace / "events.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken", encoding="utf-8")
    return trace


def test_read_trace_maps_calls_to_user_turns_and_skips_broken_lines(tmp_path):
    data = bench.read_trace(fake_trace(tmp_path))
    assert [(c["seq"], c["turn"], c["role"]) for c in data["calls"]] == [
        (3, 1, "turn"), (8, 2, "memory_select"), (9, 2, "turn"), (10, 2, "turn")]
    assert data["calls"][1]["has_usage"] and not data["calls"][3]["has_usage"]
    assert data["calls"][2]["cached_tokens"] == 10 and data["calls"][0]["temperature"] == 0.0
    assert data["tools"] == [{"seq": 4, "turn": 1, "agent": "lead", "name": "Read", "is_error": False, "duration_s": 0.1}]
    assert data["dones"] == [{"turn": 1, "stop_reason": "end_turn", "turns": 2}]


def test_attach_changes_reads_the_prompt_and_tool_files(tmp_path):
    trace = fake_trace(tmp_path)
    data = bench.read_trace(trace)
    _, calls = bench.analyze(data["calls"], turns_total=2, turns_completed=2, tool_calls=1, tool_errors=0, wall_s=1)
    bench.attach_changes(calls, trace)
    second = next(c for c in calls if c["seq"] == 9)
    assert second["cause"] == "tools+system" and second["reset"]
    assert second["system_diff"]["blocks"] == ["memory-index"]
    assert second["tools_diff"]["added"] == ["RepoMap"]


def test_the_script_has_one_turn_per_cost_event():
    names = [n for n, _ in bench.TURNS]
    assert names == ["read", "test", "fix", "remember", "deferred", "followup"]
    assert set(bench.OUTCOME_TURN.values()) <= set(names)
    assert "RepoMap" in dict(bench.TURNS)["deferred"]


def test_fixture_repo_has_exactly_one_failing_test_and_the_known_fix_passes(tmp_path):
    work = tmp_path / "repo"
    shutil.copytree(bench.FIXTURE, work)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}, "PYTHONDONTWRITEBYTECODE": "1"}

    def run() -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=work, env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)

    before = run()
    assert before.returncode == 1 and "1 failed" in before.stdout and "test_total_value_keeps_cents" in before.stdout
    stock = work / "inventory" / "stock.py"
    text = stock.read_text(encoding="utf-8")
    assert "round(sum(i.quantity * i.unit_price for i in self._items.values()))" in text
    stock.write_text(text.replace("round(sum(i.quantity * i.unit_price for i in self._items.values()))",
                                  "round(sum(i.quantity * i.unit_price for i in self._items.values()), 2)"),
                     encoding="utf-8")
    after = run()
    assert after.returncode == 0, after.stdout


@pytest.mark.parametrize("base_url,root", [("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080"),
                                           ("http://h:1/v1/", "http://h:1"), ("http://h:1", "http://h:1")])
def test_server_root_strips_the_v1_suffix(base_url, root):
    assert bench.server_root(base_url) == root
