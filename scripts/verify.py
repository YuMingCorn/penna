"""Run penna's tests: the fast loop while you change code, the full gate before you land.

    python scripts/verify.py              fast: penna-lint, then only the tests your change affects (pytest-testmon),
                                          plus tests/terminal when uncommitted changes touch src/penna/cli/
    python scripts/verify.py --terminal   fast, and always run tests/terminal
    python scripts/verify.py --full       full gate: penna-lint, every test in parallel, then verify-penna selftest
                                          and post-deploy. Land only after this passes.

Exit code 0 when every step passed, 1 otherwise.

Why tests/terminal is separate: those tests start penna in a subprocess, so testmon never sees the
src/penna/cli/ code they run and does not select them for a cli change.
Why --dist worksteal: the default scheduling stacks the slow tests on one worker (measured 50 s vs 31 s).
Why penna-lint runs here and not only as a test: testmon reruns a test only when the code that test imports changes,
and the lint test reads src/penna as data, so a change under src/penna would never reselect it.
Why -rfE: a parallel run prints only a summary line; -rfE names the failing tests.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKERS = min(12, os.cpu_count() or 1)


def _pytest() -> list[str]:
    if shutil.which("uv"):
        return ["uv", "run", "--extra", "test", "pytest", "-q", "-p", "no:cacheprovider"]
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def _parallel() -> list[str]:
    return ["-n", str(WORKERS), "--dist", "worksteal"] if WORKERS > 1 else []


def _bash() -> str | None:
    """Git's bash on Windows (System32\\bash.exe is WSL and does not see this checkout), else bash on PATH."""
    if sys.platform == "win32" and (git := shutil.which("git")):
        for cand in (Path(git).parents[1] / "bin" / "bash.exe", Path(git).parents[1] / "usr" / "bin" / "bash.exe"):
            if cand.is_file():
                return str(cand)
    return shutil.which("bash")


def _changed_paths() -> list[str]:
    """Uncommitted (staged or not) and untracked paths, relative to the repository root."""
    out: list[str] = []
    for args in (["diff", "--name-only", "HEAD"], ["ls-files", "--others", "--exclude-standard"]):
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        out += r.stdout.splitlines() if r.returncode == 0 else []
    return out


def _run(label: str, cmd: list[str]) -> bool:
    print(f"\n=== {label}: {' '.join(cmd)}", flush=True)
    env = {**os.environ, "PYTHONUTF8": "1"}
    ok = subprocess.run(cmd, cwd=ROOT, env=env).returncode == 0
    print(f"=== {label}: {'OK' if ok else 'FAILED'}", flush=True)
    return ok


def _lint() -> bool:
    return _run("penna-lint", [sys.executable, "scripts/penna_lint.py"])


def fast(always_terminal: bool) -> bool:
    ok = _lint()
    cmd = [*_pytest(), "--testmon"]
    if not (ROOT / ".testmondata").exists():
        cmd += _parallel()  # first run in a fresh checkout selects every test
    ok = _run("affected tests (testmon)", cmd) and ok
    cli = [p for p in _changed_paths() if p.startswith("src/penna/cli/")]
    if always_terminal or cli:
        why = "--terminal" if always_terminal else f"{len(cli)} changed file(s) under src/penna/cli/"
        print(f"\ntests/terminal runs because of {why}.")
        ok = _run("real-terminal tests", [*_pytest(), "tests/terminal"]) and ok
    else:
        print("\ntests/terminal skipped: no uncommitted change under src/penna/cli/ (pass --terminal to force).")
    return ok


def full() -> bool:
    ok = _lint()
    ok = _run("full test suite", [*_pytest(), *_parallel(), "-rfE", "--durations=15"]) and ok
    bash = _bash()
    if bash is None:
        print("=== verify-penna: FAILED (no bash found to run verify-penna/run_all.sh)")
        return False
    for mode in ("--selftest", "--post-deploy"):
        ok = _run(f"verify-penna {mode}", [bash, "verify-penna/run_all.sh", mode]) and ok
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="full gate before landing")
    ap.add_argument("--terminal", action="store_true", help="fast mode: always run tests/terminal")
    a = ap.parse_args(argv)
    ok = full() if a.full else fast(a.terminal)
    print(f"\nverify: {'PASSED' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
