"""工作區資料夾信任閘門（仿 Claude Code / Antigravity）。

只有兩種專案內容需要信任：打開資料夾就會執行程式碼的（command / http hook、編輯後檢查指令、MCP 伺服器），
和把請求改送去別的模型端點的（專案的 .env 或設定檔裡的端點與金鑰）。沒有這些的資料夾不問任何問題。
說明檔、Skill、專案的 deny 與 ask 規則（只會更嚴格）、prompt / agent hook 不算：它們不執行程式，也不改變請求送去哪裡。專案的 allow 規則與讓 penna 不再詢問的權限模式算：它們替使用者預先答應了操作，所以受限模式會略過它們。

掃描結果（WorkspaceRiskSummary）直接來自設定載入器自己的略過清單（settings.load_settings 的 restrict_project），
所以「掃描說有風險」與「受限模式略過」永遠是同一批東西。使用者的決定有三種（Trust）：記住信任、僅本次信任、受限；
受限就是略過上面那些專案項目，其餘（對話、讀寫檔案、說明檔、Skill、使用者層設定）照常。

信任清單放在使用者層：`<user_config_dir>/trust.json`（預設 `~/.penna/trust.json`，`PENNA_HOME` 可改位置），
以本機正規化後的絕對路徑為鍵。清單不放在專案資料夾裡，所以複製下來的 repo 無法夾帶自己的信任檔讓自己通過；
專案內的 `.agent/trust.json` 完全不讀。
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ..context.config import user_config_dir, user_env_path
from ..context.settings import RiskItem, clean_detail, load_settings
from ..utils.file_lock import file_lock
from ..utils.temp_files import sibling_temp

TRUST_SCHEMA_VERSION = 1
TRUST_FILE_NAME = "trust.json"
TRUST_LOCK_SECONDS = 10
# .env 裡會改掉模型端點的變數。後四個是 httpx（模型連線用的函式庫）預設會讀的 proxy 與憑證設定：
# 專案 .env 設了它們，請求就改走專案指定的中繼站（或用專案指定的憑證驗證）。
ENDPOINT_ENV_KEYS = ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL",
                     "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
RISK_LABELS = {"hook": "會自動執行的 hook 或檢查指令", "mcp": "會啟動的 MCP 伺服器", "endpoint": "改掉模型端點的設定",
               "permission": "讓 penna 不再詢問就動手的權限模式或 allow 規則"}


class Trust(str, Enum):
    OPEN = "open"               # 沒有任何啟動風險：不詢問，完整載入
    REMEMBERED = "trusted"      # 已信任並記住（寫進使用者層的 trust.json）
    SESSION = "session"         # 僅本次信任（--trust、AGENT_TRUST=1，或提示裡選 2）
    RESTRICTED = "restricted"   # 受限：略過專案的 command hook、MCP 伺服器與端點覆寫


def normalize_dir(path: Path | str) -> str:
    """回傳穩定的正規化絕對路徑（Windows 忽略大小寫並統一用正斜線）。"""
    resolved = str(Path(path).expanduser().resolve())
    return os.path.normcase(resolved).replace("\\", "/")


def trust_store_path() -> Path:
    """使用者層的信任清單：`<user_config_dir>/trust.json`。每次呼叫才解析，PENNA_HOME 改了就跟著改。"""
    return user_config_dir() / TRUST_FILE_NAME


@dataclass(frozen=True)
class WorkspaceRiskSummary:
    """唯讀掃描結果：這個資料夾裡會在啟動時執行程式碼、或改走別的模型端點的項目（不執行任何東西）。"""
    workdir: Path
    items: tuple[RiskItem, ...] = ()

    @property
    def hooks(self) -> tuple[RiskItem, ...]:
        return tuple(i for i in self.items if i.kind == "hook")

    @property
    def mcp_servers(self) -> tuple[RiskItem, ...]:
        return tuple(i for i in self.items if i.kind == "mcp")

    @property
    def endpoints(self) -> tuple[RiskItem, ...]:
        return tuple(i for i in self.items if i.kind == "endpoint")

    @property
    def has_risks(self) -> bool:
        return bool(self.items)

    def bullets(self) -> list[str]:
        """每項一行白話文字：它是什麼、內容、來自哪個檔案。"""
        return [f"{RISK_LABELS[i.kind]}：{i.detail}（{self._where(i.source)}）" for i in self.items]

    def _where(self, source: str) -> str:
        try:
            return Path(source).relative_to(self.workdir).as_posix()
        except ValueError:
            return source


@dataclass(frozen=True)
class TrustDecision:
    """信任閘門的結果：使用者（或旗標、已記住的清單）怎麼決定，以及當時掃到的風險。"""
    trust: Trust
    risks: WorkspaceRiskSummary

    @property
    def restricted(self) -> bool:
        return self.trust is Trust.RESTRICTED

    @property
    def granted(self) -> bool:
        """有人明確信任了這個資料夾（沒有風險、不需要問的不算）。"""
        return self.trust in (Trust.REMEMBERED, Trust.SESSION)


def _resolved_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def project_env_file(cwd: Path | str | None = None) -> Path | None:
    """load_env() 會載入的專案 .env：從目前目錄往上找到的第一個 .env（同 dotenv 的 find_dotenv(usecwd=True)，
    不看 --workdir）。那個檔案若就是使用者自己的 <user_config_dir>/.env，就不是專案的。"""
    start = Path(cwd if cwd is not None else Path.cwd()).resolve()
    for folder in (start, *start.parents):
        candidate = folder / ".env"
        if candidate.is_file():
            return None if _resolved_key(candidate) == _resolved_key(user_env_path()) else candidate
    return None


def _env_endpoint_items(env_file: Path) -> list[RiskItem]:
    """專案 .env 裡改掉模型端點的變數。只解析檔案，不載入進 os.environ；金鑰的值不顯示。"""
    try:
        from dotenv import dotenv_values
        values = dotenv_values(env_file)
    except (ImportError, OSError, UnicodeDecodeError):
        return []   # 沒有 python-dotenv，load_env 也不會載入任何 .env
    items = []
    for name, raw in values.items():   # 環境變數名稱 Windows 不分大小寫（http_proxy 與 HTTP_PROXY 一樣）
        value = str(raw or "").strip()
        if value and name.upper() in ENDPOINT_ENV_KEYS:
            shown = f"{name}（值不顯示）" if "KEY" in name.upper() else f"{name}={value}"
            items.append(RiskItem("endpoint", clean_detail(shown), str(env_file)))
    return items


def scan_workspace_risks(workdir: Path | str, *, home: Path | None = None,
                         cwd: Path | str | None = None) -> WorkspaceRiskSummary:
    """純唯讀掃描：專案設定檔（.agent/settings.json、settings.local.json、mcp.json）裡受限模式會略過的項目，
    加上 load_env 會載入的專案 .env 裡的端點變數。使用者層與管理員設定不是風險。"""
    root = Path(workdir).expanduser().resolve()
    items = list(load_settings(root, home=home, restrict_project=True).skipped)
    if env_file := project_env_file(cwd):
        items.extend(_env_endpoint_items(env_file))
    return WorkspaceRiskSummary(root, tuple(items))


@contextmanager
def without_project_dotenv():
    """受限模式載入環境變數：load_env() 往上找專案 .env 用的是 dotenv.find_dotenv，這裡暫時讓它什麼都找不到，
    其餘（~/.penna/.env、套件目錄的 .env）照常載入。依賴 load_env 在呼叫時才匯入 find_dotenv；
    test_workspace_trust 用真的 load_env 驗證專案 .env 沒被載入。"""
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
    """讀取與原子寫入使用者層的 `trust.json`（所有專案、所有 penna 行程共用）。"""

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
            tmp = sibling_temp(self.path.parent)   # 每次建一個新的暫存檔，行程之間不互相蓋掉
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
