"""Live Harness Benchmark & Peer Harness Comparison CLI (`penna` vs `mcode`).

Strictly sequential (1-slot GPU safe), zero LLM-as-judge, zero-trust scoring:
any timeout, crash, non-zero exit, harness error, or grader exception = FAIL.

Usage:
  uv run python benchmarks/run_bench.py --tier 1 --dry-run
  uv run python benchmarks/run_bench.py --tier 2 --dry-run
  uv run python benchmarks/run_bench.py --tier 1 --harnesses penna,mcode \\
      --base-url http://127.0.0.1:8080/v1 --model qwen4-35b-a3b-compact --timeout 300
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Support both `python benchmarks/run_bench.py` and `python -m benchmarks.run_bench`
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.runners import (  # noqa: E402
    MCODE_CLI_JS,
    MCODE_CMD,
    RunMetrics,
    build_runner,
    parse_mcode_telemetry,
    parse_penna_telemetry,
)
from benchmarks.tasks import AXES, TaskSpec, load_tasks  # noqa: E402

RESULTS_ROOT = Path(__file__).resolve().parent / "results"


def _git_head_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _filter_tasks(
    tasks: list[TaskSpec],
    *,
    task_ids: str = "",
    axes: str = "",
    limit: int | None = None,
) -> list[TaskSpec]:
    selected = list(tasks)
    if axes:
        wanted_axes = {a.strip().lower() for a in axes.split(",") if a.strip()}
        unknown = wanted_axes - set(AXES)
        if unknown:
            raise ValueError(f"Unknown axes: {sorted(unknown)} (valid: {AXES})")
        selected = [t for t in selected if t.axis in wanted_axes]
    if task_ids:
        wanted_ids = [tid.strip() for tid in task_ids.split(",") if tid.strip()]
        by_id = {t.id: t for t in selected}
        missing = [tid for tid in wanted_ids if tid not in by_id]
        if missing:
            raise ValueError(f"Requested task ID(s) not found in loaded tier: {missing}")
        selected = [by_id[tid] for tid in wanted_ids]
    if limit is not None:
        if limit < 0:
            raise ValueError("--limit must be >= 0")
        selected = selected[:limit]
    return selected


# ---------------------------------------------------------------------------
# Dry-Run Self-Verification (zero live LLM calls)
# ---------------------------------------------------------------------------

def _verify_telemetry_parsers() -> list[str]:
    errors: list[str] = []

    # 1. Verify Penna parser merges trace usage & sampling without double counting
    penna_stdout = [
        {"type": "tool_call", "id": "c1", "name": "Read", "args": {"path": "a.py"}},
        {"type": "tool_result", "tool_call_id": "c1", "name": "Read", "content": "ok", "is_error": False},
        {"type": "usage", "prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50, "total_tokens": 1050},
        {"type": "turn_end", "turn": 0, "stop_reason": "end_turn"},
        {"type": "done", "final_text": "FINAL_ANSWER: 42", "stop_reason": "end_turn", "turns": 1},
    ]
    penna_trace = [
        {"type": "usage", "prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50, "total_tokens": 1050},
        {
            "type": "model_call",
            "role": "turn",
            "sampling": {"temperature": 0.6, "top_p": 0.95},
            "usage": {"prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 50},
        },
    ]
    pt = parse_penna_telemetry(penna_stdout, penna_trace)
    if pt["prompt_tokens"] != 1000 or pt["cached_tokens"] != 600 or pt["kv_cache_hit_pct"] != 60.0:
        errors.append(f"penna parser usage mismatch: {pt}")
    if pt["sampling_params"] != {"temperature": 0.6, "top_p": 0.95}:
        errors.append(f"penna parser sampling mismatch: {pt['sampling_params']}")
    if pt["tool_calls"] != 1 or pt["tool_errors"] != 0 or pt["final_text"] != "FINAL_ANSWER: 42":
        errors.append(f"penna parser flow mismatch: {pt}")

    # 2. Verify mcode parser handles verified turn.completed + exec.completed + turn.failed
    mcode_stdout = [
        {"type": "item.completed", "item": {"id": "msg1:tool:0", "type": "tool_call", "toolCall": {"id": "t1", "name": "bash", "status": "completed"}}},
        {"type": "item.completed", "item": {"id": "msg2:message", "type": "agent_message", "content": "FINAL_ANSWER: 42"}},
        {"type": "turn.completed", "model": {"modelId": "qwen4"}, "usage": {"inputTokens": 17716, "outputTokens": 120, "totalTokens": 17836, "cacheReadTokens": 12000}},
        {"type": "exec.completed", "result": {"status": "succeeded", "output": "FINAL_ANSWER: 42", "usage": {"inputTokens": 17716, "outputTokens": 120, "totalTokens": 17836, "cacheReadTokens": 12000}}},
    ]
    mt = parse_mcode_telemetry(mcode_stdout)
    if mt["prompt_tokens"] != 17716 or mt["completion_tokens"] != 120 or mt["cached_tokens"] != 12000:
        errors.append(f"mcode parser usage mismatch: {mt}")
    if mt["tool_calls"] != 1 or mt["turns"] != 2 or mt["final_text"] != "FINAL_ANSWER: 42":
        errors.append(f"mcode parser flow mismatch: {mt}")

    mcode_timeout = [
        {"type": "turn.failed", "status": "timeout", "durationMs": 300000},
        {"type": "exec.completed", "result": {"status": "timeout", "error": {"message": "Timed out"}}},
    ]
    mto = parse_mcode_telemetry(mcode_timeout)
    if not mto["timed_out_event"] or not mto["harness_error"]:
        errors.append(f"mcode timeout parser mismatch: {mto}")

    return errors


def run_dry_run(tasks: list[TaskSpec], *, tier: int, harnesses: list[str]) -> int:
    started = time.perf_counter()
    print(f"[dry-run] Tier {tier}: loaded {len(tasks)} deterministic tasks (zero live LLM calls)")
    axis_counts = Counter(t.axis for t in tasks)
    dataset_counts = Counter(t.source_dataset for t in tasks)
    print(f"[dry-run] By axis:    {dict(axis_counts)}")
    print(f"[dry-run] By dataset: {dict(dataset_counts)}")
    print(f"[dry-run] Harnesses requested: {harnesses}")
    if "mcode" in harnesses:
        mcode_ok = MCODE_CLI_JS.is_file() or MCODE_CMD.is_file()
        print(f"[dry-run] mcode binary check: {'OK' if mcode_ok else 'MISSING'} ({MCODE_CLI_JS})")
        if not mcode_ok:
            return 1

    parser_errors = _verify_telemetry_parsers()
    if parser_errors:
        for err in parser_errors:
            print(f"[dry-run] PARSER FAIL: {err}", file=sys.stderr)
        return 1
    print("[dry-run] Telemetry parsers (penna + mcode): OK")

    failures: list[str] = []
    for idx, task in enumerate(tasks, 1):
        # 1. Negative check (fresh sandbox + dummy/violating input MUST fail)
        with tempfile.TemporaryDirectory(prefix=f"dry_neg_{task.id}_") as td_neg:
            sb_neg = Path(td_neg)
            task.prepare_sandbox(sb_neg)
            entries_created = sum(1 for _ in sb_neg.rglob("*"))
            if entries_created == 0:
                failures.append(f"{task.id}: prepare_sandbox created 0 entries")
                continue
            if task.negative_apply is not None:
                neg_text, neg_trace = task.negative_apply(sb_neg)
            else:
                neg_text, neg_trace = "", []
            neg_res = task.grade(sb_neg, neg_text, neg_trace)
            if neg_res.passed:
                failures.append(f"{task.id}: FALSE POSITIVE — negative input unexpectedly PASSED ({neg_res.reason})")
                continue

        # 2. Oracle check (fresh sandbox + oracle input MUST pass)
        with tempfile.TemporaryDirectory(prefix=f"dry_ok_{task.id}_") as td_ok:
            sb_ok = Path(td_ok)
            task.prepare_sandbox(sb_ok)
            if task.oracle_apply is None:
                failures.append(f"{task.id}: missing oracle_apply for dry-run self-test")
                continue
            ok_text, ok_trace = task.oracle_apply(sb_ok)
            ok_res = task.grade(sb_ok, ok_text, ok_trace)
            if not ok_res.passed:
                failures.append(f"{task.id}: ORACLE FAILED ({ok_res.reason}) details={ok_res.details}")
                continue

        print(
            f"  [{idx:2d}/{len(tasks)}] PASS  {task.id:<30s} axis={task.axis:<16s} "
            f"entries={entries_created:<3d} neg=FAIL({neg_res.reason[:36]}) oracle=PASS({ok_res.reason[:36]})"
        )

    elapsed = time.perf_counter() - started
    if failures:
        print(f"\n[dry-run] FAILED ({len(failures)}/{len(tasks)} failures in {elapsed:.2f}s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print(f"\n[dry-run] ALL {len(tasks)}/{len(tasks)} tasks verified cleanly (sandbox + negative=FAIL + oracle=PASS) in {elapsed:.2f}s.")
    return 0


# ---------------------------------------------------------------------------
# Scorecard Rendering
# ---------------------------------------------------------------------------

def _pct(num: int, den: int) -> str:
    return f"{(100.0 * num / den):.1f}%" if den > 0 else "0.0%"


def _summarize_harness(records: list[RunMetrics]) -> dict[str, Any]:
    total = len(records)
    passed = sum(1 for r in records if r.passed)
    prompt_toks = sum(r.prompt_tokens for r in records)
    cached_toks = sum(r.cached_tokens for r in records)
    comp_toks = sum(r.completion_tokens for r in records)
    tool_calls = sum(r.tool_calls for r in records)
    tool_errors = sum(r.tool_errors for r in records)
    loop_aborts = sum(1 for r in records if r.loop_aborted)
    timeouts = sum(1 for r in records if r.timed_out)
    latencies = [r.elapsed_s for r in records]
    turns_list = [r.turns for r in records]
    kv_denom = prompt_toks if prompt_toks >= cached_toks else (prompt_toks + cached_toks)
    kv_pct = (100.0 * cached_toks / kv_denom) if kv_denom > 0 else 0.0
    return {
        "total": total,
        "passed": passed,
        "pass_rate": _pct(passed, total),
        "prompt_tokens": prompt_toks,
        "cached_tokens": cached_toks,
        "completion_tokens": comp_toks,
        "kv_cache_hit_pct": round(kv_pct, 2),
        "mean_turns": round(statistics.mean(turns_list), 2) if turns_list else 0.0,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": _pct(tool_errors, tool_calls),
        "loop_aborts": loop_aborts,
        "timeouts": timeouts,
        "mean_latency_s": round(statistics.mean(latencies), 2) if latencies else 0.0,
        "total_latency_s": round(sum(latencies), 2),
    }


def render_scorecard(
    *,
    meta: dict[str, Any],
    tasks: list[TaskSpec],
    harnesses: list[str],
    results: list[RunMetrics],
) -> str:
    by_harness: dict[str, list[RunMetrics]] = defaultdict(list)
    by_pair: dict[tuple[str, str], RunMetrics] = {}
    for r in results:
        by_harness[r.harness].append(r)
        by_pair[(r.harness, r.task_id)] = r

    lines: list[str] = [
        "# Live Harness Benchmark Scorecard (ADR 0016)",
        "",
        f"- **Timestamp (UTC)**: `{meta['timestamp_utc']}`",
        f"- **Git Commit**: `{meta.get('git_sha') or 'unknown'}`",
        f"- **Tier**: `{meta['tier']}` (`{len(tasks)}` tasks)",
        f"- **Model**: `{meta['model']}` @ `{meta['base_url']}`",
        f"- **Timeout**: `{meta['timeout_s']}s` (strictly sequential 1-slot execution)",
        f"- **Harnesses**: `{', '.join(harnesses)}`",
        "",
        "## Head-to-Head Summary",
        "",
        "| Harness | Pass@1 | Passed | Prompt Tok | Cached Tok | KV Hit % | Comp Tok | Mean Turns | Tool Calls | Tool Err | Loop Aborts | Timeouts | Mean Lat (s) | Total Lat (s) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for h in harnesses:
        s = _summarize_harness(by_harness.get(h, []))
        lines.append(
            f"| `{h}` | **{s['pass_rate']}** | {s['passed']}/{s['total']} | "
            f"{s['prompt_tokens']:,} | {s['cached_tokens']:,} | {s['kv_cache_hit_pct']:.1f}% | "
            f"{s['completion_tokens']:,} | {s['mean_turns']:.2f} | {s['tool_calls']} | "
            f"{s['tool_errors']} ({s['tool_error_rate']}) | {s['loop_aborts']} | {s['timeouts']} | "
            f"{s['mean_latency_s']:.1f} | {s['total_latency_s']:.1f} |"
        )

    lines.extend(["", "## Per-Axis Breakdown", ""])
    header = "| Axis | Tasks | " + " | ".join(f"`{h}` Pass@1" for h in harnesses) + " |"
    sep = "| --- | ---: | " + " | ".join("---:" for _ in harnesses) + " |"
    lines.extend([header, sep])
    for axis in AXES:
        axis_tasks = [t for t in tasks if t.axis == axis]
        if not axis_tasks:
            continue
        cells = []
        for h in harnesses:
            recs = [by_pair[(h, t.id)] for t in axis_tasks if (h, t.id) in by_pair]
            p = sum(1 for r in recs if r.passed)
            cells.append(f"{p}/{len(recs)} ({_pct(p, len(recs))})")
        lines.append(f"| `{axis}` | {len(axis_tasks)} | " + " | ".join(cells) + " |")

    lines.extend(["", "## Per-Task Results", ""])
    t_head = "| Task ID | Axis | Dataset | " + " | ".join(f"`{h}`" for h in harnesses) + " |"
    t_sep = "| --- | --- | --- | " + " | ".join("---" for _ in harnesses) + " |"
    lines.extend([t_head, t_sep])
    for t in tasks:
        cells = []
        for h in harnesses:
            r = by_pair.get((h, t.id))
            if r is None:
                cells.append("MISSING")
            else:
                verdict = "PASS" if r.passed else "FAIL"
                cells.append(
                    f"**{verdict}** ({r.elapsed_s:.1f}s, {r.turns}t, "
                    f"{r.prompt_tokens:,}p/{r.kv_cache_hit_pct:.0f}%kv) `{r.grade_reason[:48]}`"
                )
        lines.append(f"| `{t.id}` | `{t.axis}` | `{t.source_dataset}` | " + " | ".join(cells) + " |")

    # Raw Failure Diagnostics (Zero-Trust: never hide failure evidence)
    failed_records = [r for r in results if not r.passed]
    lines.extend(["", "## Failure Diagnostics (Verbatim)", ""])
    if not failed_records:
        lines.append("Zero failures recorded.")
    else:
        for r in failed_records:
            lines.append(f"### `{r.harness}` / `{r.task_id}` — FAIL")
            lines.append(f"- **Reason**: `{r.grade_reason}`")
            lines.append(f"- **Exit Code**: `{r.rc}` | **Timed Out**: `{r.timed_out}` | **Stop Reason**: `{r.stop_reason}` | **Elapsed**: `{r.elapsed_s:.2f}s`")
            lines.append(f"- **Raw Events**: `{r.raw_events_path}`")
            if r.stderr_tail.strip():
                tail_clean = r.stderr_tail.strip().replace("```", "'''")[-400:]
                lines.append(f"- **Stderr Tail**:\n```text\n{tail_clean}\n```")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Main Sequential Live Benchmark Execution
# ---------------------------------------------------------------------------

def run_live(args: argparse.Namespace, tasks: list[TaskSpec], harnesses: list[str]) -> int:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.results_dir) if args.results_dir else (RESULTS_ROOT / ts)
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "timestamp_utc": ts,
        "git_sha": _git_head_sha(),
        "tier": args.tier,
        "harnesses": harnesses,
        "base_url": args.base_url,
        "model": args.model,
        "timeout_s": args.timeout,
        "mcode_prompt_mode": args.mcode_prompt_mode,
        "mcode_mode": args.mcode_mode,
        "mcode_max_steps": args.mcode_max_steps,
        "task_ids": [t.id for t in tasks],
    }
    (out_dir / "run_meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    all_results: list[RunMetrics] = []
    runners = [
        build_runner(
            h,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            timeout_s=args.timeout,
            mcode_prompt_mode=args.mcode_prompt_mode,
            mcode_context_mode=args.mcode_mode,
            mcode_max_steps=args.mcode_max_steps,
        )
        for h in harnesses
    ]

    try:
        # Strictly sequential execution: one harness at a time, one task at a time (1-slot GPU safe)
        for runner in runners:
            print(f"\n=== Running harness: {runner.name} ({len(tasks)} tasks, timeout={args.timeout}s) ===", flush=True)
            for idx, task in enumerate(tasks, 1):
                print(f"[{runner.name}] ({idx}/{len(tasks)}) {task.id} ({task.axis}) ...", flush=True)
                try:
                    metrics = runner.run_task(task, artifact_dir=raw_dir)
                except Exception as exc:
                    metrics = RunMetrics(
                        harness=runner.name,
                        task_id=task.id,
                        axis=task.axis,
                        source_dataset=task.source_dataset,
                        passed=False,
                        grade_reason=f"runner_exception: {type(exc).__name__}: {exc}",
                        elapsed_s=0.0,
                        rc=-1,
                        timed_out=False,
                        turns=0,
                        prompt_tokens=0,
                        cached_tokens=0,
                        completion_tokens=0,
                        kv_cache_hit_pct=0.0,
                        tool_calls=0,
                        tool_errors=0,
                        loop_aborted=False,
                        sampling_params={},
                        final_text="",
                        raw_events_path="",
                        stderr_tail=repr(exc),
                    )
                all_results.append(metrics)

                # Save per-task JSON immediately so partial runs survive crashes/interrupts
                per_task_path = raw_dir / f"{runner.name}__{task.id}.json"
                per_task_path.write_text(
                    json.dumps(metrics.to_dict(), indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                verdict = "PASS" if metrics.passed else "FAIL"
                print(
                    f"  -> {verdict} | {metrics.elapsed_s:.1f}s | turns={metrics.turns} | "
                    f"tok={metrics.prompt_tokens:,}in/{metrics.cached_tokens:,}kv({metrics.kv_cache_hit_pct:.1f}%)/"
                    f"{metrics.completion_tokens:,}out | tools={metrics.tool_calls}(err={metrics.tool_errors}) | "
                    f"{metrics.grade_reason}",
                    flush=True,
                )
    finally:
        for runner in runners:
            close_fn = getattr(runner, "close", None)
            if callable(close_fn):
                close_fn()

    # Save combined JSON and Markdown scorecard
    (out_dir / "results.json").write_text(
        json.dumps([r.to_dict() for r in all_results], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    scorecard_md = render_scorecard(meta=meta, tasks=tasks, harnesses=harnesses, results=all_results)
    scorecard_path = out_dir / "scorecard.md"
    scorecard_path.write_text(scorecard_md, encoding="utf-8")

    print(f"\nScorecard written to: {scorecard_path}")
    for h in harnesses:
        s = _summarize_harness([r for r in all_results if r.harness == h])
        print(
            f"  {h:<8s} Pass@1={s['pass_rate']} ({s['passed']}/{s['total']}) | "
            f"prompt={s['prompt_tokens']:,} kv={s['kv_cache_hit_pct']:.1f}% | "
            f"mean_lat={s['mean_latency_s']:.1f}s | timeouts={s['timeouts']} aborts={s['loop_aborts']}"
        )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="ADR 0016 Live Harness Benchmark & Peer Harness Comparison (penna vs mcode)"
    )
    p.add_argument("--tier", type=int, choices=(1, 2), default=1, help="Benchmark tier: 1 (15 tasks) or 2 (59 tasks)")
    p.add_argument("--harnesses", default="penna,mcode", help="Comma-separated harnesses to run (penna,mcode)")
    p.add_argument("--base-url", default="http://127.0.0.1:8080/v1", help="OpenAI-compatible endpoint base URL")
    p.add_argument("--model", default="qwen4-35b-a3b-compact", help="Model ID served by endpoint")
    p.add_argument("--api-key", default="local", help="API key for local endpoint")
    p.add_argument("--timeout", type=float, default=300.0, help="Per-task wall-clock timeout in seconds (default: 300)")
    p.add_argument("--mcode-prompt-mode", choices=("coding", "tui", "work"), default="coding", help="mcode --prompt-mode")
    p.add_argument("--mcode-mode", choices=("standard", "lightweight"), default="standard", help="mcode --mode")
    p.add_argument("--mcode-max-steps", type=int, default=40, help="mcode --max-steps")
    p.add_argument("--limit", type=int, default=None, help="Run only the first N tasks")
    p.add_argument("--task-ids", default="", help="Comma-separated list of specific task IDs to run")
    p.add_argument("--axes", default="", help=f"Comma-separated axes filter ({','.join(AXES)})")
    p.add_argument("--results-dir", default="", help="Override output results directory")
    p.add_argument("--dry-run", action="store_true", help="Verify tasks, sandboxes, and graders offline (no live LLM calls)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    harnesses = [h.strip().lower() for h in args.harnesses.split(",") if h.strip()]
    for h in harnesses:
        if h not in ("penna", "mcode"):
            print(f"Error: unsupported harness {h!r} (expected 'penna' or 'mcode')", file=sys.stderr)
            return 2

    all_tasks = load_tasks(tier=args.tier)
    tasks = _filter_tasks(all_tasks, task_ids=args.task_ids, axes=args.axes, limit=args.limit)
    if not tasks:
        print("Error: zero tasks matched filter criteria", file=sys.stderr)
        return 2

    if args.dry_run:
        return run_dry_run(tasks, tier=args.tier, harnesses=harnesses)
    return run_live(args, tasks, harnesses)


if __name__ == "__main__":
    raise SystemExit(main())
