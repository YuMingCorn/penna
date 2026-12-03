"""列出 Markdown 報告裡每個 `path:line` 引用對應的原始碼行，方便核對行號沒有過期。

用法：uv run python .claude/tools/check_citations.py <報告.md>
路徑先找 repo 根目錄，再找 agent_harness/ 底下。只寫 `:123` 的接續引用沿用同一個反引號裡前一個檔案。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CITE = re.compile(r"([\w./-]+\.(?:py|yml|toml|example|md))?:(\d+)(?:-(\d+))?")


def resolve(rel: str) -> Path | None:
    for base in (ROOT, ROOT / "agent_harness"):
        p = base / rel
        if p.is_file():
            return p
    if "/" not in rel:   # 只寫檔名：整個 repo 裡唯一的同名檔才算
        hits = [h for h in ROOT.rglob(rel) if ".venv" not in h.parts and "__pycache__" not in h.parts]
        if len(hits) == 1:
            return hits[0]
    return None


def main(report: str) -> int:
    text = Path(report).read_text(encoding="utf-8")
    missing = 0
    for span in re.findall(r"`([^`]+)`", text):
        current = None
        for m in CITE.finditer(span):
            rel, a, b = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
            if rel:
                current = resolve(rel)
                if current is None:
                    print(f"?? 找不到檔案：{rel}")
                    missing += 1
                    continue
            if current is None:
                continue
            lines = current.read_text(encoding="utf-8", errors="replace").splitlines()
            if b > len(lines):
                print(f"!! {current.relative_to(ROOT)}:{a} 超過檔案長度 {len(lines)}")
                missing += 1
                continue
            first = lines[a - 1].strip()[:110]
            print(f"{current.relative_to(ROOT)}:{a}{'-' + str(b) if b != a else ''}  |  {first}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
