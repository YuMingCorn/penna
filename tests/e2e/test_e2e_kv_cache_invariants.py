"""Zero-mock E2E KV-cache invariant matrix running real `penna -p --trace` against simulated LCP slots."""

from __future__ import annotations

import json
from pathlib import Path

from penna.trace.diagnostics import analyze_cache
from tests.e2e.agent_helpers import write_files
from tests.e2e.harness import ScriptedModelServer, message_text, run_penna, say, use

_LLAMACPP_TWO_SLOT_PROPS: dict[str, object] = {
    "total_slots": 2,
    "default_generation_settings": {"n_ctx": 65_536},
}


def _find_latest_trace_dir(home: Path, work: Path) -> Path:
    """Locate the newest Trace v2 directory containing events.jsonl."""
    candidates: list[Path] = []
    for root in (home / ".penna" / "projects", work / ".penna" / "traces"):
        if root.is_dir():
            candidates.extend(p.parent for p in root.rglob("events.jsonl") if p.is_file())
    assert candidates, f"No Trace v2 events.jsonl found under {home} or {work}"
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, str(p)))


def _read_trace_events(trace_dir: Path) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in (trace_dir / "events.jsonl").read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        parsed: object = json.loads(raw)
        if isinstance(parsed, dict):
            events.append({str(k): v for k, v in parsed.items()})
    return events


def _large_word_file(tag: str, lines: int = 180) -> str:
    return "".join(
        f"row_{tag}_{idx}: alpha beta gamma delta epsilon zeta eta theta\n"
        for idx in range(lines)
    )


def _is_memory_select_request(req_messages: list[dict[str, object]]) -> bool:
    joined = "\n".join(message_text(m) for m in req_messages).lower()
    return "select relevant memory" in joined or "memory_select" in joined or "which memory files" in joined


def _is_sidecar_compact_request(req_messages: list[dict[str, object]]) -> bool:
    joined = "\n".join(message_text(m) for m in req_messages).lower()
    return (
        "<recovery_header>" in joined
        or "write a concise summary covering" in joined
        or "update the previous summary" in joined
        or "precompute" in joined and "nine" in joined
    )


def test_e2e_kv_cache_multi_turn_tool_loop_preserves_steady_state_hit_rate(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "a.txt": "alpha content line one\nalpha content line two\n",
            "b.txt": "beta content line one\nbeta content line two\n",
        },
    )
    home = tmp_path / "home"
    script = [
        use("Read", {"file_path": "a.txt"}),
        use("Read", {"file_path": "b.txt"}),
        say("MULTI_TURN_KV_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=65_536,
        simulate_kv_cache=True,
        kv_slots=1,
        lcp_slot_routing=True,
    ) as server:
        res = run_penna(work, server, "read both files", "--trace", home=home)

    assert res.ok, res.describe()
    assert "MULTI_TURN_KV_OK" in res.final_text
    assert len(server.requests) == 3

    trace_dir = _find_latest_trace_dir(home, work)
    report = analyze_cache(trace_dir)
    assert report.total_turns == 3
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"
    assert report.steady_state_hit_rate >= 0.90, f"steady_state_hit_rate={report.steady_state_hit_rate}"
    assert report.cause_counts.get("prompt_mutation", 0) == 0


def test_e2e_kv_cache_llamacpp_memory_recall_auto_avoids_aux_slot_eviction(tmp_path: Path) -> None:
    mem_dir = tmp_path / "project-mem"
    write_files(
        mem_dir,
        {
            "MEMORY.md": (
                "- [Deploy guide](deploy.md) — How releases ship safely\n"
                "- [Cache rules](cache.md) — Keep system prompt immutable\n"
            ),
            "deploy.md": (
                "---\nname: Deploy guide\ndescription: How releases ship safely\ntype: project\n---\n"
                "Use scripts/verify.py before tagging.\n"
            ),
            "cache.md": (
                "---\nname: Cache rules\ndescription: Keep system prompt immutable\ntype: project\n---\n"
                "Avoid auxiliary LLM calls on shared-KV llama.cpp slots.\n"
            ),
        },
    )
    work = write_files(tmp_path / "work", {"a.txt": "hello deploy\n", "b.txt": "hello cache\n"})
    home = tmp_path / "home"
    script = [
        use("Read", {"file_path": "a.txt"}),
        use("Read", {"file_path": "b.txt"}),
        say("LLAMACPP_MEMORY_AUTO_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=65_536,
        simulate_kv_cache=True,
        kv_slots=2,
        lcp_slot_routing=True,
        llamacpp_props=dict(_LLAMACPP_TWO_SLOT_PROPS),
    ) as server:
        res = run_penna(
            work,
            server,
            "check deploy guide and cache rules",
            "--trace",
            home=home,
            env={
                "PENNA_MEMORY_PATH_OVERRIDE": str(mem_dir),
                "AGENT_MEMORY_RECALL": "auto",
            },
        )

    assert res.ok, res.describe()
    assert "LLAMACPP_MEMORY_AUTO_OK" in res.final_text
    assert len(server.requests) == 3, f"expected 3 lead turns only, got {len(server.requests)}"
    assert not any(_is_memory_select_request(r.messages) for r in server.requests)

    trace_dir = _find_latest_trace_dir(home, work)
    report = analyze_cache(trace_dir)
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"
    assert report.cause_counts.get("aux_slot_eviction", 0) == 0
    assert report.steady_state_hit_rate >= 0.90, f"steady_state_hit_rate={report.steady_state_hit_rate}"


def test_e2e_kv_cache_stage1_clear_keeps_frozen_system_prompt_immutable(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            f"f{i}.txt": _large_word_file(f"file{i}", lines=200)
            for i in range(5)
        },
    )
    mem_dir = tmp_path / "project-mem"
    write_files(
        mem_dir,
        {
            "MEMORY.md": "- [Initial](note.md) — Initial memory entry\n",
            "note.md": "---\nname: Initial\ndescription: Initial memory entry\ntype: project\n---\nInitial body.\n",
        },
    )
    home = tmp_path / "home"
    updated_memory = "- [Initial](note.md) — Updated mid-session memory entry\n"
    script = [
        use("Read", {"file_path": "f0.txt"}),
        use("Read", {"file_path": "f1.txt"}),
        use("Read", {"file_path": str(mem_dir / "MEMORY.md")}),
        use("Write", {"file_path": str(mem_dir / "MEMORY.md"), "content": updated_memory}),
        use("Read", {"file_path": "f2.txt"}),
        use("Read", {"file_path": "f3.txt"}),
        use("Read", {"file_path": "f4.txt"}),
        say("STAGE1_CLEAR_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=32_768,
        simulate_kv_cache=True,
        kv_slots=1,
        lcp_slot_routing=True,
    ) as server:
        res = run_penna(
            work,
            server,
            "read all five files and update memory",
            "--trace",
            "--allow-memory-write",
            home=home,
            env={
                "PENNA_MEMORY_PATH_OVERRIDE": str(mem_dir),
                "AGENT_MEMORY_RECALL": "index_only",
                "AGENT_CONTEXT_TOKENS": "32768",
                "AGENT_COMPACT_CLEAR_TOKENS": "6000",
                "AGENT_COMPACT_SUMMARY_TOKENS": "24000",
            },
        )

    assert res.ok, res.describe()
    assert "STAGE1_CLEAR_OK" in res.final_text
    assert (mem_dir / "MEMORY.md").read_text(encoding="utf-8") == updated_memory

    ref_sys = message_text(server.requests[0].messages[0])
    for idx, req in enumerate(server.requests[1:], start=1):
        assert message_text(req.messages[0]) == ref_sys, f"system prompt mutated on request {idx}"

    trace_dir = _find_latest_trace_dir(home, work)
    events = _read_trace_events(trace_dir)
    cleared_events = [e for e in events if e.get("type") == "compaction_cleared"]
    assert cleared_events, f"expected compaction_cleared event, got types={sorted({str(e.get('type')) for e in events})}"

    report = analyze_cache(trace_dir)
    assert report.cause_counts.get("prompt_mutation", 0) == 0
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"


def test_e2e_kv_cache_llamacpp_precompute_sidecar_does_not_evict_lead_slot(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            f"p{i}.txt": _large_word_file(f"pre{i}", lines=110)
            for i in range(4)
        },
    )
    home = tmp_path / "home"
    script = [
        use("Read", {"file_path": "p0.txt"}),
        use("Read", {"file_path": "p1.txt"}),
        use("Read", {"file_path": "p2.txt"}),
        use("Read", {"file_path": "p3.txt"}),
        say("PRECOMPUTE_SHARED_KV_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=65_536,
        simulate_kv_cache=True,
        kv_slots=2,
        lcp_slot_routing=True,
        llamacpp_props=dict(_LLAMACPP_TWO_SLOT_PROPS),
    ) as server:
        res = run_penna(
            work,
            server,
            "read all precompute files",
            "--trace",
            home=home,
            env={
                "AGENT_COMPACTION_STRATEGY": "precompute",
                "AGENT_CONTEXT_TOKENS": "32768",
                "AGENT_COMPACT_PRECOMPUTE_RATIO": "0.35",
            },
        )

    assert res.ok, res.describe()
    assert "PRECOMPUTE_SHARED_KV_OK" in res.final_text
    assert len(server.requests) == 5, f"expected 5 lead turns only, got {len(server.requests)}"
    assert not any(_is_sidecar_compact_request(r.messages) for r in server.requests)

    trace_dir = _find_latest_trace_dir(home, work)
    events = _read_trace_events(trace_dir)
    assert not any(e.get("type") == "sidecar_started" for e in events)

    report = analyze_cache(trace_dir)
    assert report.cause_counts.get("aux_slot_eviction", 0) == 0
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"
    for prev_entry, curr_entry in zip(report.entries, report.entries[1:], strict=False):
        retention = curr_entry.cached_tokens / max(1, prev_entry.prompt_tokens)
        assert retention >= 0.95, f"prefix evicted between turn {prev_entry.turn_index} and {curr_entry.turn_index}: {retention:.3f}"


def test_e2e_single_slot_uses_cache_safe_fork_without_sidecar_or_cold_compaction(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            f"s{i}.txt": _large_word_file(f"slot1_{i}", lines=180)
            for i in range(4)
        },
    )
    home = tmp_path / "home"
    fork_summary_1 = (
        "## Progress\nRead s0.txt, s1.txt, and s2.txt.\n"
        "<user_messages>\nread all four files under single slot\n</user_messages>"
    )
    fork_summary_2 = (
        "## Progress\nRead s0.txt, s1.txt, s2.txt, and s3.txt.\n"
        "<user_messages>\nread all four files under single slot\n</user_messages>"
    )
    script = [
        use("Read", {"file_path": "s0.txt"}),
        use("Read", {"file_path": "s1.txt"}),
        use("Read", {"file_path": "s2.txt"}),
        say(fork_summary_1),
        use("Read", {"file_path": "s3.txt"}),
        say(fork_summary_2),
        say("SINGLE_SLOT_CACHE_SAFE_FORK_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=65_536,
        simulate_kv_cache=True,
        kv_slots=1,
        lcp_slot_routing=True,
        llamacpp_props={"total_slots": 1, "default_generation_settings": {"n_ctx": 65_536}},
    ) as server:
        res = run_penna(
            work,
            server,
            "read all four files under single slot",
            "--trace",
            home=home,
            env={
                "AGENT_MAX_CONCURRENCY": "1",
                "AGENT_COMPACTION_STRATEGY": "precompute",
                "AGENT_CONTEXT_TOKENS": "32768",
                "AGENT_COMPACT_CLEAR_TOKENS": "50000",
                "AGENT_COMPACT_SUMMARY_TOKENS": "4000",
                "AGENT_COMPACT_PRECOMPUTE_RATIO": "0.10",
            },
        )

    assert res.ok, res.describe()
    assert "SINGLE_SLOT_CACHE_SAFE_FORK_OK" in res.final_text
    assert len(server.requests) == 7, f"expected 5 lead turns + 2 Cache-Safe Fork summaries, got {len(server.requests)}"

    # Both compaction requests (#3 and #5) must be Cache-Safe Forks preserving exact tools[] and Lead prefix.
    for fork_idx in (3, 5):
        fork_req = server.requests[fork_idx]
        prev_lead_req = server.requests[fork_idx - 1]
        assert fork_req.tools and fork_req.tools == prev_lead_req.tools
        assert fork_req.messages[: len(prev_lead_req.messages)] == prev_lead_req.messages

    trace_dir = _find_latest_trace_dir(home, work)
    events = _read_trace_events(trace_dir)
    assert not any(e.get("type") == "sidecar_started" for e in events)
    assert not any(
        e.get("type") == "model_call" and e.get("role") in ("memory_select", "memory_extract")
        for e in events
    )
    compact_calls = [e for e in events if e.get("type") == "model_call" and e.get("role") == "compact"]
    assert len(compact_calls) == 2

    report = analyze_cache(trace_dir)
    assert report.cause_counts.get("aux_slot_eviction", 0) == 0
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"
    for prev_entry, curr_entry in zip(report.entries, report.entries[1:], strict=False):
        if any(c.kind == "compaction" for c in curr_entry.causes):
            continue
        retention = curr_entry.cached_tokens / max(1, prev_entry.prompt_tokens)
        assert retention >= 0.95, f"prefix evicted between turn {prev_entry.turn_index} and {curr_entry.turn_index}: {retention:.3f}"


def test_e2e_kv_cache_eager_builtins_avoid_tool_search_and_tools_sha_bust(tmp_path: Path) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "pkg.py": "def compute_total(x: int, y: int) -> int:\n    return x + y\n",
        },
    )
    home = tmp_path / "home"
    script = [
        use("SymbolOutline", {"file_path": "pkg.py"}),
        use("RepoMap", {}),
        use("ReadSessionArchive", {"window": 2}),
        say("EAGER_BUILTINS_KV_OK"),
    ]
    with ScriptedModelServer(
        script,
        context_window=65_536,
        simulate_kv_cache=True,
        kv_slots=1,
        lcp_slot_routing=True,
    ) as server:
        res = run_penna(work, server, "inspect pkg.py symbols and archive", "--trace", home=home)

    assert res.ok, res.describe()
    assert "EAGER_BUILTINS_KV_OK" in res.final_text
    assert "compute_total" in res.tool_results("SymbolOutline")[0]["content"]
    assert not res.tool_results("SymbolOutline")[0]["is_error"]
    assert not res.tool_results("RepoMap")[0]["is_error"]
    assert not res.tool_results("ReadSessionArchive")[0]["is_error"]
    assert len(server.requests) == 4
    first_tools = server.requests[0].tool_names
    assert "ToolSearch" not in first_tools
    assert "<deferred-tools>" not in message_text(server.requests[0].messages[0])
    for req in server.requests[1:]:
        assert req.tool_names == first_tools

    trace_dir = _find_latest_trace_dir(home, work)
    report = analyze_cache(trace_dir)
    assert report.total_turns == 4
    assert report.unexpected_busts == 0, f"unexpected cache busts: {report.cause_counts} / {report.entries}"
    assert report.cause_counts.get("deferred_tool_loaded", 0) == 0
    assert report.cause_counts.get("tools_mutation", 0) == 0
    assert report.steady_state_hit_rate >= 0.90, f"steady_state_hit_rate={report.steady_state_hit_rate}"
