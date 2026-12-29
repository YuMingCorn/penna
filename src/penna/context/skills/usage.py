"""Append-only JSONL tracking and aggregation of skill usage counts."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

USAGE_FILE = "skill-usage.jsonl"


@dataclass
class SkillUse:
    count: int = 0
    last_used: float = 0.0


def usage_path(penna_dir: Path) -> Path:
    return Path(penna_dir) / USAGE_FILE


def append_use(path: Path, name: str, via: str, ts: float | None = None) -> None:
    line = json.dumps({"name": name, "ts": time.time() if ts is None else ts, "via": via}, ensure_ascii=False) + "\n"
    try:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except (OSError, ValueError):
        pass


def _has_local_time(ts: float) -> bool:
    try:
        time.localtime(ts)
    except (ValueError, OverflowError, OSError):
        return False
    return True


def read_totals(path: Path) -> dict[str, SkillUse]:
    totals: dict[str, SkillUse] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return totals
    for line in text.split("\n"):
        try:
            rec = json.loads(line)
            name, ts = rec["name"], float(rec["ts"])
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
        if not isinstance(name, str) or not _has_local_time(ts):
            continue
        use = totals.setdefault(name, SkillUse())
        use.count += 1
        use.last_used = max(use.last_used, ts)
    return totals
