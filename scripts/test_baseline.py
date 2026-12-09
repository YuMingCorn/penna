"""Measure penna's test suite once, or compare two measurements.

    python scripts/test_baseline.py -o internal/00-overview/test-baseline-0.0.330.json
        run the whole suite once with coverage and write one JSON: test counts (pytest items, and test functions with
        parametrize ids removed), wall time,
        per-module line coverage, per-test-file seconds
    python scripts/test_baseline.py --compare OLD.json NEW.json [--drop 15]
        print the count delta and every module whose line coverage fell by more than --drop points;
        exit 1 when there is such a module or NEW has failing tests. Run this after every test-deletion batch.

Why TERM and NO_COLOR are removed: a tool shell sets TERM=dumb and NO_COLOR=1, and about 22 terminal and card-colour
tests fail from those two variables alone.
Why coverage uses a temporary config: a test that runs penna through subprocess.run or Popen (the cassette,
startup and CLI-interrupt tests) runs most of src/penna/cli in the child, and pytest-cov 7 measures that child only when
the coverage config has patch = ["subprocess"]. The temporary config is pyproject.toml plus that one line, so
pyproject.toml stays unchanged. Limits: a child started in a pseudo-terminal (tests/terminal) added no coverage in a
check of test_real_terminal.py (cause not confirmed), and any child that is killed instead of exiting cleanly loses its data.
Coverage here is line coverage: covered lines / statements. Branch data is recorded by pyproject.toml but not used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RANK = {"passed": 0, "skipped": 1, "failed": 2}  # a test with two junit entries (call + teardown error) keeps the worst


def _pct(summary: dict) -> float:
    return 100.0 if not summary["num_statements"] else round(100 * summary["covered_lines"] / summary["num_statements"], 1)


def _test_file(classname: str) -> str:
    """tests.terminal.test_x.TestY -> tests/terminal/test_x.py (junit's own file attribute names hypothesis for stateful tests)."""
    parts = classname.split(".")
    for end in range(len(parts), 0, -1):
        if (ROOT / "/".join(parts[:end])).with_suffix(".py").is_file():
            return "/".join(parts[:end]) + ".py"
    return classname


def measure(workers: int) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        junit, cov_json, rc_file = tmp_dir / "junit.xml", tmp_dir / "cov.json", tmp_dir / "coverage.toml"
        rc_file.write_text((ROOT / "pyproject.toml").read_text(encoding="utf-8").replace(
            "[tool.coverage.run]\n", '[tool.coverage.run]\npatch = ["subprocess"]\n', 1), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("TERM", "NO_COLOR", "VIRTUAL_ENV")}
        env["COVERAGE_FILE"] = str(tmp_dir / ".coverage")
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", str(workers), "--cov=penna",
               f"--cov-config={rc_file}", f"--cov-report=json:{cov_json}", f"--junitxml={junit}"]
        start = time.monotonic()
        exit_code = subprocess.run(cmd, cwd=ROOT, env=env).returncode
        wall = time.monotonic() - start
        if not junit.exists() or not cov_json.exists():
            raise SystemExit(f"pytest exited {exit_code} without writing its reports")

        status: dict[tuple[str, str], str] = {}
        seconds: dict[str, float] = {}
        for case in ET.parse(junit).getroot().iter("testcase"):
            key = (case.get("classname", ""), case.get("name", ""))
            state = "failed" if case.find("failure") is not None or case.find("error") is not None \
                else "skipped" if case.find("skipped") is not None else "passed"
            status[key] = max(status.get(key, state), state, key=RANK.__getitem__)
            path = _test_file(key[0])
            seconds[path] = seconds.get(path, 0.0) + float(case.get("time", 0))

        cov = json.loads(cov_json.read_text(encoding="utf-8"))
        modules = {p.replace("\\", "/").removeprefix("src/"): _pct(f["summary"]) for p, f in sorted(cov["files"].items())}
    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "src/penna/__init__.py").read_text(encoding="utf-8"))
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return {
        "penna_version": version.group(1) if version else None,
        "git_head": head.stdout.strip(),
        "workers": workers,
        "pytest_exit_code": exit_code,
        "tests_collected": len(status),
        "test_functions": len({(cls, name.split("[")[0]) for cls, name in status}),
        "passed": sum(s == "passed" for s in status.values()),
        "failed": sum(s == "failed" for s in status.values()),
        "skipped": sum(s == "skipped" for s in status.values()),
        "wall_seconds": round(wall, 1),
        "overall_line_coverage": _pct(cov["totals"]),
        "per_module_line_coverage": modules,
        "per_test_file_seconds": {p: round(t, 2) for p, t in sorted(seconds.items(), key=lambda kv: -kv[1])},
    }


def compare(old_path: str, new_path: str, drop: float) -> int:
    old, new = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (old_path, new_path))
    for key in ("tests_collected", "test_functions", "passed", "failed", "skipped"):
        if key not in old or key not in new:
            continue
        print(f"{key:16} {old[key]:>6} -> {new[key]:>6}  ({new[key] - old[key]:+d})")
    print(f"{'wall_seconds':16} {old['wall_seconds']:>6} -> {new['wall_seconds']:>6}  ({new['wall_seconds'] - old['wall_seconds']:+.1f})")
    print(f"{'overall coverage':16} {old['overall_line_coverage']:>6} -> {new['overall_line_coverage']:>6}")
    old_cov, new_cov = old["per_module_line_coverage"], new["per_module_line_coverage"]
    drops = sorted((new_cov[m] - pct, m, pct) for m, pct in old_cov.items() if m in new_cov and pct - new_cov[m] > drop)
    print(f"\nmodules whose line coverage fell by more than {drop:g} points: {len(drops)}")
    for delta, module, pct in drops:
        print(f"  {module}  {pct} -> {new_cov[module]}  ({delta:+.1f})")
    if gone := sorted(set(old_cov) - set(new_cov)):
        print(f"\nmodules in OLD but missing from NEW (deleted from src/penna?): {', '.join(gone)}")
    if new["failed"]:
        print(f"\nNEW has {new['failed']} failing test(s)")
    return 1 if drops or new["failed"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("-o", "--out", help="JSON to write (default: test-baseline-<version>.json in the current directory)")
    parser.add_argument("-n", "--workers", type=int, default=4, help="pytest-xdist workers (default 4)")
    parser.add_argument("--compare", nargs=2, metavar=("OLD", "NEW"), help="compare two measurement files instead of measuring")
    parser.add_argument("--drop", type=float, default=15, help="with --compare: report a module that fell by more than this many points (default 15)")
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare, args.drop)
    result = measure(args.workers)
    out = Path(args.out or f"test-baseline-{result['penna_version']}.json")
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"\n{result['tests_collected']} collected ({result['test_functions']} test functions), {result['passed']} passed, {result['failed']} failed, "
          f"{result['skipped']} skipped in {result['wall_seconds']} s; line coverage {result['overall_line_coverage']}%; wrote {out}")
    return 0 if result["pytest_exit_code"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
