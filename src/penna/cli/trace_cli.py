"""CLI dispatcher and Rich renderers for `penna trace inspect|cache|diff|replay|export`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from penna.runtime.core.replay import (
    ReplayReport,
    generate_pytest_fixture,
    replay_trace,
)
from penna.trace._redaction import env_known_secrets
from penna.trace.diagnostics import (
    CacheAttributionReport,
    TraceDiffReport,
    TraceRun,
    analyze_cache,
    diff_traces,
    load_trace_run,
    render_html_report,
)
from penna.trace.export import main as export_main

if TYPE_CHECKING:
    from rich.console import Console


def _make_console(stream: TextIO | None = None) -> Console:
    from rich.console import Console

    return Console(file=stream or sys.stdout, highlight=False, soft_wrap=True)


def _usage_text() -> str:
    return (
        "用法：\n"
        "  penna trace inspect <run-dir> [--json] [--html <path>] [--no-redact]\n"
        "  penna trace cache <run-dir> [--json] [--no-redact]\n"
        "  penna trace diff <run-a> <run-b> [--json] [--no-redact]\n"
        "  penna trace replay <run-dir> [--strict] [--export-pytest <path>] [--json] [--no-redact]\n"
        "  penna trace export <目錄> -o <out.jsonl> [--agents lead|all] [--include-errors] "
        "[--format sft|atif] [--no-redact]\n"
    )


def _build_inspect_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="penna trace inspect", description="Inspect an Execution Trace v2 directory.")
    p.add_argument("run_dir", help="Path to trace run directory (containing events.jsonl)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit redacted JSON report")
    p.add_argument("--html", metavar="PATH", help="Write self-contained static HTML report")
    p.add_argument("--no-redact", action="store_true", help="Disable default secret redaction")
    return p


def _build_cache_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="penna trace cache", description="Analyze prompt-cache hit rate and bust causes.")
    p.add_argument("run_dir", help="Path to trace run directory (containing events.jsonl)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit redacted JSON report")
    p.add_argument("--no-redact", action="store_true", help="Disable default secret redaction")
    return p


def _build_diff_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="penna trace diff", description="Compare two Execution Trace runs (A/B diff).")
    p.add_argument("run_a", help="Baseline trace run directory")
    p.add_argument("run_b", help="Comparison trace run directory")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit redacted JSON report")
    p.add_argument("--no-redact", action="store_true", help="Disable default secret redaction")
    return p


def _build_replay_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="penna trace replay",
        description="Deterministically replay a trace against updated harness logic with zero LLM calls.",
    )
    p.add_argument("run_dir", help="Path to trace run directory (containing events.jsonl)")
    p.add_argument("--strict", action="store_true", help="Fail fast and exit non-zero on first divergence")
    p.add_argument("--export-pytest", metavar="PATH", help="Project redacted trace into a pytest regression fixture")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit redacted JSON report")
    p.add_argument("--no-redact", action="store_true", help="Disable default secret redaction")
    return p


def _print_inspect_rich(run: TraceRun, console: Console) -> None:
    from rich.panel import Panel
    from rich.table import Table

    hit_pct = round(run.cache_hit_rate * 100, 1)
    engine_name = run.engine.get("name") or "-"
    summary_text = (
        f"Run ID: {run.run_id} (schema v{run.schema})\n"
        f"Engine: {engine_name} | Stop: {run.lead_stop_reason or '-'} | Duration: {run.total_duration_s}s\n"
        f"Agents: {len(run.agents)} | Lead turns: {run.lead_turns} | "
        f"Tools: {len(run.tool_results)} ({len(run.failing_tools)} errors)\n"
        f"Tokens: prompt={run.total_prompt_tokens}, completion={run.total_completion_tokens}, "
        f"cached={run.total_cached_tokens} ({hit_pct}%)\n"
        f"Events: loop_guard={len(run.loop_guard_events)}, compaction={len(run.compaction_events)}, "
        f"rewind={len(run.rewind_events)}, memory={len(run.memory_events)}, "
        f"skill={len(run.skill_events)}, settings={len(run.setting_events)}, "
        f"resource_anomalies={len(run.resource_anomalies)}"
    )
    console.print(Panel(summary_text, title=f"Trace Inspect: {run.run_id}", expand=False))

    agents_tbl = Table(title="Agents")
    for col in ("Agent", "Parent", "Turns", "Calls", "Tools", "Errors", "Cache Hit", "Duration", "Stop"):
        agents_tbl.add_column(col)
    for s in run.agent_summaries:
        agents_tbl.add_row(
            s.agent,
            s.parent_agent or "-",
            str(s.turns),
            str(s.model_calls),
            str(s.tool_calls),
            str(s.tool_errors),
            f"{round(s.cache_hit_rate * 100, 1)}%",
            f"{s.duration_s}s",
            s.stop_reason or "-",
        )
    console.print(agents_tbl)

    if run.slow_tools:
        slow_tbl = Table(title="Slowest Tools")
        for col in ("Seq", "Agent", "Tool", "Duration", "Exit", "Error"):
            slow_tbl.add_column(col)
        for t in run.slow_tools[:5]:
            slow_tbl.add_row(str(t.seq), t.agent, t.name, f"{t.duration_s}s", str(t.exit_code), str(t.is_error))
        console.print(slow_tbl)

    if run.failing_tools:
        fail_tbl = Table(title="Failing Tools")
        for col in ("Seq", "Agent", "Tool", "Exit", "Preview"):
            fail_tbl.add_column(col)
        for t in run.failing_tools[:10]:
            fail_tbl.add_row(str(t.seq), t.agent, t.name, str(t.exit_code), t.content_preview)
        console.print(fail_tbl)

    special_sections = (
        ("Loop Guard Events", run.loop_guard_events),
        ("Compaction Events", run.compaction_events),
        ("Rewind Events", run.rewind_events),
        ("Memory Events", run.memory_events),
        ("Skill Events", run.skill_events),
    )
    for title, events in special_sections:
        if not events:
            continue
        tbl = Table(title=title)
        for col in ("Seq", "Agent", "Type", "Summary"):
            tbl.add_column(col)
        for e in events[:10]:
            tbl.add_row(str(e.seq), e.agent, e.event_type, e.summary)
        console.print(tbl)

    if run.resource_anomalies:
        anom_tbl = Table(title="Resource Anomalies")
        for col in ("Seq", "Anomalies", "RSS", "Delta", "Handles", "Children"):
            anom_tbl.add_column(col)
        for a in run.resource_anomalies:
            anom_tbl.add_row(
                str(a.seq),
                ", ".join(a.anomalies),
                str(a.rss_bytes),
                str(a.rss_delta_bytes),
                str(a.handles),
                str(a.active_children),
            )
        console.print(anom_tbl)


def _print_cache_rich(report: CacheAttributionReport, console: Console) -> None:
    from rich.panel import Panel
    from rich.table import Table

    hit_pct = round(report.overall_hit_rate * 100, 1)
    steady_pct = round(report.steady_state_hit_rate * 100, 1)
    header = (
        f"Run: {report.run_id} | Turns: {report.total_turns} | Busted: {report.busted_turns}"
        f" (unexpected: {report.unexpected_busts})\n"
        f"Cached: {report.total_cached_tokens} / {report.total_prompt_tokens} ({hit_pct}% overall"
        f", {steady_pct}% steady-state)\n"
        f"Causes: {report.cause_counts or {'none': 0}}"
    )
    console.print(Panel(header, title="Prompt Cache Attribution", expand=False))

    tbl = Table(title="Per-Turn Cache Attribution")
    for col in ("Seq", "Agent", "Turn", "Cached/Prompt", "Hit%", "Prefix", "Causes"):
        tbl.add_column(col)
    for e in report.entries:
        prefix_str = "-" if e.turn_index == 1 else f"{e.common_prefix_len}/{e.prev_message_count}"
        cause_str = "; ".join(f"{c.kind}: {c.detail}" for c in e.causes)
        tbl.add_row(
            str(e.seq),
            e.agent,
            str(e.turn_index),
            f"{e.cached_tokens}/{e.prompt_tokens}",
            f"{round(e.cache_hit_rate * 100, 1)}%",
            prefix_str,
            cause_str,
        )
    console.print(tbl)


def _print_diff_rich(report: TraceDiffReport, console: Console) -> None:
    from rich.panel import Panel
    from rich.table import Table

    run_a_engine = report.engine_diff.get("run_a")
    run_b_engine = report.engine_diff.get("run_b")
    eng_a = (run_a_engine.get("name") if isinstance(run_a_engine, Mapping) else None) or "-"
    eng_b = (run_b_engine.get("name") if isinstance(run_b_engine, Mapping) else None) or "-"
    console.print(Panel(
        f"A: {report.run_a_id}\nB: {report.run_b_id}\n"
        f"Stop reason: {report.stop_reason_diff.run_a or '-'} -> {report.stop_reason_diff.run_b or '-'}\n"
        f"Engine changed: {report.engine_diff.get('changed')} ({eng_a} -> {eng_b})",
        title="Trace Diff",
        expand=False,
    ))

    metrics_tbl = Table(title="Metrics")
    for col in ("Metric", "Run A", "Run B", "Delta"):
        metrics_tbl.add_column(col)
    for d in report.metric_diffs:
        metrics_tbl.add_row(d.field, str(d.run_a), str(d.run_b), str(d.delta))
    console.print(metrics_tbl)

    if report.guard_diffs:
        g_tbl = Table(title="Guard Differences")
        for col in ("Guard", "Run A", "Run B"):
            g_tbl.add_column(col)
        for d in report.guard_diffs:
            g_tbl.add_row(d.field, str(d.run_a), str(d.run_b))
        console.print(g_tbl)


def _print_replay_rich(report: ReplayReport, console: Console, exported_path: Path | None) -> None:
    from rich.panel import Panel
    from rich.table import Table

    mode = "strict" if report.strict else "best-effort"
    status = "PASS" if report.passed else "DIVERGED"
    header = (
        f"Run: {report.run_id} | Mode: {mode} | Status: {status}\n"
        f"Turns: {report.replayed_turns}/{report.total_turns} (halted_early={report.halted_early})\n"
        f"Tool calls: {report.total_tool_calls} | Intercepted: {report.intercepted_calls}\n"
        f"Stop reason: recorded={report.recorded_stop_reason or '-'} vs replayed={report.replayed_stop_reason or '-'}\n"
        f"Divergences: {len(report.divergences)}"
    )
    if exported_path is not None:
        header += f"\nExported pytest fixture: {exported_path}"
    console.print(Panel(header, title="Deterministic Trace Replay", expand=False))

    if report.divergences:
        tbl = Table(title="Divergence Diff")
        for col in ("Turn", "Agent", "Seq", "Kind", "Recorded", "Replayed", "Detail"):
            tbl.add_column(col)
        for d in report.divergences:
            tbl.add_row(
                str(d.turn_index),
                d.agent,
                str(d.seq),
                d.kind,
                d.recorded,
                d.replayed,
                d.detail,
            )
        console.print(tbl)


def _emit_json(payload: Mapping[str, object], stream: TextIO | None = None) -> None:
    out = stream or sys.stdout
    out.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    out.flush()


def _cmd_inspect(argv: list[str], stream: TextIO | None) -> int:
    ns = _build_inspect_parser().parse_args(argv)
    redact = not ns.no_redact
    secrets = env_known_secrets() if redact else ()
    run = load_trace_run(ns.run_dir, redact=redact, known_secrets=secrets)
    if ns.html:
        html_text = render_html_report(run, redact=redact, known_secrets=secrets)
        out_path = Path(ns.html)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(html_text, encoding="utf-8", newline="\n")
    if ns.as_json:
        payload = run.to_dict()
        if ns.html:
            payload["html_report"] = str(Path(ns.html))
        _emit_json(payload, stream)
    else:
        console = _make_console(stream)
        _print_inspect_rich(run, console)
        if ns.html:
            console.print(f"HTML report written to {ns.html}")
    return 0


def _cmd_cache(argv: list[str], stream: TextIO | None) -> int:
    ns = _build_cache_parser().parse_args(argv)
    redact = not ns.no_redact
    secrets = env_known_secrets() if redact else ()
    report = analyze_cache(ns.run_dir, redact=redact, known_secrets=secrets)
    if ns.as_json:
        _emit_json(report.to_dict(), stream)
    else:
        _print_cache_rich(report, _make_console(stream))
    return 0


def _cmd_diff(argv: list[str], stream: TextIO | None) -> int:
    ns = _build_diff_parser().parse_args(argv)
    redact = not ns.no_redact
    secrets = env_known_secrets() if redact else ()
    report = diff_traces(ns.run_a, ns.run_b, redact=redact, known_secrets=secrets)
    if ns.as_json:
        _emit_json(report.to_dict(), stream)
    else:
        _print_diff_rich(report, _make_console(stream))
    return 0


def _cmd_replay(argv: list[str], stream: TextIO | None) -> int:
    ns = _build_replay_parser().parse_args(argv)
    redact = not ns.no_redact
    secrets = env_known_secrets() if redact else ()
    report = replay_trace(ns.run_dir, strict=ns.strict, redact=redact, known_secrets=secrets)
    exported_path: Path | None = None
    if ns.export_pytest:
        exported_path = generate_pytest_fixture(
            ns.run_dir, ns.export_pytest, strict=ns.strict, redact=redact, known_secrets=secrets,
        )
    if ns.as_json:
        payload = report.to_dict()
        if exported_path is not None:
            payload["exported_pytest"] = str(exported_path)
        _emit_json(payload, stream)
    else:
        _print_replay_rich(report, _make_console(stream), exported_path)
    if ns.strict and not report.passed:
        return 1
    return 0


def run_trace_cli(argv: list[str], *, stream: TextIO | None = None) -> int:
    """Dispatch `penna trace <subcommand> ...` without connecting to any model or loading config."""
    out = stream or sys.stdout
    if not argv or argv[0] in ("-h", "--help"):
        out.write(_usage_text())
        out.flush()
        return 0
    sub = argv[0].lower()
    rest = argv[1:]
    if sub == "export":
        return export_main(rest)
    handlers = {
        "inspect": _cmd_inspect,
        "cache": _cmd_cache,
        "diff": _cmd_diff,
        "replay": _cmd_replay,
    }
    handler = handlers.get(sub)
    if handler is None:
        print(f"未知的 trace 子指令：{argv[0]!r}\n{_usage_text()}", file=sys.stderr)
        return 2
    try:
        return handler(rest, stream)
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"trace {sub} 失敗：{exc}", file=sys.stderr)
        return 1
