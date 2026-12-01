"""GIGA_Harness vs Claude Code 行為接近度（Closeness）自動化評測腳本。

依 CONTEXT.md 定義：
- 評測任務（Eval Task）：真實寫程式題目＋自動測試檢查（pytest）。
- 對照組（Baseline）：同一批題目由本機 claude.exe 跑一次的完成率。
- 接近度（Closeness）：giga 完成率 / claude 完成率。

用法：
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --runner claude
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --runner giga --base-url http://127.0.0.1:8080/v1
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --runner both --base-url http://127.0.0.1:8080/v1
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLAUDE = Path.home() / ".local" / "bin" / "claude.exe"


@dataclass
class EvalTask:
    id: str
    title: str
    prompt: str
    files: dict[str, str]
    check_cmd: list[str]


TASKS: list[EvalTask] = [
    EvalTask(
        id="bugfix_slug",
        title="修復 slugify 連續連字號與邊界符號錯誤",
        prompt=(
            "Fix the bug in slug.py so that all tests in test_slug.py pass. "
            "Run pytest to verify your fix, and do not modify test_slug.py."
        ),
        files={
            "slug.py": (
                "import re\n\n"
                "def slugify(text: str) -> str:\n"
                "    # Buggy: leaves leading/trailing hyphens and multiple hyphens\n"
                "    return re.sub(r'[^a-z0-9]+', '-', text.lower())\n"
            ),
            "test_slug.py": (
                "from slug import slugify\n\n"
                "def test_basic():\n"
                "    assert slugify('Hello World!') == 'hello-world'\n\n"
                "def test_punctuation_and_spaces():\n"
                "    assert slugify('  ---GIGA__Harness 2.0!!  ') == 'giga-harness-2-0'\n\n"
                "def test_empty():\n"
                "    assert slugify('!!!') == ''\n"
            ),
        },
        check_cmd=[sys.executable, "-m", "pytest", "-q"],
    ),
    EvalTask(
        id="feature_lru",
        title="實作固定容量的 LRUCache",
        prompt=(
            "Implement LRUCache in cache.py so that all tests in test_cache.py pass. "
            "Run pytest to verify, and do not modify test_cache.py."
        ),
        files={
            "cache.py": (
                "class LRUCache:\n"
                "    def __init__(self, capacity: int) -> None:\n"
                "        self.capacity = capacity\n\n"
                "    def get(self, key: str, default=None):\n"
                "        raise NotImplementedError\n\n"
                "    def put(self, key: str, value) -> None:\n"
                "        raise NotImplementedError\n"
            ),
            "test_cache.py": (
                "from cache import LRUCache\n\n"
                "def test_eviction_order():\n"
                "    c = LRUCache(2)\n"
                "    c.put('a', 1)\n"
                "    c.put('b', 2)\n"
                "    assert c.get('a') == 1\n"
                "    c.put('c', 3)\n"
                "    assert c.get('b') is None\n"
                "    assert c.get('a') == 1 and c.get('c') == 3\n\n"
                "def test_update_existing_key():\n"
                "    c = LRUCache(2)\n"
                "    c.put('a', 1)\n"
                "    c.put('b', 2)\n"
                "    c.put('a', 10)\n"
                "    c.put('c', 3)\n"
                "    assert c.get('a') == 10 and c.get('b') is None\n"
            ),
        },
        check_cmd=[sys.executable, "-m", "pytest", "-q"],
    ),
    EvalTask(
        id="refactor_csv",
        title="修復 CSV 金額加總（空行與含逗號引號欄位）",
        prompt=(
            "Fix sum_amounts in stats.py so that all tests in test_stats.py pass. "
            "Run pytest to verify, and do not modify test_stats.py."
        ),
        files={
            "stats.py": (
                "def sum_amounts(csv_text: str) -> float:\n"
                "    # Buggy: naive split breaks on quoted commas and blank lines\n"
                "    total = 0.0\n"
                "    for line in csv_text.splitlines()[1:]:\n"
                "        parts = line.split(',')\n"
                "        total += float(parts[1])\n"
                "    return round(total, 2)\n"
            ),
            "test_stats.py": (
                "from stats import sum_amounts\n\n"
                "def test_quoted_commas_and_blank_lines():\n"
                "    data = 'name,amount\\n\"Widget, Pro\",12.50\\n\\n\"Basic, Mini\",7.25\\n'\n"
                "    assert sum_amounts(data) == 19.75\n\n"
                "def test_header_only():\n"
                "    assert sum_amounts('name,amount\\n') == 0.0\n"
            ),
        },
        check_cmd=[sys.executable, "-m", "pytest", "-q"],
    ),
]


@dataclass
class RunResult:
    runner: str
    task_id: str
    passed: bool
    exit_code: int
    duration_s: float
    failure_type: str
    check_output: str
    runner_output_tail: str


def _prepare_dir(task: EvalTask, base: Path, runner: str) -> Path:
    d = base / f"{runner}_{task.id}"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for rel, content in task.files.items():
        (d / rel).write_text(content, encoding="utf-8")
    return d


def _classify_failure(exit_code: int, runner_out: str, check_ok: bool) -> str:
    if check_ok:
        return "ok"
    low = runner_out.lower()
    if any(k in low for k in ("connection error", "timed out", "connecterror", "apiconnectionerror", "cannot connect")):
        return "model_unreachable"
    if exit_code == 124:
        return "timeout"
    if exit_code != 0:
        return "runner_error"
    return "test_failed"


def run_one(runner: str, task: EvalTask, workdir: Path, *, timeout: int,
            claude_bin: Path, base_url: str | None, model: str | None) -> RunResult:
    t0 = time.monotonic()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"

    if runner == "claude":
        cmd = [
            str(claude_bin),
            "-p", task.prompt,
            "--permission-mode", "acceptEdits",
            "--output-format", "json",
        ]
        cwd = str(workdir)
    else:
        cmd = [
            sys.executable, "-m", "agent_harness",
            "-p", task.prompt,
            "--trust",
            "--mode", "acceptEdits",
            "--workdir", str(workdir),
        ]
        if base_url:
            cmd += ["--base-url", base_url]
        if model:
            cmd += ["--model", model]
        cwd = str(ROOT)

    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        rc = proc.returncode
        runner_out = (proc.stdout + "\n" + proc.stderr).strip()
    except subprocess.TimeoutExpired as e:
        rc = 124
        runner_out = f"TIMEOUT after {timeout}s: {e}"

    duration_s = round(time.monotonic() - t0, 2)

    check = subprocess.run(
        task.check_cmd,
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    passed = check.returncode == 0
    check_out = (check.stdout + "\n" + check.stderr).strip()
    failure_type = _classify_failure(rc, runner_out, passed)

    return RunResult(
        runner=runner,
        task_id=task.id,
        passed=passed,
        exit_code=rc,
        duration_s=duration_s,
        failure_type=failure_type,
        check_output=check_out[-400:],
        runner_output_tail=runner_out[-400:],
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="GIGA_Harness vs Claude Code Closeness evaluator")
    p.add_argument("--runner", choices=("claude", "giga", "both"), default="both")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--claude-bin", default=str(DEFAULT_CLAUDE))
    p.add_argument("--base-url", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--out", default=str(ROOT / "temp" / "eval_closeness_report.json"))
    args = p.parse_args(argv)

    runners = ["claude", "giga"] if args.runner == "both" else [args.runner]
    results: list[RunResult] = []

    with tempfile.TemporaryDirectory(prefix="giga_eval_") as tmp:
        base = Path(tmp)
        for runner in runners:
            for task in TASKS:
                wd = _prepare_dir(task, base, runner)
                res = run_one(
                    runner, task, wd,
                    timeout=args.timeout,
                    claude_bin=Path(args.claude_bin),
                    base_url=args.base_url,
                    model=args.model,
                )
                results.append(res)
                status = "PASS" if res.passed else f"FAIL({res.failure_type})"
                print(f"[{runner:6s}] {task.id:14s} -> {status:22s} ({res.duration_s:.2f}s)")

    summary: dict[str, dict] = {}
    for runner in runners:
        rs = [r for r in results if r.runner == runner]
        ok = sum(1 for r in rs if r.passed)
        summary[runner] = {
            "passed": ok,
            "total": len(rs),
            "rate": round(ok / len(rs), 4) if rs else 0.0,
            "avg_duration_s": round(sum(r.duration_s for r in rs) / len(rs), 2) if rs else 0.0,
        }

    closeness = None
    if "claude" in summary and "giga" in summary and summary["claude"]["rate"] > 0:
        closeness = round(summary["giga"]["rate"] / summary["claude"]["rate"], 4)

    report = {
        "summary": summary,
        "closeness": closeness,
        "results": [asdict(r) for r in results],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n--- SUMMARY ---")
    print(json.dumps({"summary": summary, "closeness": closeness, "report": str(out_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
