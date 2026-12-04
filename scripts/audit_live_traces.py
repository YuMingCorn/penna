"""Forensic trajectory auditor for GIGA_Harness live evaluation reports and JSONL traces."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def audit(report_path: Path, out_path: Path | None = None) -> str:
    data = json.loads(report_path.read_text(encoding="utf-8"))
    lines = [
        "# GIGA_Harness Live Trajectory Forensic Audit",
        "",
        "| Task | Pass | Time | Turns | Tool Sequence | Subagents (ok/fail) | ToolSearch / Deferred | Hook Blocks | Errors |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    findings: list[str] = []
    for r in data.get("results") or []:
        if r.get("runner") != "giga":
            continue
        t = r.get("telemetry") or {}
        tid = r["task_id"]
        seq = " -> ".join(t.get("tool_sequence") or []) or "(none)"
        sub_s = f"{t.get('subagent_spawns', 0)}/{t.get('subagent_failures', 0)}"
        def_s = f"{t.get('tool_search_used', False)} / {','.join(t.get('deferred_tools_called') or []) or '-'}"
        lines.append(
            f"| {tid} | {'PASS' if r['passed'] else 'FAIL'} | {r['duration_s']}s | {t.get('turns', 0)} | "
            f"{seq} | {sub_s} | {def_s} | {t.get('hook_blocks', 0)} | {t.get('tool_error_count', 0)} |"
        )
        # Automated anomaly checks (never fool ourselves!)
        if t.get("error_samples"):
            findings.append(f"- **{tid}** had {t['tool_error_count']} tool error(s): {t['error_samples']}")
        # 這裡不判斷「有沒有照提示用指定的工具」：題目是看結果（檔案內容、答案），沒呼叫某個工具不等於作弊
        # （直接讀檔也找得到答案）。要求一定得用某個功能的題，由題目自己的 check_fn 當前提檢查。
        if t.get("turns", 0) >= 10:
            findings.append(f"- **HIGH TURN COUNT ({tid})**: took {t['turns']} turns ({r['duration_s']}s); inspect for looping or retries.")

    lines += ["", "## Forensic Findings & Anomalies", ""]
    if findings:
        lines.extend(findings)
    else:
        lines.append("- No anomalies detected.")
    text = "\n".join(lines) + "\n"
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    return text


def latest_report(directory: Path) -> Path:
    """報告檔名以時間戳記開頭，依檔名排序最後一個就是最新的。"""
    reports = sorted(directory.glob("*.json"))
    if not reports:
        raise SystemExit(f"{directory} 裡沒有報告；先跑 scripts/eval_closeness.py，或用 --report 指定一份")
    return reports[-1]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Audit GIGA_Harness live eval trajectories")
    p.add_argument("--report", default="", help="eval_closeness 的一份報告；不給就用 temp/eval_closeness/ 裡最新的")
    p.add_argument("--out", default="temp/harness_audit_report.md")
    args = p.parse_args(argv)
    report = Path(args.report) if args.report else latest_report(Path("temp/eval_closeness"))
    print(audit(report, Path(args.out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
