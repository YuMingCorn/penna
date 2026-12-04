"""Skill 使用紀錄：每層一個 append-only 的 JSON Lines 檔，每次載入一行。

個人端 <home>/.agent/skill-usage.jsonl，專案端 <workdir>/.agent/skill-usage.jsonl。
只追加不改寫，兩個 penna 行程同時載入 Skill 也不會互相蓋掉。
"""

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


def usage_path(root: Path) -> Path:
    """root 是家目錄（個人端）或工作目錄（專案端）。"""
    return Path(root) / ".agent" / USAGE_FILE


def append_use(path: Path, name: str, via: str, ts: float | None = None) -> None:
    """追加一筆載入紀錄；寫入失敗一律吞掉，不能影響 Skill 載入。"""
    line = json.dumps({"name": name, "ts": time.time() if ts is None else ts, "via": via}, ensure_ascii=False)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except (OSError, ValueError):   # ValueError：名稱含無法編碼的字元（UnicodeEncodeError）
        pass


def read_totals(path: Path) -> dict[str, SkillUse]:
    """讀成每個 Skill 的 (次數, 最後使用時間)；讀不到檔或解析不了的行直接略過。

    ts 必須能轉成本地時間（排除 NaN、無限大、超出平台範圍的值），回傳的 last_used 才保證印得出來。
    """
    totals: dict[str, SkillUse] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return totals
    for line in text.splitlines():
        try:
            rec = json.loads(line)
            name, ts = rec["name"], float(rec["ts"])
            time.localtime(ts)
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            continue
        if not isinstance(name, str):
            continue
        use = totals.setdefault(name, SkillUse())
        use.count += 1
        use.last_used = max(use.last_used, ts)
    return totals
