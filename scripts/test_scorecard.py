"""Unified quality scorecard for GIGA_Harness.

Aggregates JUnit XML (test pass rate & duration), coverage.py JSON (overall and
core-module line + branch coverage), and optional live eval_closeness report (one <run-id>.json from temp/eval_closeness/)
(pass@1, pass^k, Closeness, latency p50/p95, failure taxonomy) into a single
machine-checked JSON + Markdown scorecard.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path

# 通過率門檻只在 eval_closeness.GATES 定義一份（--enforce 也用它）。這支腳本可能由 importlib 以路徑載入，
# scripts/ 不一定在 sys.path 上，所以先暫時加進去再拿掉，不留下副作用
_HERE = str(Path(__file__).resolve().parent)
sys.path.insert(0, _HERE)
try:
    from eval_closeness import GATES
finally:
    sys.path.remove(_HERE)

CORE_MODULES = (
    "runtime/loop.py",
    "model/client.py",
    "model/pool.py",
    "context/compact.py",
    "permission/engine.py",
    "model/classifier.py",
    "tools/files.py",
    "tools/mcp.py",
    "permission/checkpoint.py",
)


@dataclass(frozen=True)
class GateResult:
    name: str
    measured: str
    target: str
    passed: bool
    detail: str = ""


def parse_junit(path: Path) -> dict:
    tree = ET.parse(path)
    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
    failures = sum(int(s.attrib.get("failures", 0)) for s in suites)
    errors = sum(int(s.attrib.get("errors", 0)) for s in suites)
    skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
    duration_s = round(sum(float(s.attrib.get("time", 0.0)) for s in suites), 2)
    executed = max(0, tests - skipped)
    passed = max(0, executed - failures - errors)
    rate = round(100.0 * passed / executed, 2) if executed else 0.0
    return {
        "tests": tests,
        "executed": executed,
        "passed": passed,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "pass_rate_pct": rate,
        "duration_s": duration_s,
    }


def parse_coverage(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_files = data.get("files") or {}
    source_files: dict[str, dict] = {}
    for fname, info in raw_files.items():
        norm = fname.replace("\\", "/")
        if "/tests/" in norm or "/demos/" in norm:
            continue
        s = info.get("summary") or {}
        ns = int(s.get("num_statements", 0))
        cl = int(s.get("covered_lines", 0))
        nb = int(s.get("num_branches", 0))
        cb = int(s.get("covered_branches", 0))
        source_files[norm] = {
            "line_pct": round(100.0 * cl / ns, 2) if ns else 100.0,
            "branch_pct": round(100.0 * cb / nb, 2) if nb else 100.0,
            "covered_lines": cl,
            "num_statements": ns,
            "covered_branches": cb,
            "num_branches": nb,
            "missing_lines": int(s.get("missing_lines", 0)),
            "missing_branches": int(s.get("missing_branches", 0)),
        }
    total_cl = sum(v["covered_lines"] for v in source_files.values())
    total_ns = sum(v["num_statements"] for v in source_files.values())
    total_cb = sum(v["covered_branches"] for v in source_files.values())
    total_nb = sum(v["num_branches"] for v in source_files.values())
    return {
        "overall": {
            "line_pct": round(100.0 * total_cl / total_ns, 2) if total_ns else 0.0,
            "branch_pct": round(100.0 * total_cb / total_nb, 2) if total_nb else 0.0,
            "covered_lines": total_cl,
            "num_statements": total_ns,
            "covered_branches": total_cb,
            "num_branches": total_nb,
        },
        "files": source_files,
    }


def evaluate_scorecard(
    *,
    junit: dict | None = None,
    coverage: dict | None = None,
    eval_report: dict | None = None,
    line_target: float = 95.0,
    branch_target: float = 90.0,
    core_line_target: float = 95.0,
    core_branch_target: float = 90.0,
    max_suite_s: float = 90.0,
) -> tuple[bool, list[GateResult]]:
    gates: list[GateResult] = []
    if junit is not None:
        ok = junit["failures"] == 0 and junit["errors"] == 0 and junit["executed"] > 0
        gates.append(GateResult(
            name="unit_pass_rate",
            measured=f"{junit['pass_rate_pct']:.1f}% ({junit['passed']}/{junit['executed']})",
            target="100.0% (0 failed, 0 errors)",
            passed=ok,
            detail=f"skipped={junit['skipped']}, duration={junit['duration_s']}s",
        ))
        gates.append(GateResult(
            name="suite_wall_time",
            measured=f"{junit['duration_s']}s",
            target=f"<= {max_suite_s}s",
            passed=junit["duration_s"] <= max_suite_s,
        ))
    if coverage is not None:
        ov = coverage["overall"]
        gates.append(GateResult(
            name="overall_line_coverage",
            measured=f"{ov['line_pct']:.1f}% ({ov['covered_lines']}/{ov['num_statements']})",
            target=f">= {line_target:.1f}%",
            passed=ov["line_pct"] >= line_target,
        ))
        gates.append(GateResult(
            name="overall_branch_coverage",
            measured=f"{ov['branch_pct']:.1f}% ({ov['covered_branches']}/{ov['num_branches']})",
            target=f">= {branch_target:.1f}%",
            passed=ov["branch_pct"] >= branch_target,
        ))
        files = coverage["files"]
        failing_core: list[str] = []
        for suffix in CORE_MODULES:
            matched = [v for k, v in files.items() if k.endswith("/" + suffix) or k == f"agent_harness/{suffix}"]
            if not matched:
                failing_core.append(f"{suffix}(missing)")
                continue
            m = matched[0]
            if m["line_pct"] < core_line_target or m["branch_pct"] < core_branch_target:
                failing_core.append(f"{suffix}(L={m['line_pct']:.1f}%,B={m['branch_pct']:.1f}%)")
        gates.append(GateResult(
            name="core_modules_coverage",
            measured=f"{len(CORE_MODULES) - len(failing_core)}/{len(CORE_MODULES)} passing",
            target=f"all >= {core_line_target:.1f}% L / {core_branch_target:.1f}% B",
            passed=len(failing_core) == 0,
            detail=", ".join(failing_core) if failing_core else "all core modules pass",
        ))
    if eval_report is not None:
        giga = (eval_report.get("summary") or {}).get("giga") or {}
        by_suite = giga.get("by_suite") or {}
        for suite, target in GATES.items():
            if suite in by_suite:
                rate = float(by_suite[suite].get("pass_at_1", by_suite[suite].get("rate", 0.0)))
                gates.append(GateResult(
                    name=f"live_eval_{suite}_pass_at_1",
                    measured=f"{rate * 100:.1f}%",
                    target=f">= {target * 100:.1f}%",
                    passed=rate >= target,    # 都用 0 到 1 的比例比，不乘 100 再比，免得浮點誤差讓剛好等於門檻的值沒過
                ))
    all_ok = all(g.passed for g in gates) if gates else False
    return all_ok, gates


def render_markdown(all_ok: bool, gates: list[GateResult], coverage: dict | None) -> str:
    lines = [
        f"# GIGA_Harness Quality Scorecard ({'PASS' if all_ok else 'FAIL'})",
        "",
        "| Gate | Measured | Target | Status | Detail |",
        "|---|---|---|---|---|",
    ]
    for g in gates:
        lines.append(f"| {g.name} | {g.measured} | {g.target} | {'PASS' if g.passed else 'FAIL'} | {g.detail} |")
    if coverage is not None:
        rows = sorted(
            coverage["files"].items(),
            key=lambda kv: (kv[1]["missing_lines"] + kv[1]["missing_branches"]),
            reverse=True,
        )[:15]
        lines += [
            "",
            "## Top Coverage Gaps",
            "",
            "| Module | Line % | Branch % | Missing Lines | Missing Branches |",
            "|---|---|---|---|---|",
        ]
        for mod, s in rows:
            lines.append(
                f"| {mod} | {s['line_pct']:.1f}% | {s['branch_pct']:.1f}% | "
                f"{s['missing_lines']} | {s['missing_branches']} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="GIGA_Harness unified quality scorecard")
    p.add_argument("--junit", default="", help="Path to pytest JUnit XML")
    p.add_argument("--coverage", default="", help="Path to coverage.py JSON report")
    p.add_argument("--eval", dest="eval_path", default="", help="Path to one eval_closeness report (a <run-id>.json under temp/eval_closeness/)")
    p.add_argument("--line-target", type=float, default=95.0)
    p.add_argument("--branch-target", type=float, default=90.0)
    p.add_argument("--out-json", default="temp/scorecard.json")
    p.add_argument("--out-md", default="temp/scorecard.md")
    p.add_argument("--enforce", action="store_true", help="Exit 1 if any gate fails")
    args = p.parse_args(argv)

    junit = parse_junit(Path(args.junit)) if args.junit and Path(args.junit).is_file() else None
    cov = parse_coverage(Path(args.coverage)) if args.coverage and Path(args.coverage).is_file() else None
    ev = json.loads(Path(args.eval_path).read_text(encoding="utf-8")) if args.eval_path and Path(args.eval_path).is_file() else None

    all_ok, gates = evaluate_scorecard(
        junit=junit,
        coverage=cov,
        eval_report=ev,
        line_target=args.line_target,
        branch_target=args.branch_target,
        core_line_target=args.line_target,
        core_branch_target=args.branch_target,
    )
    md = render_markdown(all_ok, gates, cov)
    payload = {
        "passed": all_ok,
        "gates": [asdict(g) for g in gates],
        "junit": junit,
        "coverage_overall": cov["overall"] if cov else None,
    }
    Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    Path(args.out_md).write_text(md, encoding="utf-8")
    print(md)
    return 0 if (all_ok or not args.enforce) else 1


if __name__ == "__main__":
    raise SystemExit(main())
