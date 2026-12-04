"""Bump penna's version and record the change in CHANGELOG.md, or check that a commit did so.

The version lives only in src/penna/__init__.py. Every commit that changes src/penna/ bumps it.

    python scripts/bump_version.py "說明這次改了什麼"           # 0.0.N -> 0.0.N+1
    python scripts/bump_version.py --minor "里程碑說明"         # 0.N.x -> 0.N+1.0
    python scripts/bump_version.py --check-staged               # pre-commit hook: refuse an unbumped code commit

Enable the hook once per clone:  git config core.hooksPath .githooks
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

INIT = Path("src/penna/__init__.py")
CHANGELOG = Path("CHANGELOG.md")
VERSION_RE = re.compile(r'^__version__ = "(\d+)\.(\d+)\.(\d+)"$', re.M)
HEADING_RE = re.compile(r"^## (\d+\.\d+\.\d+)\s*$", re.M)


def read_version(text: str) -> tuple[int, int, int]:
    m = VERSION_RE.search(text)
    if m is None:
        raise SystemExit(f"{INIT}: no line like __version__ = \"X.Y.Z\"")
    return int(m[1]), int(m[2]), int(m[3])


def fmt(v: tuple[int, int, int]) -> str:
    return ".".join(map(str, v))


def _read(path: Path) -> tuple[str, str]:
    raw = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), nl


def _write(path: Path, text: str, nl: str) -> None:
    path.write_bytes(text.replace("\n", nl).encode("utf-8"))


def bump(root: Path, message: str, minor: bool) -> str:
    init_text, init_nl = _read(root / INIT)
    major, mid, patch = read_version(init_text)
    new = (major, mid + 1, 0) if minor else (major, mid, patch + 1)
    _write(root / INIT, VERSION_RE.sub(f'__version__ = "{fmt(new)}"', init_text, count=1), init_nl)

    log, log_nl = _read(root / CHANGELOG)
    first = HEADING_RE.search(log)
    at = first.start() if first else len(log)
    entry = f"## {fmt(new)}\n\n- {message.strip()}\n\n"
    _write(root / CHANGELOG, log[:at] + entry + log[at:], log_nl)
    return fmt(new)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8")


def check_staged(root: Path) -> int:
    staged = _git(root, "diff", "--cached", "--name-only", "-z").stdout.split("\0")   # -z: 中文或空白路徑不加引號
    if not any(name.startswith("src/penna/") for name in staged):
        return 0
    head = _git(root, "show", f"HEAD:{INIT.as_posix()}")
    if head.returncode != 0:          # first commit of the file: nothing to compare against
        return 0
    old = read_version(head.stdout)
    new = read_version(_git(root, "show", f":{INIT.as_posix()}").stdout)
    if new > old:
        return 0
    print(f"這個 commit 改了 src/penna/，但版本仍是 {fmt(new)}。\n"
          f"先執行：python scripts/bump_version.py \"說明這次改了什麼\"，再 git add 後重新 commit。",
          file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # 和 penna 的 CLI 一樣輸出 UTF-8；不然接到管線時是 cp950
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("message", nargs="?", help="CHANGELOG 裡這個版本的說明")
    p.add_argument("--minor", action="store_true", help="升中間那一位（里程碑），最後一位歸零")
    p.add_argument("--check-staged", action="store_true", help="pre-commit hook 用：改了 src/penna/ 卻沒升版就失敗")
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.check_staged:
        return check_staged(args.root)
    if not args.message:
        p.error("需要一段說明，例如：python scripts/bump_version.py \"修正 X\"")
    print(bump(args.root, args.message, args.minor))
    return 0


if __name__ == "__main__":
    sys.exit(main())
