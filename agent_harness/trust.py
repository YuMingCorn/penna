"""工作區資料夾信任閘門（仿 Claude Code / Antigravity）。

安全邊界：在載入專案的 `.env`、`.agent/settings*.json`（含 shell hooks 與端點設定）
與專案說明檔／Skill 之前執行。狀態保存在專案內部的 `<workdir>/.agent/trust.json`
（`.agent/` 已在 `.gitignore`），以本機正規化後的絕對路徑比對，避免複製下來的 repo
夾帶假設定檔就自動通過信任。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

TRUST_SCHEMA_VERSION = 1


def normalize_dir(path: Path | str) -> str:
    """回傳穩定的正規化絕對路徑（Windows 忽略大小寫並統一用正斜線）。"""
    resolved = str(Path(path).expanduser().resolve())
    return os.path.normcase(resolved).replace("\\", "/")


def trust_file_path(workdir: Path | str) -> Path:
    """專案內部的信任狀態檔：`<workdir>/.agent/trust.json`。"""
    return Path(workdir).expanduser().resolve() / ".agent" / "trust.json"


@dataclass
class WorkspaceRiskSummary:
    """唯讀靜態掃描結果（不執行任何 hook 或程式碼），用來在信任詢問時提示使用者。"""
    workdir: Path
    has_project_env: bool = False
    project_settings_files: list[Path] = field(default_factory=list)
    hook_count: int = 0
    has_model_override: bool = False
    instruction_files: list[Path] = field(default_factory=list)
    skill_count: int = 0

    def bullets(self) -> list[str]:
        items: list[str] = []
        if self.hook_count:
            items.append(f"專案設定檔定義了 {self.hook_count} 個 shell hook（開啟後可能自動執行指令）")
        if self.has_model_override:
            items.append("專案設定檔覆蓋了模型端點（IP / URL / API key）")
        if self.has_project_env:
            items.append("專案根目錄含有 .env 設定檔")
        if self.project_settings_files and not self.hook_count and not self.has_model_override:
            items.append(f"專案含有 {len(self.project_settings_files)} 個設定檔（settings.json）")
        if self.instruction_files:
            names = "、".join(p.name for p in self.instruction_files)
            items.append(f"專案說明檔：{names}")
        if self.skill_count:
            items.append(f"專案 Skill：{self.skill_count} 個")
        return items


def _count_hooks(hooks_obj: object) -> int:
    if not isinstance(hooks_obj, dict):
        return 0
    total = 0
    for entries in hooks_obj.values():
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                    total += len(entry["hooks"])
                else:
                    total += 1
    return total


def _has_model_override(data: dict) -> bool:
    for k in ("base_url", "baseUrl", "url", "ip", "host", "api_key", "apiKey"):
        if data.get(k):
            return True
    block = data.get("model")
    if isinstance(block, dict):
        for k in ("base_url", "baseUrl", "url", "ip", "host", "api_key", "apiKey"):
            if block.get(k):
                return True
    return False


def scan_workspace_risks(workdir: Path | str) -> WorkspaceRiskSummary:
    """純唯讀掃描目標資料夾中會影響執行期行為的專案檔案。"""
    root = Path(workdir).expanduser().resolve()
    summary = WorkspaceRiskSummary(workdir=root)
    summary.has_project_env = (root / ".env").is_file()

    for rel in (".claude/settings.json", ".agent/settings.json",
                ".claude/settings.local.json", ".agent/settings.local.json"):
        p = root / rel
        if not p.is_file():
            continue
        summary.project_settings_files.append(p)
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            summary.hook_count += _count_hooks(data.get("hooks"))
            if _has_model_override(data):
                summary.has_model_override = True

    for rel in ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md", "agent.md"):
        p = root / rel
        if p.is_file():
            summary.instruction_files.append(p)

    for rel in (".claude/skills", ".agent/skills"):
        d = root / rel
        if d.is_dir():
            summary.skill_count += sum(1 for p in d.glob("*/SKILL.md") if p.is_file())

    return summary


class TrustStore:
    """讀取與原子寫入 `<workdir>/.agent/trust.json`。"""

    def __init__(self, path: Path, trusted: list[str] | None = None) -> None:
        self.path = path
        self._trusted: list[str] = list(trusted or [])

    @classmethod
    def for_workdir(cls, workdir: Path | str, path: Path | None = None) -> "TrustStore":
        target = path or trust_file_path(workdir)
        trusted: list[str] = []
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict) and isinstance(data.get("trusted"), list):
                    trusted = [str(x) for x in data["trusted"] if isinstance(x, str) and x.strip()]
            except (OSError, json.JSONDecodeError):
                trusted = []
        return cls(target, trusted)

    def is_trusted(self, workdir: Path | str) -> bool:
        return normalize_dir(workdir) in self._trusted

    def list_trusted(self) -> list[str]:
        return list(self._trusted)

    def _save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            payload = {"version": TRUST_SCHEMA_VERSION, "trusted": self._trusted}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.path)
            return True
        except OSError:
            return False

    def trust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        if norm not in self._trusted:
            self._trusted.append(norm)
        return self._save()

    def untrust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        if norm not in self._trusted:
            return True
        self._trusted = [x for x in self._trusted if x != norm]
        return self._save()
