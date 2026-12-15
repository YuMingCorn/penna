from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ..context.config import penna_home, project_dir, user_config_dir, user_env_path
from ..context.settings import RiskItem, clean_detail, load_settings
from ..utils.file_lock import file_lock
from ..utils.temp_files import sibling_temp

TRUST_SCHEMA_VERSION = 1
TRUST_FILE_NAME = "trust.json"
TRUST_LOCK_SECONDS = 10
MODEL_ENDPOINT_ENV_KEYS = (
    "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER",
    "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "CODEX_API_KEY",
    "AGENT_EXTRA_BODY", "AGENT_MODE", "AGENT_TRACE_DIR",
)
HTTPX_TRUST_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
ENDPOINT_ENV_KEYS = (*MODEL_ENDPOINT_ENV_KEYS, *HTTPX_TRUST_ENV_KEYS)
RISK_LABELS = {"hook": "會自動執行的 hook 或檢查指令", "mcp": "會啟動的 MCP 伺服器", "endpoint": "改掉模型端點的設定",
               "permission": "讓 penna 不經詢問就動手的 allow 規則，或 bypassPermissions、auto、acceptEdits 權限模式",
               "agent": "專案的具名 agent 定義（自訂系統提示、工具與權限模式）",
               "skill": "專案的 Skill 定義（可注入工作流程指示與腳本）",
               "plugins": "專案的 Plugin 擴充套件（可注入 Skill、Agent、Hook 與 MCP）",
               "constants": "專案的內部常數覆寫（constants）"}


class Trust(str, Enum):
    OPEN = "open"
    REMEMBERED = "trusted"
    SESSION = "session"
    RESTRICTED = "restricted"


def normalize_dir(path: Path | str) -> str:
    resolved = str(Path(path).expanduser().resolve())
    return os.path.normcase(resolved).replace("\\", "/")


def trust_store_path() -> Path:
    return user_config_dir() / TRUST_FILE_NAME


@dataclass(frozen=True)
class WorkspaceRiskSummary:
    workdir: Path
    items: tuple[RiskItem, ...] = ()

    @property
    def has_risks(self) -> bool:
        return bool(self.items)

    def bullets(self) -> list[str]:
        return [f"{RISK_LABELS[i.kind]}：{i.detail}（{self._where(i.source)}）" for i in self.items]

    def _where(self, source: str) -> str:
        try:
            return Path(source).relative_to(self.workdir).as_posix()
        except ValueError:
            return source


@dataclass(frozen=True)
class TrustDecision:
    trust: Trust
    risks: WorkspaceRiskSummary

    @property
    def restricted(self) -> bool:
        return self.trust is Trust.RESTRICTED


def _resolved_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def project_env_file(cwd: Path | str | None = None) -> Path | None:
    start = Path(cwd if cwd is not None else Path.cwd()).resolve()
    for folder in (start, *start.parents):
        candidate = folder / ".env"
        if candidate.is_file():
            return None if _resolved_key(candidate) == _resolved_key(user_env_path()) else candidate
    return None


def _env_endpoint_items(env_file: Path) -> list[RiskItem]:
    try:
        from dotenv import dotenv_values
        values = dotenv_values(env_file)
    except (ImportError, OSError, UnicodeDecodeError):
        return []
    items = []
    for name, raw in values.items():
        value = str(raw or "").strip()
        if value and name.upper() in ENDPOINT_ENV_KEYS:
            shown = f"{name}（值不顯示）" if "KEY" in name.upper() else f"{name}={value}"
            items.append(RiskItem("endpoint", clean_detail(shown), str(env_file)))
    return items


def scan_workspace_risks(workdir: Path | str, *, home: Path | None = None,
                         cwd: Path | str | None = None) -> WorkspaceRiskSummary:
    root = Path(workdir).expanduser().resolve()
    items = list(load_settings(root, home=home, restrict_project=True).skipped)
    if env_file := project_env_file(cwd):
        items.extend(_env_endpoint_items(env_file))
    items.extend(_agent_def_items(root, home))
    items.extend(_skill_items(root, home))
    items.extend(_plugin_items(root, home))
    return WorkspaceRiskSummary(root, tuple(items))


def _plugin_items(root: Path, home: Path | None) -> list[RiskItem]:
    """專案的 .penna/plugins/ 包含可注入的 skill、agent、hooks 或 MCP，必須經過工作區信任閘門。"""
    proj_plugins = project_dir(root) / "plugins"
    if not proj_plugins.is_dir():
        return []
    try:
        if _resolved_key(proj_plugins) == _resolved_key(penna_home(home) / "plugins"):
            return []
    except OSError:
        pass
    items: list[RiskItem] = []
    try:
        entries = sorted(p for p in proj_plugins.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []
    for pack_dir in entries:
        items.append(RiskItem("plugins", clean_detail(pack_dir.name), str(pack_dir)))
    return items


def _skill_items(root: Path, home: Path | None) -> list[RiskItem]:
    """專案的 .penna/.agents/.claude/.gemini/skills/*/SKILL.md 會在未信任前注入指示，必須先經過工作區信任閘門。"""
    from ..context.project import EXTERNAL_SKILL_FAMILIES, skill_files, user_home

    personal_home = Path(home) if home is not None else user_home()
    personal_roots: set[str] = set()
    try:
        personal_roots.add(_resolved_key(penna_home(home) / "skills"))
    except OSError:
        pass
    if personal_home is not None:
        for dotdir, _, _ in EXTERNAL_SKILL_FAMILIES:
            try:
                personal_roots.add(_resolved_key(personal_home / dotdir / "skills"))
            except OSError:
                pass
    candidate_dirs = [project_dir(root) / "skills", *(root / dotdir / "skills" for dotdir, _, _ in EXTERNAL_SKILL_FAMILIES)]
    items: list[RiskItem] = []
    seen: set[str] = set()
    for folder in candidate_dirs:
        try:
            key = _resolved_key(folder)
        except OSError:
            continue
        if key in personal_roots or key in seen:
            continue
        seen.add(key)
        names = [md.parent.name for md in skill_files(folder)]
        if names:
            items.append(RiskItem("skill", clean_detail(f"{len(names)} 個：{', '.join(names[:5])}{' …' if len(names) > 5 else ''}"),
                                  str(folder)))
    return items


def _agent_def_items(root: Path, home: Path | None) -> list[RiskItem]:
    """專案的 .penna/agents/*.md 會改子 agent 的系統提示與權限，跟 hook 一樣要先信任。家目錄本身就是使用者層，不算。"""
    folder = project_dir(root) / "agents"
    try:
        if folder.resolve() == (penna_home(home) / "agents").resolve():
            return []
        names = sorted(f.stem for f in folder.glob("*.md") if f.is_file())
    except OSError:
        return []
    if not names:
        return []
    return [RiskItem("agent", clean_detail(f"{len(names)} 個：{', '.join(names[:5])}{' …' if len(names) > 5 else ''}"),
                     str(folder))]


@contextmanager
def without_project_dotenv():
    try:
        import dotenv
    except ImportError:
        yield
        return
    real = dotenv.find_dotenv
    dotenv.find_dotenv = lambda *args, **kwargs: ""
    try:
        yield
    finally:
        dotenv.find_dotenv = real


class TrustStore:
    def __init__(self, path: Path, trusted: list[str] | None = None) -> None:
        self.path = path
        self._trusted: list[str] = list(trusted or [])

    @classmethod
    def load(cls, path: Path | None = None) -> "TrustStore":
        store = cls(path or trust_store_path())
        store._trusted = store._read_or_empty()
        return store

    def _read_or_empty(self) -> list[str]:
        try:
            return self._read()
        except OSError:
            return []

    def _read(self) -> list[str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, ValueError):
            return []
        if not isinstance(data, dict) or not isinstance(data.get("trusted"), list):
            return []
        return [x for x in data["trusted"] if isinstance(x, str) and x.strip()]

    def is_trusted(self, workdir: Path | str) -> bool:
        return normalize_dir(workdir) in self._trusted

    def _write(self, trusted: list[str]) -> bool:
        tmp: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = sibling_temp(self.path.parent)
            payload = {"version": TRUST_SCHEMA_VERSION, "trusted": trusted}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            return False

    def _update(self, change) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(self.path.with_name(f"{self.path.name}.lock"), TRUST_LOCK_SECONDS):
                fresh = change(self._read())
                self._trusted = fresh
                return self._write(fresh)
        except OSError:
            return False

    def trust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        return self._update(lambda cur: cur if norm in cur else [*cur, norm])

    def untrust(self, workdir: Path | str) -> bool:
        norm = normalize_dir(workdir)
        return self._update(lambda cur: [x for x in cur if x != norm])
