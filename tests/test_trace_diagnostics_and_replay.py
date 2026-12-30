"""Behavioral tests for ADR 0022: offline trace diagnostics, cache attribution, A/B diff, and deterministic replay."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from penna.cli.args import _subcommand_help_text
from penna.cli.trace_cli import run_trace_cli
from penna.runtime.core.replay import (
    ReplayReport,
    generate_pytest_fixture,
    replay_trace,
)
from penna.trace.diagnostics import (
    CacheAttributionReport,
    TraceDiffReport,
    TraceRun,
    analyze_cache,
    diff_traces,
    load_trace_run,
    render_html_report,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class _TraceBuilder:
    def __init__(self, run_dir: Path, *, run_id: str | None = None, schema: int = 2, version: str = "0.9.0") -> None:
        self.root = run_dir
        self.run_id = run_id or run_dir.name
        for sub in ("prompts", "messages", "tools", "outputs"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text(
            json.dumps({"schema": schema, "run_id": self.run_id, "harness_version": version}),
            encoding="utf-8",
        )
        self._events: list[dict[str, Any]] = []
        self._seq = 0

    def put_prompt(self, text: str) -> str:
        sha = _sha(text)
        (self.root / "prompts" / f"{sha}.txt").write_text(text, encoding="utf-8")
        return sha

    def put_message(self, msg: dict[str, Any]) -> str:
        raw = json.dumps(msg, ensure_ascii=False)
        sha = _sha(raw)
        (self.root / "messages" / f"{sha}.json").write_text(raw, encoding="utf-8")
        return sha

    def put_tools(self, tools: list[dict[str, Any]]) -> str:
        raw = json.dumps(tools, ensure_ascii=False)
        sha = _sha(raw)
        (self.root / "tools" / f"{sha}.json").write_text(raw, encoding="utf-8")
        return sha

    def add(self, event_type: str, **fields: Any) -> int:
        self._seq += 1
        row = {"seq": self._seq, "ts": 1700000000.0 + self._seq, "type": event_type, **fields}
        self._events.append(row)
        return self._seq

    def finish(self, *, trailing_corrupt: str = "") -> Path:
        body = "\n".join(json.dumps(r, ensure_ascii=False) for r in self._events) + "\n" + trailing_corrupt
        (self.root / "events.jsonl").write_text(body, encoding="utf-8")
        return self.root


def _tool_schema(*names: str) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}} for n in names]


def _build_rich_trace(run_dir: Path, *, secret: str = "super-secret-env-token-xyz") -> Path:
    tb = _TraceBuilder(run_dir)
    p1 = tb.put_prompt("System prompt api_key=sk-live-abcdef1234567890")
    t1 = tb.put_tools(_tool_schema("Read", "Bash"))
    u1 = tb.put_message({"role": "user", "content": f"Inspect project with {secret} <script>alert(1)</script>"})
    a1 = tb.put_message({
        "role": "assistant",
        "content": "Reading file.",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}}],
    })
    tr1 = tb.put_message({"role": "tool", "tool_call_id": "c1", "content": "ok"})
    a2 = tb.put_message({"role": "assistant", "content": "Done."})

    tb.add("request", agent="lead", prompt=f"Inspect project with {secret}",
           guards={"model_profile": "frontier", "loop_guard_rules": True, "loop_guard_state": True},
           engine={"name": "vllm", "source": "detected", "max_concurrency": 4})
    tb.add("memory_selected", agent="lead", method="keyword", candidates=5,
           memories=[{"scope": "project", "slug": "testing.md", "name": "testing", "path": "/m/testing.md"}])
    tb.add("skill_loaded", agent="lead", name="verify", source="project", path="/s/verify", via="slash")
    tb.add("model_call", agent="lead", role="turn", model="qwen-72b", engine="vllm",
           usage={"prompt_tokens": 1000, "completion_tokens": 100, "cached_tokens": 200},
           prompt_sha=p1, tools_sha=t1, message_shas=[u1], response_sha=a1,
           finish="tool_calls", tool_calls=1, duration_s=1.2, error="")
    tb.add("tool_result", agent="lead", tool_call_id="c1", name="Bash",
           content=f"error with {secret} <img src=x onerror=alert(2)>", is_error=True, exit_code=1, duration_s=4.5)
    tb.add("notice", agent="lead", text="已攔截 Bash 的重複呼叫（連續第 1 次），要求模型換方法。")
    tb.add("compaction_started", agent="lead", kind="summary", reason="budget", tokens_before=900)
    tb.add("compaction_done", agent="lead", kind="summary", tokens_before=900, tokens_after=400)
    tb.add("compaction_cleared", agent="lead", tool_call_ids=["c1"])
    tb.add("workspace_rewound", agent="lead", checkpoint_id=3, label="before edit", tree_sha="abc123", turn=1)
    tb.add("setting_changed", agent="lead", scope="session", key="permission_mode", old="default", new="plan", source="/mode")
    tb.add("obs", category="resource", anomaly=True, anomalies=["sustained_rss_growth"],
           rss_bytes=512000000, rss_delta_bytes=64000000, handles=120, active_children=1, active_tasks=2)
    tb.add("subagent_spawned", agent="lead", name="sub1", description="research", tool_call_id="spawn1")
    tb.add("model_call", agent="sub1", parent_agent="lead", parent_tool_call_id="spawn1",
           role="turn", model="qwen-72b", engine="vllm",
           usage={"prompt_tokens": 300, "completion_tokens": 50, "cached_tokens": 150},
           prompt_sha=p1, tools_sha=t1, message_shas=[u1], response_sha=a2,
           finish="stop", tool_calls=0, duration_s=0.4, error="")
    tb.add("done", agent="sub1", stop_reason="end_turn", turns=1, duration_s=0.5)
    tb.add("model_call", agent="lead", role="turn", model="qwen-72b", engine="vllm",
           usage={"prompt_tokens": 600, "completion_tokens": 40, "cached_tokens": 50},
           prompt_sha=p1, tools_sha=t1, message_shas=[u1, a1, tr1], response_sha=a2,
           finish="stop", tool_calls=0, duration_s=0.7, error="")
    tb.add("done", agent="lead", stop_reason="end_turn", turns=2, duration_s=6.4)
    return tb.finish(trailing_corrupt='{"seq": 999, "broken')


def test_load_trace_run_and_html_report_redacted_and_escaped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = "my-ultra-secret-api-token-7788"
    monkeypatch.setenv("MY_CUSTOM_API_KEY", secret)
    run_dir = _build_rich_trace(tmp_path / "run_rich", secret=secret)

    run = load_trace_run(run_dir)
    assert isinstance(run, TraceRun)
    assert run.schema == 2
    assert run.agents == ("lead", "sub1")
    assert run.parse_warnings == 1
    assert len(run.slow_tools) == 1 and run.slow_tools[0].name == "Bash"
    assert len(run.failing_tools) == 1
    assert len(run.loop_guard_events) == 1
    assert len(run.compaction_events) == 3
    assert len(run.rewind_events) == 1
    assert len(run.memory_events) == 1
    assert len(run.skill_events) == 1
    assert len(run.setting_events) == 1
    assert len(run.resource_anomalies) == 1
    assert run.resource_anomalies[0].anomalies == ("sustained_rss_growth",)
    sub_summary = next(s for s in run.agent_summaries if s.agent == "sub1")
    assert sub_summary.parent_agent == "lead"
    assert sub_summary.parent_tool_call_id == "spawn1"

    dumped = json.dumps(run.to_dict(include_events=True), ensure_ascii=False)
    assert secret not in dumped
    assert "sk-live-abcdef1234567890" not in dumped

    html_doc = render_html_report(run)
    assert "<!doctype html>" in html_doc.lower()
    assert "<script src=" not in html_doc.lower()
    assert "href=\"http" not in html_doc.lower()
    assert secret not in html_doc
    assert "<img src=x onerror=alert(2)>" not in html_doc
    assert "&lt;img src=x onerror=alert(2)&gt;" in html_doc
    assert "sustained_rss_growth" in html_doc
    assert "sub1" in html_doc
    assert "onclick=" not in html_doc
    assert "addEventListener('click'" in html_doc
    assert 'data-agent="all"' in html_doc
    assert 'data-agent="sub1"' in html_doc


def test_render_html_report_escapes_single_quote_agent_name(tmp_path: Path) -> None:
    crafted = "a');alert(1);//"
    tb = _TraceBuilder(tmp_path / "quote_agent_run")
    tb.add("model_call", agent=crafted, role="turn", model="m",
           usage={"prompt_tokens": 10, "completion_tokens": 5}, finish="stop")
    run = load_trace_run(tb.finish())
    html_doc = render_html_report(run)
    assert "onclick=" not in html_doc
    assert "filterAgent('a" not in html_doc
    assert 'data-agent="a&#x27;);alert(1);//"' in html_doc
    assert "addEventListener('click'" in html_doc


def test_load_trace_run_without_manifest_is_backward_compatible(tmp_path: Path) -> None:
    run_dir = tmp_path / "legacy_run"
    run_dir.mkdir()
    (run_dir / "events.jsonl").write_text(
        json.dumps({"seq": 1, "ts": 1.0, "type": "model_call", "agent": "lead", "role": "turn",
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10}, "finish": "stop"}) + "\n",
        encoding="utf-8",
    )
    run = load_trace_run(run_dir)
    assert run.run_id == "legacy_run"
    assert run.schema == 0
    assert run.total_prompt_tokens == 50
    assert run.lead_stop_reason == "stop"


def test_cache_attribution_pinpoints_all_bust_causes(tmp_path: Path) -> None:
    tb = _TraceBuilder(tmp_path / "run_cache")
    p1 = tb.put_prompt("System v1")
    p2 = tb.put_prompt("System v2")
    t1 = tb.put_tools(_tool_schema("Read"))
    t2 = tb.put_tools(_tool_schema("Read", "Edit"))
    m1 = tb.put_message({"role": "user", "content": "hi"})
    m2 = tb.put_message({"role": "assistant", "content": "ok"})
    m3 = tb.put_message({"role": "user", "content": "next"})
    m_comp = tb.put_message({"role": "user", "content": "<conversation-summary>..."})

    # Turn 1: initial
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p1, tools_sha=t1,
           message_shas=[m1], usage={"prompt_tokens": 100, "cached_tokens": 0})
    # Turn 2: clean prefix hit
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p1, tools_sha=t1,
           message_shas=[m1, m2], usage={"prompt_tokens": 150, "cached_tokens": 100})
    # Turn 3: ToolSearch changes tools_sha
    tb.add("tool_result", agent="lead", name="ToolSearch", tool_call_id="ts1", content="loaded Edit")
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p1, tools_sha=t2,
           message_shas=[m1, m2, m3], usage={"prompt_tokens": 200, "cached_tokens": 20})
    # Turn 4: Compaction shortens prefix
    tb.add("compaction_done", agent="lead", kind="summary", tokens_before=200, tokens_after=80)
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p1, tools_sha=t2,
           message_shas=[m_comp], usage={"prompt_tokens": 90, "cached_tokens": 0})
    # Turn 5: Setting change mutates prompt_sha
    tb.add("setting_changed", agent="lead", scope="session", key="permission_mode", old="default", new="plan")
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p2, tools_sha=t2,
           message_shas=[m_comp, m2], usage={"prompt_tokens": 120, "cached_tokens": 10})
    # Turn 6: Unexpected cache drop (identical hashes, cached drops >50%)
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p2, tools_sha=t2,
           message_shas=[m_comp, m2], usage={"prompt_tokens": 120, "cached_tokens": 100})
    tb.add("model_call", agent="lead", role="turn", model="m", prompt_sha=p2, tools_sha=t2,
           message_shas=[m_comp, m2], usage={"prompt_tokens": 120, "cached_tokens": 10})
    run_dir = tb.finish()

    report = analyze_cache(run_dir)
    assert isinstance(report, CacheAttributionReport)
    assert report.total_turns == 7
    assert [c.kind for c in report.entries[0].causes] == ["initial"]
    assert [c.kind for c in report.entries[1].causes] == ["none"]
    assert report.entries[2].causes[0].kind == "tool_search"
    assert report.entries[2].causes[0].added_tools == ("Edit",)
    assert report.entries[3].causes[0].kind == "compaction"
    assert report.entries[4].causes[0].kind == "prompt_mutation"
    assert report.entries[4].causes[0].event_type == "setting_changed"
    assert report.entries[6].causes[0].kind == "unexpected_cache_drop"


def test_diff_traces_compares_guards_engine_metrics_and_stop_reason(tmp_path: Path) -> None:
    ta = _TraceBuilder(tmp_path / "run_a")
    ta.add("request", agent="lead", guards={"model_profile": "local", "loop_guard_rules": False},
           engine={"name": "llamacpp", "source": "setting", "max_concurrency": 1})
    ta.add("model_call", agent="lead", role="turn", model="m-a", engine="llamacpp",
           usage={"prompt_tokens": 500, "completion_tokens": 50, "cached_tokens": 100}, duration_s=2.0)
    ta.add("tool_result", agent="lead", name="Bash", is_error=True, exit_code=1, duration_s=1.0)
    ta.add("done", agent="lead", stop_reason="doom_loop", turns=6, duration_s=3.0)
    dir_a = ta.finish()

    tb = _TraceBuilder(tmp_path / "run_b")
    tb.add("request", agent="lead", guards={"model_profile": "frontier", "loop_guard_rules": True},
           engine={"name": "vllm", "source": "detected", "max_concurrency": 8})
    tb.add("model_call", agent="lead", role="turn", model="m-b", engine="vllm",
           usage={"prompt_tokens": 400, "completion_tokens": 80, "cached_tokens": 300}, duration_s=0.5)
    tb.add("tool_result", agent="lead", name="Bash", is_error=False, exit_code=0, duration_s=0.2)
    tb.add("done", agent="lead", stop_reason="end_turn", turns=2, duration_s=1.0)
    dir_b = tb.finish()

    diff = diff_traces(dir_a, dir_b)
    assert isinstance(diff, TraceDiffReport)
    assert {d.field for d in diff.guard_diffs} == {"model_profile", "loop_guard_rules"}
    assert diff.engine_diff["changed"] is True
    assert diff.stop_reason_diff.run_a == "doom_loop"
    assert diff.stop_reason_diff.run_b == "end_turn"
    assert diff.model_diffs["changed"] is True
    metrics = {d.field: d for d in diff.metric_diffs}
    assert metrics["lead_turns"].delta == -4
    assert metrics["tool_errors"].delta == -1
    assert metrics["cache_hit_rate"].run_b > metrics["cache_hit_rate"].run_a


def test_replay_trace_clean_and_diverging_loop_modes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = "replay-secret-literal-9988"
    monkeypatch.setenv("REPLAY_TEST_TOKEN", secret)

    # Clean trace
    tc = _TraceBuilder(tmp_path / "clean_run")
    p = tc.put_prompt("sys")
    t = tc.put_tools(_tool_schema("Read"))
    u = tc.put_message({"role": "user", "content": "read once"})
    a1 = tc.put_message({
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "r1", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"a.py"}'}}],
    })
    tr1 = tc.put_message({"role": "tool", "tool_call_id": "r1", "content": "VALUE = 1"})
    a2 = tc.put_message({"role": "assistant", "content": "VALUE is 1"})
    tc.add("request", agent="lead", prompt="read once", guards={"loop_guard_rules": True, "loop_guard_state": True})
    tc.add("model_call", agent="lead", role="turn", prompt_sha=p, tools_sha=t, message_shas=[u], response_sha=a1, finish="tool_calls")
    tc.add("tool_result", agent="lead", tool_call_id="r1", name="Read", content="VALUE = 1", is_error=False, exit_code=0)
    tc.add("model_call", agent="lead", role="turn", prompt_sha=p, tools_sha=t, message_shas=[u, a1, tr1], response_sha=a2, finish="stop")
    tc.add("done", agent="lead", stop_reason="end_turn", turns=2)
    clean_dir = tc.finish()

    clean_report = replay_trace(clean_dir, strict=True)
    assert isinstance(clean_report, ReplayReport)
    assert clean_report.passed is True
    assert clean_report.divergences == ()

    # Looping trace: same failing Bash command repeated 6 times
    tl = _TraceBuilder(tmp_path / "loop_run")
    tl.add("request", agent="lead", prompt=f"fix test using {secret}", guards={"loop_guard_rules": True, "loop_guard_state": True})
    msgs: list[str] = [u]
    for i in range(6):
        call_id = f"b{i}"
        resp_sha = tl.put_message({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "Bash", "arguments": '{"command":"pytest"}'}}],
        })
        tl.add("model_call", agent="lead", role="turn", prompt_sha=p, tools_sha=t,
               message_shas=list(msgs), response_sha=resp_sha, finish="tool_calls")
        out_text = f"FAILED with {secret} key=sk-live-9876543210abcdef"
        tl.add("tool_result", agent="lead", tool_call_id=call_id, name="Bash", content=out_text, is_error=True, exit_code=1)
        tr_sha = tl.put_message({"role": "tool", "tool_call_id": call_id, "content": out_text})
        msgs.extend([resp_sha, tr_sha])
    tl.add("done", agent="lead", stop_reason="max_turns", turns=6)
    loop_dir = tl.finish()

    best_effort = replay_trace(loop_dir, strict=False)
    assert best_effort.passed is False
    assert best_effort.replayed_stop_reason == "doom_loop"
    kinds = {d.kind for d in best_effort.divergences}
    assert "loop_guard_intercept" in kinds
    assert "loop_guard_break" in kinds
    assert "stop_reason_mismatch" in kinds
    assert secret not in json.dumps(best_effort.to_dict())

    strict_report = replay_trace(loop_dir, strict=True)
    assert strict_report.passed is False
    assert strict_report.halted_early is True
    assert strict_report.replayed_turns < best_effort.total_turns

    fixture_path = generate_pytest_fixture(loop_dir, tmp_path / "generated" / "test_replayed_loop.py")
    fixture_src = fixture_path.read_text(encoding="utf-8")
    ast.parse(fixture_src)
    assert secret not in fixture_src
    assert "sk-live-9876543210abcdef" not in fixture_src
    assert "FakeModel" in fixture_src
    assert "test_replay_loop_run" in fixture_src


def test_replay_detects_tool_call_pairing_and_missing_artifact(tmp_path: Path) -> None:
    tb = _TraceBuilder(tmp_path / "broken_run")
    p = tb.put_prompt("sys")
    t = tb.put_tools(_tool_schema("Bash"))
    u = tb.put_message({"role": "user", "content": "hi"})
    unanswered_asst = tb.put_message({
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "orphan1", "type": "function", "function": {"name": "Bash", "arguments": "{}"}}],
    })
    tb.add("model_call", agent="lead", role="turn", prompt_sha=p, tools_sha=t,
           message_shas=[u, unanswered_asst], response_sha="deadbeef1234", finish="stop")
    run_dir = tb.finish()

    report = replay_trace(run_dir)
    kinds = {d.kind for d in report.divergences}
    assert "tool_call_pairing" in kinds
    assert "missing_artifact" in kinds


def test_cli_subcommands_end_to_end(tmp_path: Path) -> None:
    run_a = _build_rich_trace(tmp_path / "cli_run_a")
    run_b = _build_rich_trace(tmp_path / "cli_run_b")
    html_out = tmp_path / "report.html"
    pytest_out = tmp_path / "test_exported.py"

    buf = io.StringIO()
    assert run_trace_cli(["inspect", str(run_a), "--json", "--html", str(html_out)], stream=buf) == 0
    inspected = json.loads(buf.getvalue())
    assert inspected["run_id"] == "cli_run_a"
    assert html_out.is_file()

    buf_cache = io.StringIO()
    assert run_trace_cli(["cache", str(run_a), "--json"], stream=buf_cache) == 0
    cached = json.loads(buf_cache.getvalue())
    assert cached["total_turns"] >= 2

    buf_diff = io.StringIO()
    assert run_trace_cli(["diff", str(run_a), str(run_b), "--json"], stream=buf_diff) == 0
    diffed = json.loads(buf_diff.getvalue())
    assert diffed["run_a_id"] == "cli_run_a"

    buf_rep = io.StringIO()
    assert run_trace_cli(["replay", str(run_a), "--export-pytest", str(pytest_out), "--json"], stream=buf_rep) == 0
    replayed = json.loads(buf_rep.getvalue())
    assert pytest_out.is_file()
    ast.parse(pytest_out.read_text(encoding="utf-8"))
    assert replayed["run_id"] == "cli_run_a"

    # Real CLI subprocess check
    proc = subprocess.run(
        [sys.executable, "-m", "penna", "trace", "inspect", str(run_a), "--json"],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc.returncode == 0, proc.stderr
    sub_json = json.loads(proc.stdout)
    assert sub_json["run_id"] == "cli_run_a"

    # Strict replay exits non-zero on divergence, best-effort exits 0
    tl = _TraceBuilder(tmp_path / "cli_loop")
    p = tl.put_prompt("sys")
    t = tl.put_tools(_tool_schema("Bash"))
    u = tl.put_message({"role": "user", "content": "loop"})
    msgs: list[str] = [u]
    for i in range(4):
        cid = f"l{i}"
        resp_sha = tl.put_message({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}}],
        })
        tl.add("model_call", agent="lead", role="turn", prompt_sha=p, tools_sha=t,
               message_shas=list(msgs), response_sha=resp_sha, finish="tool_calls")
        tl.add("tool_result", agent="lead", tool_call_id=cid, name="Bash", content="same", is_error=False, exit_code=0)
        tr_sha = tl.put_message({"role": "tool", "tool_call_id": cid, "content": "same"})
        msgs.extend([resp_sha, tr_sha])
    loop_dir = tl.finish()
    assert run_trace_cli(["replay", str(loop_dir)], stream=io.StringIO()) == 0
    assert run_trace_cli(["replay", str(loop_dir), "--strict"], stream=io.StringIO()) == 1

    help_text = _subcommand_help_text("trace")
    for cmd in ("inspect", "cache", "diff", "replay", "export"):
        assert cmd in help_text


def test_analyze_cache_skips_aborted_zero_usage_turn_without_false_bust(tmp_path: Path) -> None:
    tb = _TraceBuilder(tmp_path / "run_aborted_zero_usage")
    p1 = tb.put_prompt("System v1")
    t1 = tb.put_tools(_tool_schema("Read"))
    m1 = tb.put_message({"role": "user", "content": "step 1"})
    m2 = tb.put_message({"role": "assistant", "content": "step 1 done"})
    m3 = tb.put_message({"role": "user", "content": "step 2"})
    m4 = tb.put_message({"role": "assistant", "content": "step 2 done"})

    # Turn 1: initial
    tb.add(
        "model_call", agent="lead", role="turn", model="m",
        prompt_sha=p1, tools_sha=t1, message_shas=[m1],
        usage={"prompt_tokens": 9000, "completion_tokens": 100, "cached_tokens": 0},
    )
    # Turn 2: healthy cache hit
    tb.add(
        "model_call", agent="lead", role="turn", model="m",
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2],
        usage={"prompt_tokens": 10000, "completion_tokens": 100, "cached_tokens": 9500},
    )
    # Turn 3: stream aborted before backend emitted usage
    tb.add(
        "model_call", agent="lead", role="turn", model="m",
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2, m3],
        usage={"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0},
        error="Stream aborted",
    )
    # Turn 4: healthy turn must compare against Turn 2, not Turn 3
    tb.add(
        "model_call", agent="lead", role="turn", model="m",
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2, m3, m4],
        usage={"prompt_tokens": 10500, "completion_tokens": 100, "cached_tokens": 9900},
    )

    report = analyze_cache(tb.finish())
    assert report.total_turns == 4
    assert [c.kind for c in report.entries[0].causes] == ["initial"]
    assert [c.kind for c in report.entries[1].causes] == ["none"]
    assert [c.kind for c in report.entries[2].causes] == ["aborted_no_usage"]
    assert [c.kind for c in report.entries[3].causes] == ["none"]
    assert report.entries[3].prev_total_tokens == 10100
    assert report.entries[3].retained_prefix_tokens == 9900
    assert report.unexpected_busts == 0
    assert report.busted_turns == 0
    assert report.cause_counts == {"aborted_no_usage": 1}
    assert report.steady_state_prompt_tokens == 20500
    assert report.steady_state_cached_tokens == 19400
    assert report.steady_state_prev_total_tokens == 19200
    assert report.steady_state_retained_tokens == 19000


def test_analyze_cache_attributes_consecutive_aux_eviction_with_residual_tokens(tmp_path: Path) -> None:
    tb = _TraceBuilder(tmp_path / "run_residual_aux")
    shared_url = "http://127.0.0.1:8080/v1"
    p1 = tb.put_prompt("System v1")
    t1 = tb.put_tools(_tool_schema("Read"))
    m1 = tb.put_message({"role": "user", "content": "turn 1"})
    m2 = tb.put_message({"role": "assistant", "content": "turn 2"})
    m3 = tb.put_message({"role": "user", "content": "turn 3"})

    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1],
        usage={"prompt_tokens": 44000, "cached_tokens": 40000}, duration_s=1.0,
    )
    tb.add(
        "model_call", agent="lead", role="classifier", model="m", base_url=shared_url,
        usage={"prompt_tokens": 500, "cached_tokens": 0}, duration_s=0.3,
    )
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2],
        usage={"prompt_tokens": 45000, "cached_tokens": 30}, duration_s=1.0,
    )
    tb.add(
        "model_call", agent="lead", role="classifier", model="m", base_url=shared_url,
        usage={"prompt_tokens": 500, "cached_tokens": 0}, duration_s=0.3,
    )
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2, m3],
        usage={"prompt_tokens": 46000, "cached_tokens": 30}, duration_s=1.0,
    )

    report = analyze_cache(tb.finish())
    assert [c.kind for c in report.entries[0].causes] == ["initial"]
    assert [c.kind for c in report.entries[1].causes] == ["aux_slot_eviction"]
    assert [c.kind for c in report.entries[2].causes] == ["aux_slot_eviction"]
    assert report.entries[2].causes[0].event_type == "classifier"
    assert report.cause_counts == {"aux_slot_eviction": 2}


def test_analyze_cache_attributes_interleaved_subagent_turn_eviction(tmp_path: Path) -> None:
    tb = _TraceBuilder(tmp_path / "run_subagent_eviction")
    shared_url = "http://127.0.0.1:8080/v1"
    other_url = "http://127.0.0.1:9090/v1"
    p1 = tb.put_prompt("System v1")
    t1 = tb.put_tools(_tool_schema("Read"))
    m1 = tb.put_message({"role": "user", "content": "lead 1"})
    m2 = tb.put_message({"role": "assistant", "content": "lead 2"})
    m3 = tb.put_message({"role": "user", "content": "lead 3"})
    m4 = tb.put_message({"role": "assistant", "content": "lead 4"})
    sm1 = tb.put_message({"role": "user", "content": "sub task"})

    # Lead Turn 1 -> Turn 2: healthy hit on shared_url
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1],
        usage={"prompt_tokens": 6000, "cached_tokens": 5850}, duration_s=1.0,
    )
    # Interleaved subagent turn on same shared_url evicts lead's KV slot
    tb.add(
        "model_call", agent="sub_shared", parent_agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[sm1],
        usage={"prompt_tokens": 1200, "cached_tokens": 0}, duration_s=0.5,
    )
    # Lead Turn 2: drops 5850 -> 12 -> subagent_slot_eviction
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2],
        usage={"prompt_tokens": 6200, "cached_tokens": 12}, duration_s=1.0,
    )
    # Lead Turn 3: recovers cache hit
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2, m3],
        usage={"prompt_tokens": 6400, "cached_tokens": 6000}, duration_s=1.0,
    )
    # Unrelated subagents (empty base_url and different base_url) must NOT be matched
    tb.add(
        "model_call", agent="sub_empty_url", parent_agent="lead", role="turn", model="m", base_url="",
        prompt_sha=p1, tools_sha=t1, message_shas=[sm1],
        usage={"prompt_tokens": 900, "cached_tokens": 0}, duration_s=0.4,
    )
    tb.add(
        "model_call", agent="sub_other_url", parent_agent="lead", role="turn", model="m2", base_url=other_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[sm1],
        usage={"prompt_tokens": 900, "cached_tokens": 0}, duration_s=0.4,
    )
    # Lead Turn 4: drops 6000 -> 20 with no matching shared-endpoint subagent -> unexpected_cache_drop
    tb.add(
        "model_call", agent="lead", role="turn", model="m", base_url=shared_url,
        prompt_sha=p1, tools_sha=t1, message_shas=[m1, m2, m3, m4],
        usage={"prompt_tokens": 6600, "cached_tokens": 20}, duration_s=1.0,
    )

    report = analyze_cache(tb.finish())
    lead_entries = [e for e in report.entries if e.agent == "lead"]
    assert [c.kind for c in lead_entries[0].causes] == ["initial"]
    assert [c.kind for c in lead_entries[1].causes] == ["subagent_slot_eviction"]
    assert lead_entries[1].causes[0].event_seq == 2
    assert lead_entries[1].causes[0].event_type == "sub_shared"
    assert "sub_shared" in lead_entries[1].causes[0].detail
    assert [c.kind for c in lead_entries[2].causes] == ["none"]
    assert [c.kind for c in lead_entries[3].causes] == ["unexpected_cache_drop"]
    assert report.unexpected_busts == 2
    assert report.cause_counts == {"subagent_slot_eviction": 1, "unexpected_cache_drop": 1}

