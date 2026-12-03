#!/usr/bin/env python3
"""Select high-risk source files and cut them into small, line-numbered slices that a small model can audit.

A small model cannot hold a whole file of this project in mind (agent_harness/runtime/loop.py alone is over
900 lines). This script scores every Python file of the package by the risk patterns below, keeps the files above
--min-score, and cuts each into slices of --slice lines (default 180, allowed 150-200) with --overlap lines
(default 30) shared between neighbours. Every slice line keeps its real file line number ("  290| ..."), so a
finding can cite file:line and the grounding gate in run_small_llm_audit.py can check the quote.

Output: one JSON object (default verify-harness/out/slices.json):
  {"root", "files": [{"path", "score", "hits": {pattern: count}, "lines"}],
   "slices": [{"id", "path", "start", "end", "score", "hits", "text"}]}
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

# Each pattern: (name, regex, weight). Weights favour state, concurrency and I/O over plain logic.
PATTERNS: list[tuple[str, re.Pattern, int]] = [(n, re.compile(rx), w) for n, rx, w in [
    ("async", r"\basync def\b|\bawait\b", 1),
    ("task_spawn", r"ensure_future|create_task|asyncio\.gather|asyncio\.wait\b|run_in_executor|threading\.Thread", 3),
    ("future", r"create_future|set_result|set_exception|\.cancel\(\)", 3),
    ("lock", r"asyncio\.(Lock|Semaphore|Event|Condition)|threading\.(Lock|RLock|Event)|msvcrt\.locking|fcntl\.flock", 3),
    ("atomic_file", r"os\.replace|\.replace\(self\.path|\.replace\(path|O_EXCL|\"xb\"|'xb'|\.with_suffix\(\"\.json\.tmp\"\)", 3),
    ("file_write", r"write_text|write_bytes|open\([^)]*[\"'][wa]b?[\"']", 2),
    ("subprocess", r"subprocess\.|create_subprocess_exec|create_subprocess_shell|Popen", 2),
    ("http", r"httpx|urllib\.request|aiohttp|start_server|StreamReader|StreamWriter", 2),
    ("retry", r"retry|retries|backoff|Retry-After|attempt", 2),
    ("state", r"\bstatus\b|\bstate\b|TRANSITIONS|STATUSES|stop_reason|\.done\(\)|running", 1),
    ("permission", r"verdict|\"deny\"|\"ask\"|\"allow\"|remember|hard_deny|protected", 2),
    ("auth", r"token|compare_digest|hmac|secret|api_key", 2),
    ("swallow", r"except [A-Za-z(), ]*:\s*\n\s*(pass|return\b|continue\b)|except Exception", 3),
    ("timeout", r"timeout|wait_for|TimeoutError|TimeoutExpired", 1),
]]
SKIP_DIRS = {"tests", "__pycache__", ".venv", "node_modules"}


def score_file(text: str) -> tuple[int, dict[str, int]]:
    hits: dict[str, int] = {}
    total = 0
    for name, rx, weight in PATTERNS:
        n = len(rx.findall(text))
        if n:
            hits[name] = n
            total += weight * min(n, 20)     # cap so one noisy pattern cannot dominate
    return total, hits


def slice_lines(lines: list[str], size: int, overlap: int) -> list[tuple[int, int]]:
    """1-based inclusive (start, end) ranges covering every line; neighbours share `overlap` lines."""
    if not lines:
        return []
    out, start, step = [], 1, size - overlap
    while True:
        end = min(start + size - 1, len(lines))
        out.append((start, end))
        if end == len(lines):
            return out
        start += step


def numbered(lines: list[str], start: int, end: int) -> str:
    width = len(str(end))
    return "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(start, end + 1))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(REPO / "agent_harness"), help="package folder to scan")
    ap.add_argument("--slice", type=int, default=180, help="lines per slice (150-200)")
    ap.add_argument("--overlap", type=int, default=30, help="lines shared by neighbouring slices")
    ap.add_argument("--min-score", type=int, default=40, help="keep files with at least this risk score")
    ap.add_argument("--top", type=int, default=0, help="keep at most N highest-scoring files (0 = all above min)")
    ap.add_argument("--include", action="append", default=[], help="always keep this file (path relative to --root)")
    ap.add_argument("--out", default=str(HERE.parent / "out" / "slices.json"))
    args = ap.parse_args(argv)
    if not 150 <= args.slice <= 200:
        ap.error("--slice must be between 150 and 200")
    if not 0 < args.overlap < args.slice:
        ap.error("--overlap must be between 1 and --slice - 1")
    root = Path(args.root).resolve()
    files = []
    for p in sorted(root.rglob("*.py")):
        if SKIP_DIRS & set(p.relative_to(root).parts):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        score, hits = score_file(text)
        rel = p.relative_to(root).as_posix()
        files.append({"path": rel, "score": score, "hits": hits, "lines": len(text.splitlines()), "_text": text})
    files.sort(key=lambda f: -f["score"])
    keep = [f for f in files if f["score"] >= args.min_score or f["path"] in args.include]
    if args.top:
        keep = keep[:args.top] + [f for f in keep[args.top:] if f["path"] in args.include]
    slices = []
    for f in keep:
        lines = f["_text"].splitlines()
        for start, end in slice_lines(lines, args.slice, args.overlap):
            chunk = "\n".join(lines[start - 1:end])
            s_score, s_hits = score_file(chunk)
            slices.append({"id": f"{f['path']}:{start}-{end}", "path": f["path"], "start": start, "end": end,
                           "score": s_score, "hits": s_hits, "text": numbered(lines, start, end)})
    out = {"root": str(root), "slice": args.slice, "overlap": args.overlap, "min_score": args.min_score,
           "files": [{k: v for k, v in f.items() if k != "_text"} for f in keep],
           "skipped_files": [f["path"] for f in files if f not in keep],
           "slices": slices}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"scanned {len(files)} files under {root}; kept {len(keep)} (score >= {args.min_score}); "
          f"{len(slices)} slices of <= {args.slice} lines, overlap {args.overlap} -> {args.out}")
    for f in keep[:15]:
        print(f"  {f['score']:>4}  {f['path']} ({f['lines']} lines)")
    if len(keep) > 15:
        print(f"  ... {len(keep) - 15} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
