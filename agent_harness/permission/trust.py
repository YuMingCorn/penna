"""工作區資料夾信任閘門（仿 Claude Code / Antigravity）。

安全邊界：在載入專案的 `.env`、`.agent/settings*.json`（含 shell hooks 與端點設定）
與專案說明檔／Skill 之前執行。信任清單放在使用者層：`<user_config_dir>/trust.json`
（預設 `~/.giga/trust.json`，`GIGA_HOME` 可改位置），以本機正規化後的絕對路徑為鍵。
清單不放在專案資料夾裡，所以複製下來的 repo 無法夾帶自己的信任檔讓自己通過；
專案內的 `.agent/trust.json` 完全不讀。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..context.config import user_config_dir

TRUST_SCHEMA_VERSION = 1
TRUST_FILE_NAME = "trust.json"


def normalize_dir(path: Path | str) -> str:
    """回傳穩定的正規化絕對路徑（Windows 忽略大小寫並統一用正斜線）。"""
    resolved = str(Path(path).expanduser().resolve())
    return os.path.normcase(resolved).replace("\\", "/")


def trust_store_path() -> Path:
    """使用者層的信任清單：`<user_config_dir>/trust.json`。每次呼叫才解析，GIGA_HOME 改了就跟著改。"""
    return user_config_dir() / TRUST_FILE_NAME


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

    for rel in (".agent/settings.json", ".agent/settings.local.json"):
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

    for rel in (".agent/AGENTS.md", "AGENTS.md", "agent.md"):
        p = root / rel
        if p.is_file():
            summary.instruction_files.append(p)

    skills_dir = root / ".agent/skills"
    if skills_dir.is_dir():
        summary.skill_count += sum(1 for p in skills_dir.glob("*/SKILL.md") if p.is_file())

    return summary


class TrustStore:
    """讀取與原子寫入使用者層的 `trust.json`（所有專案、所有 giga 行程共用）。"""

    def __init__(self, path: Path, trusted: list[str] | None = None) -> None:
        self.path = path
        self._trusted: list[str] = list(trusted or [])

    @classmethod
    def load(cls, path: Path | None = None) -> "TrustStore":
        store = cls(path or trust_store_path())
        store._trusted = store._read()
        return store

    def _read(self) -> list[str]:
        """檔案裡的清單；不存在、讀不懂或格式不對就是空清單（什麼都沒信任）。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict) or not isinstance(data.get("trusted"), list):
            return []
        return [x for x in data["trusted"] if isinstance(x, str) and x.strip()]

    def is_trusted(self, workdir: Path | str) -> bool:
        return normalize_dir(workdir) in self._trusted

    def _write(self, trusted: list[str]) -> bool:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")   # 行程各用自己的暫存檔，不互相蓋掉
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": TRUST_SCHEMA_VERSION, "trusted": trusted}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            tmp.unlink(missing_ok=True)
            return False

    def _update(self, change) -> bool:
        """寫入前重讀檔案：另一個行程剛信任的資料夾不會被這次寫入蓋掉。"""
        fresh = change(self._read())
        self._trusted = fresh
        return self._write(fresh)

    def trust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        return self._update(lambda cur: cur if norm in cur else [*cur, norm])

    def untrust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        return self._update(lambda cur: [x for x in cur if x != norm])
