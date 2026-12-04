"""Compare two or more verify_giga run outputs task by task. Standard library only, no model, no network.

An output is the --out folder of one `eval` (its results.json, written by verify_giga.write_results) or that file.
Each output gets a label (A, B, ...) and an identity read from what the harness recorded: harness_source_sha, model
and guards. The first output is the baseline; every other output is shown against it.

Guards are an opaque dict (the harness records them on its `request` trace rows and adds keys over time): `guards_diff`
lists every key whose value is not the same in all outputs, key by key, without knowing any key name.

Numbers per task and output, over its valid runs (status pass or fail; invalid and error runs say nothing about the
model and are only counted):
- result: PASS (all valid runs passed), FAIL (none), MIXED, INVALID (no valid run).
- tokens: mean of prompt + completion tokens. Source per run: the trace (`trace` block of the run record: every model
  call of every agent and role, so compaction, classifier and hook calls count), else the session log (last usage per
  lead turn, the older record). The source is named in the JSON; two sources are never silently mixed in one
  comparison (a warning says so).
- seconds: mean wall time of the `giga -p` launch.
"""

from __future__ import annotations

import json
import string
from pathlib import Path

VALID = ("pass", "fail")


class CompareError(Exception):
    pass


def load_output(path) -> dict:
    p = Path(path)
    f = p / "results.json" if p.is_dir() else p
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CompareError(f"cannot read {f}: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise CompareError(f"{f} is not a verify_giga results.json (no `runs` list)")
    return {"source": str(p), "header": data.get("header") or {}, "runs": data["runs"]}


def _csv(values) -> str:
    return ",".join(sorted({x for v in values for x in str(v or "").split(",") if x}))


def output_labels(header: dict, runs: list[dict]) -> dict:
    """harness_source_sha, model and guards of one output. Per-run `trace` blocks win; the header is the fallback
    (a hand-made or older output). More than one sha or model in one output are all listed, comma separated.
    Missing guards are {} (the harness did not record them)."""
    traces = [r.get("trace") or {} for r in runs]
    all_guards = [t["guards"] for t in traces if isinstance(t.get("guards"), dict) and t["guards"]]
    guards = all_guards[0] if all_guards else (header.get("guards") if isinstance(header.get("guards"), dict) else {})
    return {"harness_source_sha": _csv(t.get("harness_source_sha") for t in traces) or _csv([header.get("harness_source_sha")]),
            "model": _csv(t.get("model") for t in traces) or _csv([header.get("model")]),
            "guards": guards, "guards_mixed": len({json.dumps(g, sort_keys=True) for g in all_guards}) > 1}


def _tokens(rec: dict) -> tuple[int | None, str]:
    t = rec.get("trace") or {}
    if int(t.get("model_calls") or 0) > 0:
        return int(t.get("prompt_tokens") or 0) + int(t.get("completion_tokens") or 0), "trace"
    m = rec.get("metrics") or {}
    if "prompt_tokens" in m:
        return int(m.get("prompt_tokens") or 0) + int(m.get("completion_tokens") or 0), "session"
    return None, "none"


def cache_hit(runs: list[dict]) -> float | None:
    """Share of prompt tokens the server read from its KV cache, over every run of one output that recorded it
    (trace cached_tokens / trace prompt_tokens). None when no run recorded it (an older harness), not 0."""
    traces = [t for t in (r.get("trace") or {} for r in runs) if t.get("cached_tokens") is not None]
    prompt = sum(int(t.get("prompt_tokens") or 0) for t in traces)
    return round(sum(int(t["cached_tokens"]) for t in traces) / prompt, 4) if prompt else None


def _mean(values: list[float], digits: int) -> float | None:
    return round(sum(values) / len(values), digits) if values else None


def task_stats(records: list[dict]) -> dict:
    valid = [r for r in records if r.get("status") in VALID]
    npass = sum(1 for r in valid if r["status"] == "pass")
    outcome = "INVALID" if not valid else "PASS" if npass == len(valid) else "FAIL" if npass == 0 else "MIXED"
    toks = [_tokens(r) for r in valid]
    secs = [float(r["metrics"]["wall_seconds"]) for r in valid if (r.get("metrics") or {}).get("wall_seconds") is not None]
    mean_tokens = _mean([t for t, _ in toks if t is not None], 0)
    return {"trials": len(records), "valid": len(valid), "pass": npass, "invalid": len(records) - len(valid),
            "outcome": outcome, "tokens": None if mean_tokens is None else int(mean_tokens),
            "seconds": _mean(secs, 1), "tokens_sources": sorted({s for _, s in toks}),
            "token_sum": sum(t for t, _ in toks if t is not None) if any(t is not None for t, _ in toks) else None,
            "second_sum": round(sum(secs), 1) if secs else None}


def _diff(base: dict | None, other: dict | None) -> dict:
    if base is None or other is None:
        return {"outcome": None, "tokens": None, "tokens_pct": None, "seconds": None}
    d_tokens = None if base["tokens"] is None or other["tokens"] is None else other["tokens"] - base["tokens"]
    pct = round(100.0 * d_tokens / base["tokens"], 1) if d_tokens is not None and base["tokens"] else None
    d_secs = None if base["seconds"] is None or other["seconds"] is None else round(other["seconds"] - base["seconds"], 1)
    return {"outcome": "same" if base["outcome"] == other["outcome"] else f"{base['outcome']}->{other['outcome']}",
            "tokens": d_tokens, "tokens_pct": pct, "seconds": d_secs}


def guards_diff(runs: list[dict]) -> list[dict]:
    """Key by key: every guard key whose value is not the same in all outputs. The keys are the harness's business
    (it adds new ones over time), so nothing here knows a key name. A key an output did not record is None
    (null in the JSON), which is not the same as False."""
    rows = []
    for key in sorted({k for r in runs for k in r["guards"]}):
        values = {r["label"]: r["guards"].get(key) for r in runs}
        if len({json.dumps(v, sort_keys=True, default=str) for v in values.values()}) > 1:
            rows.append({"key": key, "values": values})
    return rows


def _label(i: int) -> str:
    return string.ascii_uppercase[i] if i < 26 else f"R{i + 1}"


def compare(outputs: list[dict]) -> dict:
    labels = [_label(i) for i in range(len(outputs))]
    base = labels[0]
    runs, warnings = [], []
    by_task: dict[str, dict[str, dict]] = {}
    for label, out in zip(labels, outputs):
        ident = output_labels(out["header"], out["runs"])
        per: dict[str, list[dict]] = {}
        for r in out["runs"]:
            per.setdefault(str(r.get("task")), []).append(r)
        stats = {task: task_stats(rs) for task, rs in per.items()}
        for task, st in stats.items():
            by_task.setdefault(task, {})[label] = st
        sources = sorted({s for st in stats.values() for s in st["tokens_sources"] if s != "none"})
        runs.append({"label": label, "source": out["source"], "harness_source_sha": ident["harness_source_sha"],
                     "model": ident["model"], "guards": ident["guards"], "fingerprint": out["header"].get("fingerprint") or "",
                     "stub": bool(out["header"].get("stub")), "cache_hit": cache_hit(out["runs"]),
                     "tokens_source": sources[0] if len(sources) == 1 else "mixed" if sources else "none",
                     "totals": {"tasks": len(stats), "pass": sum(st["pass"] for st in stats.values()),
                                "valid": sum(st["valid"] for st in stats.values()),
                                "invalid": sum(st["invalid"] for st in stats.values()),
                                "tokens": _total([st["token_sum"] for st in stats.values()]),
                                "seconds": _total([st["second_sum"] for st in stats.values()], 1)}})
        if "," in ident["harness_source_sha"]:
            warnings.append(f"{label}: more than one source tree in one output ({ident['harness_source_sha']}); "
                            "its runs were made on different code")
        if ident["guards_mixed"]:
            warnings.append(f"{label}: the runs of this output recorded different guards; the first is shown")
    # "mixed" is one output that already uses both sources: two such outputs still add up different things
    if len({r["tokens_source"] for r in runs} - {"none"}) > 1 or any(r["tokens_source"] == "mixed" for r in runs):
        warnings.append("tokens are not comparable: " + ", ".join(f"{r['label']} uses {r['tokens_source']}" for r in runs)
                        + " (trace = all model calls, session = lead turns only)")
    if len({r["stub"] for r in runs}) > 1:
        warnings.append("pass rates are not comparable: " + ", ".join(
            f"{r['label']} is a {'stub' if r['stub'] else 'real-model'} run" for r in runs))
    tasks = []
    for task in sorted(by_task):
        cells = {lb: by_task[task].get(lb) for lb in labels}
        diff = {lb: _diff(cells[base], cells[lb]) for lb in labels[1:]}
        changed = any(d["outcome"] != "same" for d in diff.values())     # None (present on one side only) counts
        tasks.append({"task": task, "by_run": {lb: _public(c) for lb, c in cells.items()}, "diff": diff, "changed": changed})
    return {"schema": 1, "baseline": base, "runs": runs, "guards_diff": guards_diff(runs), "tasks": tasks,
            "warnings": warnings}


def _total(values: list, digits: int | None = None):
    """Sum of the values that exist; None (missing, not 0) when no task has one."""
    have = [v for v in values if v is not None]
    if not have:
        return None
    return round(sum(have), digits) if digits is not None else sum(have)


def _public(st: dict | None) -> dict | None:
    return None if st is None else {k: v for k, v in st.items() if k not in ("token_sum", "second_sum")}


# ----------------------------------------------------------------------------- text table

def _guard_text(v) -> str:
    return "on" if v is True else "off" if v is False else "n/a" if v is None else str(v)


def _guards_text(g: dict) -> str:
    return ",".join(f"{k}={_guard_text(v)}" for k, v in g.items()) or "-"


def _n(v, unit="") -> str:
    return "-" if v is None else f"{v:,}{unit}"


def _result_text(st: dict | None) -> str:
    if st is None:
        return "-"
    extra = f", {st['invalid']} invalid" if st["invalid"] else ""
    return f"{st['outcome']} ({st['pass']}/{st['valid']}{extra})"


def _delta_text(d: dict, here: dict | None, base: dict | None, base_label: str, label: str) -> str:
    if d["outcome"] is None:
        return f"only in {base_label}" if here is None and base is not None else f"only in {label}" if base is None and here is not None else "-"
    parts = [d["outcome"]]
    if d["tokens"] is not None:
        pct = "" if d["tokens_pct"] is None else f" ({d['tokens_pct']:+.1f}%)"
        parts.append(f"{d['tokens']:+,} tok{pct}")
    if d["seconds"] is not None:
        parts.append(f"{d['seconds']:+.1f} s")
    return ", ".join(parts)


def format_compare(cmp: dict) -> str:
    labels = [r["label"] for r in cmp["runs"]]
    base = cmp["baseline"]
    lines = [f"Runs (baseline: {base})"]
    for r in cmp["runs"]:
        lines.append(f"  {r['label']}  sha={r['harness_source_sha'] or '-'}  model={r['model'] or '-'}  "
                     f"guards={_guards_text(r['guards'])}  tokens-from={r['tokens_source']}  "
                     f"cache-hit={'n/a' if r['cache_hit'] is None else format(r['cache_hit'], '.1%')}  [{r['source']}]")
    if cmp["guards_diff"]:
        width = max(len(row["key"]) for row in cmp["guards_diff"])
        lines += ["", "Guards that differ (n/a = not recorded)"]
        lines += [f"  {row['key'].ljust(width)}  " + "  ".join(f"{lb}={_guard_text(row['values'][lb])}" for lb in labels)
                  for row in cmp["guards_diff"]]
    else:
        lines += ["", "Guards that differ: none"]
    header = ["task"]
    for lb in labels:
        header += [f"{lb} result", f"{lb} tokens", f"{lb} s"]
    header += [f"{lb} vs {base}" for lb in labels[1:]]
    rows = []
    for t in cmp["tasks"]:
        row = [t["task"]]
        for lb in labels:
            c = t["by_run"][lb]
            row += [_result_text(c), _n(None if c is None else c["tokens"]), _n(None if c is None else c["seconds"])]
        row += [_delta_text(t["diff"][lb], t["by_run"][lb], t["by_run"][base], base, lb) for lb in labels[1:]]
        rows.append(row)
    total = ["TOTAL"]
    for r in cmp["runs"]:
        tt = r["totals"]
        total += [f"{tt['pass']}/{tt['valid']} pass", _n(tt["tokens"]), _n(tt["seconds"])]
    b = cmp["runs"][0]["totals"]
    for r in cmp["runs"][1:]:
        tt = r["totals"]
        parts = [f"{tt['pass'] - b['pass']:+d} pass"]
        if tt["tokens"] is not None and b["tokens"] is not None:      # one side missing: no difference to show
            parts.append(f"{tt['tokens'] - b['tokens']:+,} tok")
        if tt["seconds"] is not None and b["seconds"] is not None:
            parts.append(f"{tt['seconds'] - b['seconds']:+.1f} s")
        total.append(", ".join(parts))
    table = [header, *rows, total]
    widths = [max(len(row[i]) for row in table) for i in range(len(header))]
    lines += ["", *("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in table)]
    if not rows:
        lines.append("(no task in any output)")
    changed = [t["task"] for t in cmp["tasks"] if t["changed"]]
    lines += ["", f"Tasks whose result differs from {base} or that are missing on one side: "
                  + (", ".join(changed) if changed else "none")]
    lines += [f"WARNING: {w}" for w in cmp["warnings"]]
    return "\n".join(lines)
