"""讀取 settings.json。

讀取（低→高優先）：~/.claude、~/.agent、<工作目錄>/.claude、<工作目錄>/.agent 的 settings.json，
再來是兩個專案目錄的 settings.local.json。權限規則清單合併，defaultMode 取最後一個。
我們自己產生的狀態只寫到 .agent/，不碰 .claude/。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


def settings_files(workdir: Path, home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    return [home / ".claude/settings.json", home / ".agent/settings.json",
            workdir / ".claude/settings.json", workdir / ".agent/settings.json",
            workdir / ".claude/settings.local.json", workdir / ".agent/settings.local.json"]


@dataclass
class Settings:
    allow: list[str] = field(default_factory=list)
    ask: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    default_mode: str | None = None
    sources: list[Path] = field(default_factory=list)
    raw: list[dict] = field(default_factory=list)
    hooks: list[tuple[str, dict]] = field(default_factory=list)  # [(來源路徑, "hooks" 物件)]，依讀取順序
    errors: list[str] = field(default_factory=list)


def load_settings(workdir: Path, home: Path | None = None) -> Settings:
    s = Settings()
    for path in settings_files(Path(workdir), home):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))  # PowerShell 5.1 的 Out-File 會寫 BOM
        except (OSError, json.JSONDecodeError) as e:
            s.errors.append(f"{path}: {e}")
            continue
        s.sources.append(path)
        s.raw.append(data)
        perms = data.get("permissions") or {}
        for key in ("allow", "ask", "deny"):
            getattr(s, key).extend(str(r) for r in perms.get(key) or [])
        if perms.get("defaultMode"):
            s.default_mode = str(perms["defaultMode"])
        if data.get("hooks"):
            s.hooks.append((str(path), data["hooks"]))
    return s


def local_settings_path(workdir: Path) -> Path:
    """giga 自己寫入的專案層設定（「一律允許」的規則）。"""
    return Path(workdir) / ".agent" / "settings.local.json"


def add_local_allow(path: Path, rules: list[str]) -> bool:
    """把規則加進 settings.local.json 的 permissions.allow（去重）。檔案壞掉時不覆寫，回傳 False。"""
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
    perms = data.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    added = [r for r in rules if r not in allow]
    if not added:
        return True
    allow.extend(added)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return True
