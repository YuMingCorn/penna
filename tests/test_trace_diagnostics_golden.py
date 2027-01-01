"""Deterministic golden differential tests for trace cache attribution and diffing (#90)."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

from penna.trace.cache_attribution import analyze_cache_run
from penna.trace.diagnostics import analyze_cache, diff_traces, load_trace_run
from penna.trace.html_report import render_html_document

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden" / "trace_cache_attribution.golden.json"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _write_trace_run(
    run_dir: Path,
    *,
    run_id: str,
    events: list[dict[str, object]],
    tool_files: dict[str, list[dict[str, object]]] | None = None,
) -> Path:
    for sub in ("prompts", "messages", "tools", "outputs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"schema": 2, "run_id": run_id, "harness_version": "0.15.1"}),
        encoding="utf-8",
    )
    for sha, payload in (tool_files or {}).items():
        (run_dir / "tools" / f"{sha}.json").write_text(json.dumps(payload), encoding="utf-8")
    lines = [json.dumps(ev, sort_keys=True) for ev in events]
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return run_dir


def _build_comprehensive_events() -> tuple[list[dict[str, object]], dict[str, list[dict[str, object]]]]:
    p1 = _sha("prompt-v1")
    p2 = _sha("prompt-v2")
    p3 = _sha("prompt-v3")
    p4 = _sha("prompt-v4")
    t1 = _sha("tools-v1")
    t2 = _sha("tools-v2")
    m = [_sha(f"msg-{i}") for i in range(12)]
    tool_files: dict[str, list[dict[str, object]]] = {
        t1: [{"function": {"name": "Read"}}, {"function": {"name": "Edit"}}],
        t2: [{"function": {"name": "Read"}}, {"function": {"name": "Grep"}}, {"name": "Bash"}],
    }
    url_a = "http://127.0.0.1:8080/v1"
    url_b = "http://127.0.0.1:8081/v1"

    def _call(
        seq: int,
        ts: float,
        *,
        agent: str = "lead",
        role: str = "turn",
        model: str = "qwen-test",
        base_url: str = url_a,
        prompt_sha: str = p1,
        tools_sha: str = t1,
        message_shas: list[str] | None = None,
        prompt_tokens: int = 1000,
        completion_tokens: int = 100,
        cached_tokens: int = 0,
        duration_s: float = 0.5,
    ) -> dict[str, object]:
        return {
            "seq": seq,
            "ts": ts,
            "type": "model_call",
            "agent": agent,
            "role": role,
            "model": model,
            "base_url": base_url,
            "engine": "llamacpp",
            "node": "local",
            "prompt_sha": prompt_sha,
            "tools_sha": tools_sha,
            "message_shas": list(message_shas or []),
            "response_sha": _sha(f"resp-{seq}"),
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cached_tokens": cached_tokens,
            },
            "finish": "stop",
            "tool_calls": 0,
            "duration_s": duration_s,
        }

    events: list[dict[str, object]] = [
        {"seq": 1, "ts": 1.0, "type": "request", "agent": "lead", "guards": {"loop_guard": True}, "engine": {"name": "llamacpp"}},
        # 1) Lead Turn 1 (initial)
        _call(2, 2.0, message_shas=m[:2], prompt_tokens=1000, completion_tokens=100, cached_tokens=0),
        # 2) Lead Turn 2 (healthy hit + retained_prefix_tokens clamped > prev_total=1100)
        _call(3, 3.0, message_shas=m[:3], prompt_tokens=1200, completion_tokens=100, cached_tokens=1150),
        # 3) Lead Turn 3 (aborted_no_usage: keeps prev_by_agent on seq 3, still increments turn_index)
        _call(4, 4.0, message_shas=m[:3], prompt_tokens=0, completion_tokens=0, cached_tokens=0),
        # 4) Lead Turn 4 (healthy recovery after aborted_no_usage, compared against seq 3)
        _call(5, 5.0, message_shas=m[:4], prompt_tokens=1400, completion_tokens=100, cached_tokens=1250),
        # 5) Prompt mutation via setting_changed + >12 intervening events (with obs/tool_output filtered out)
        {"seq": 6, "ts": 5.1, "type": "obs", "agent": "lead", "category": "resource"},
        {"seq": 7, "ts": 5.2, "type": "tool_output", "agent": "lead"},
        {"seq": 8, "ts": 5.3, "type": "setting_changed", "agent": "lead", "key": "permission_mode", "old": "default", "new": "plan"},
        *[
            {"seq": 9 + i, "ts": 5.31 + i * 0.01, "type": "tool_call", "agent": "lead", "name": f"T{i}"}
            for i in range(13)
        ],
        _call(25, 6.0, prompt_sha=p2, message_shas=m[:5], prompt_tokens=1500, completion_tokens=100, cached_tokens=100),
        # 6) Prompt mutation via memory_selected + ToolSearch tools_sha change (with tool delta)
        {"seq": 26, "ts": 6.1, "type": "memory_selected", "agent": "lead", "method": "keyword", "candidates": 2, "memories": []},
        {"seq": 27, "ts": 6.2, "type": "tool_call", "agent": "lead", "name": "ToolSearch"},
        _call(28, 7.0, prompt_sha=p3, tools_sha=t2, message_shas=m[:6], prompt_tokens=1600, completion_tokens=100, cached_tokens=200),
        # 7) Multi-cause turn: prompt_mutation (skill_loaded) + compaction (counted cold prefill: prompt > cached)
        {"seq": 29, "ts": 7.1, "type": "skill_loaded", "agent": "lead", "name": "demo-skill", "via": "explicit", "source": "project"},
        {"seq": 30, "ts": 7.2, "type": "compaction_done", "agent": "lead", "kind": "summary", "tokens_before": 1700, "tokens_after": 900},
        _call(31, 8.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[7]], prompt_tokens=900, completion_tokens=100, cached_tokens=200),
        # 8) Compaction where cached >= prompt (not counted in compaction_cold_prefills)
        {"seq": 32, "ts": 8.1, "type": "compaction_cleared", "agent": "lead", "tool_call_ids": ["tc1"]},
        _call(33, 9.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[8]], prompt_tokens=950, completion_tokens=50, cached_tokens=950),
        # 9) Workspace rewound
        {"seq": 34, "ts": 9.1, "type": "workspace_rewound", "agent": "lead", "checkpoint_id": 7, "turn": 2},
        _call(35, 10.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[9]], prompt_tokens=1000, completion_tokens=100, cached_tokens=900),
        # 10) Unexplained message_divergence
        _call(36, 11.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10]], prompt_tokens=1000, completion_tokens=100, cached_tokens=800),
        # 11) Exact 0.5 boundary (curr.cached_tokens == prev.cached_tokens * 0.5 -> NOT a drop!)
        _call(37, 12.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=400),
        # 12) aux_slot_eviction beats subagent_slot_eviction when both overlap
        _call(38, 12.4, agent="lead", role="summary", base_url=url_a, prompt_sha="", tools_sha="", message_shas=[], prompt_tokens=200, cached_tokens=0, duration_s=0.1),
        # Hash-less role="turn" from sub_shared (skipped from entries, still visible to turn_calls overlap)
        _call(39, 12.5, agent="sub_shared", role="turn", base_url=url_a, prompt_sha="", tools_sha="", message_shas=[], prompt_tokens=300, cached_tokens=0, duration_s=0.1),
        _call(40, 13.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=100),
        # 13) dropped_from_residual at inclusive boundary prev.cached_tokens == max(128, int(1100*0.10)) == 128 -> subagent_slot_eviction
        _call(41, 13.5, agent="sub_shared", role="turn", base_url=url_a, prompt_sha=p1, tools_sha=t1, message_shas=[m[0]], prompt_tokens=500, completion_tokens=50, cached_tokens=0, duration_s=0.1),
        _call(42, 14.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=128),
        _call(43, 14.5, agent="sub_shared", role="turn", base_url=url_a, prompt_sha=p1, tools_sha=t1, message_shas=[m[0], m[1]], prompt_tokens=600, completion_tokens=50, cached_tokens=500, duration_s=0.1),
        _call(44, 15.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=500),
        # 14) unexpected_cache_drop (after a non-overlapping healthy turn at ts=16.0 so prev_start=15.5 > 14.5)
        _call(45, 16.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=500),
        _call(46, 17.0, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=100),
        # 15) model_changed via base_url change (same model name)
        _call(47, 18.0, base_url=url_b, prompt_sha=p4, tools_sha=t2, message_shas=[m[0], m[10], m[11]], prompt_tokens=1100, completion_tokens=100, cached_tokens=0),
        # 16) Second agent whose Turn 1 has 0 prompt/cached tokens (must classify as 'initial', NOT 'aborted_no_usage')
        _call(48, 18.5, agent="empty_first", base_url="", prompt_sha=p1, tools_sha=t1, message_shas=[m[0]], prompt_tokens=0, completion_tokens=0, cached_tokens=0),
        _call(49, 19.0, agent="empty_first", base_url="", prompt_sha=p1, tools_sha=t1, message_shas=[m[0], m[1]], prompt_tokens=500, completion_tokens=50, cached_tokens=400),
        # 17) Duplicate seq + out-of-order seq row to exercise unsorted _index_events_by_seq
        {"seq": 26, "ts": 6.15, "type": "notice", "agent": "lead", "text": "dup-seq-note"},
        {"seq": 50, "ts": 20.0, "type": "done", "agent": "lead", "stop_reason": "end_turn", "turns": 16, "duration_s": 19.0},
    ]
    return events, tool_files


def _build_snapshot(tmp_path: Path) -> dict[str, object]:
    events, tool_files = _build_comprehensive_events()
    run_a = _write_trace_run(tmp_path / "run_a", run_id="golden-run-a", events=events, tool_files=tool_files)
    # Slightly tweaked run_b for diff_traces golden check
    events_b = [e for e in events if e.get("seq") != 46]
    run_b = _write_trace_run(tmp_path / "run_b", run_id="golden-run-b", events=events_b, tool_files=tool_files)

    cache_report = analyze_cache(run_a, redact=False).to_dict()
    cache_report["root"] = "<RUN_ROOT>"

    diff_report = diff_traces(run_a, run_b, redact=False).to_dict()
    diff_report["run_a_root"] = "<RUN_A_ROOT>"
    diff_report["run_b_root"] = "<RUN_B_ROOT>"
    raw_snap = {
        "cache_attribution": cache_report,
        "trace_diff": diff_report,
    }
    parsed: dict[str, object] = json.loads(json.dumps(raw_snap, sort_keys=True))
    return parsed


def test_trace_cache_attribution_matches_golden_fixture(tmp_path: Path) -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    actual = _build_snapshot(tmp_path)
    assert actual == expected


def test_cache_attribution_module_has_zero_disk_or_async_io_imports() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "penna" / "trace" / "cache_attribution.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    forbidden = {"pathlib", "os", "asyncio", "io", "shutil", "subprocess"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"Pure cache_attribution imported forbidden modules: {imported & forbidden}"


def test_pure_analyze_cache_run_matches_disk_facade(tmp_path: Path) -> None:
    events, tool_files = _build_comprehensive_events()
    run_dir = _write_trace_run(tmp_path / "run_diff", run_id="diff-check", events=events, tool_files=tool_files)
    disk_report = analyze_cache(run_dir, redact=False).to_dict()
    run = load_trace_run(run_dir, redact=False)
    pure_report = analyze_cache_run(run, tool_names_for_sha=None).to_dict()

    for key in (
        "run_id",
        "root",
        "total_prompt_tokens",
        "total_cached_tokens",
        "overall_hit_rate",
        "total_turns",
        "busted_turns",
        "steady_state_prompt_tokens",
        "steady_state_cached_tokens",
        "steady_state_hit_rate",
        "steady_state_prev_total_tokens",
        "steady_state_retained_tokens",
        "steady_state_prefix_retention_rate",
        "unexpected_busts",
        "compaction_cold_prefills",
        "compaction_reprefilled_tokens",
        "cause_counts",
    ):
        assert pure_report[key] == disk_report[key], f"Mismatch on top-level field {key}"

    disk_entries = disk_report["entries"]
    pure_entries = pure_report["entries"]
    assert isinstance(disk_entries, tuple) and isinstance(pure_entries, tuple)
    assert len(pure_entries) == len(disk_entries)
    for pure_e, disk_e in zip(pure_entries, disk_entries, strict=True):
        assert isinstance(pure_e, dict) and isinstance(disk_e, dict)
        for field_name in (
            "seq",
            "agent",
            "turn_index",
            "model",
            "prompt_tokens",
            "cached_tokens",
            "cache_hit_rate",
            "prompt_sha",
            "tools_sha",
            "message_count",
            "common_prefix_len",
            "prev_message_count",
            "prompt_changed",
            "tools_changed",
            "prefix_broken",
            "intervening_events",
            "prev_total_tokens",
            "retained_prefix_tokens",
            "prefix_retention_rate",
        ):
            assert pure_e[field_name] == disk_e[field_name], f"Mismatch on seq={disk_e['seq']} field={field_name}"
        pure_causes = [c["kind"] for c in pure_e["causes"]]
        disk_causes = [c["kind"] for c in disk_e["causes"]]
        assert pure_causes == disk_causes


def test_render_html_document_redacts_secrets_when_called_directly(tmp_path: Path) -> None:
    secret = "SUPER_SECRET_TOKEN_987654321"
    events: list[dict[str, object]] = [
        {"seq": 1, "ts": 1.0, "type": "request", "agent": "lead", "engine": {"name": f"eng-{secret}"}},
        {
            "seq": 2,
            "ts": 2.0,
            "type": "tool_result",
            "agent": "lead",
            "name": "Bash",
            "is_error": True,
            "exit_code": 1,
            "content": f"failed with token={secret}",
        },
        {
            "seq": 3,
            "ts": 3.0,
            "type": "model_call",
            "agent": "lead",
            "role": "turn",
            "model": f"model-{secret}",
            "base_url": "http://127.0.0.1:8080/v1",
            "prompt_sha": _sha("p1"),
            "tools_sha": _sha("t1"),
            "message_shas": [_sha("m1")],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 0},
            "duration_s": 0.2,
        },
        {"seq": 4, "ts": 4.0, "type": "done", "agent": "lead", "stop_reason": f"stop-{secret}", "turns": 1, "duration_s": 3.0},
    ]
    run_dir = _write_trace_run(tmp_path / "run_secret", run_id=f"run-{secret}", events=events)
    unredacted_run = load_trace_run(run_dir, redact=False)
    unredacted_cache = analyze_cache_run(unredacted_run)

    html_doc = render_html_document(unredacted_run, unredacted_cache, redact=True, secrets=(secret,))
    assert secret not in html_doc
    assert "run-***" in html_doc
    assert "eng-***" in html_doc
    assert "stop-***" in html_doc
