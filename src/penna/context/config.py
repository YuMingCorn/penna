from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import sys
import tempfile
from dataclasses import MISSING, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Literal, Mapping, NamedTuple, cast
from urllib.parse import urlsplit, urlunsplit

from ..config.defaults import float_constant, int_constant
from ..config.sources import (ENV_SOURCES, JSON_SOURCES, DotenvFile, Resolved, effective_rank, SettingDef, SourceInputs,
                              resolve_settings)
from ..cli.spinner import SPINNER_PRESET_CHOICES, THINKING_VISUAL_CHOICES, validate_custom_frames
from ..permission.modes import normalize_mode
from ..utils.file_lock import file_lock
from ..utils.gitroot import git_repo_root
from ..utils.private_files import PRIVATE_DIR_MODE, create_private_text
from ..utils.temp_files import sibling_temp
from ..utils.redact import redact_secrets

if TYPE_CHECKING:
    from .compact import CompactionConfig

DEFAULT_BASE_URL = ""
_URL_PASSWORD = re.compile(r"(://[^/:@\s]*:)[^/\s]*@")


_QUERY_SECRET = re.compile(r"([?&](?:api[_-]?key|key|token|access_token|password)=)[^&#\s]+", re.IGNORECASE)


def mask_url_password(text: str) -> str:
    return _QUERY_SECRET.sub(r"\1***", _URL_PASSWORD.sub(r"\1***@", text))


def scrub_error_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    return redact_secrets(mask_url_password(text), known_secrets)


_MIN_TAILED_KEY_CHARS = 12
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_TOKEN_COUNT = re.compile(r"(\d+)\s*([kKmM]?)")


def mask_api_key(key: str) -> str:
    """顯示用的金鑰：sk-***1234（前三後四）；太短的只顯示 ****，免得露出大半。"""
    key = (key or "").strip()
    if not key or key == "local":
        return ""
    return "****" if len(key) < _MIN_TAILED_KEY_CHARS else f"{key[:3]}***{key[-4:]}"


def valid_env_name(value: str) -> bool:
    """是環境變數的名稱，不是金鑰本身：全大寫，或是目前已經設定的變數（小寫名稱）。"""
    return bool(_ENV_NAME.fullmatch(value)) and (value == value.upper() or value in os.environ)


def parse_token_count(raw: str) -> int | None:
    """32768、32k（×1024）、1M（×1024²）；逗號與底線當分隔符號。少於 1024 不算。"""
    m = _TOKEN_COUNT.fullmatch(raw.strip().replace(",", "").replace("_", ""))
    if m is None:
        return None
    n = int(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2}[m.group(2).lower()]
    return n if n >= 1024 else None


FALLBACK_MODEL = "qwen3.8-flash-next"
DEFAULT_LANGUAGE = "繁體中文"
_PLACEHOLDER_API_KEYS = {"", "local", "none", "empty", "sk-no-key-required"}


_FRONTIER_MODEL = re.compile(r"^(?!gpt-oss)(gpt-|chatgpt|o\d+(-|$)|claude|gemini|grok)", re.IGNORECASE)


def is_placeholder_api_key(api_key: str | None) -> bool:
    """空字串、local、none、EMPTY 之類的佔位金鑰：本機伺服器不驗證，不是真的雲端金鑰。"""
    return (api_key or "").strip().lower() in _PLACEHOLDER_API_KEYS


LOCAL_PROVIDER = "openai"
PROVIDER_NAMES = (LOCAL_PROVIDER, "anthropic", "gemini", "codex")   # 要和 model.providers.PROVIDERS 一致（有測試對照）
EFFORT_VALUES: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def resolve_model_profile(requested: str, base_url: str, api_key: str, model: str = "", *, provider: str = "") -> str:
    req = (requested or "").strip().lower()
    if req in ("local", "frontier"):
        return req
    if (provider or "").strip().lower() not in ("", LOCAL_PROVIDER):
        return "frontier"                      # anthropic、gemini、codex 的原生雲端 API 一律是前沿模型
    if is_placeholder_api_key(api_key):
        return "local"
    if not _FRONTIER_MODEL.match((model or "").strip().rsplit("/", 1)[-1]):
        return "local"
    import ipaddress
    from urllib.parse import urlsplit
    host = (urlsplit(base_url or "").hostname or "").lower().rstrip(".")   # 完整網域名稱結尾的點不算
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        local_name = not host or host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal"))
        return "local" if local_name else "frontier"
    shared = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")   # CGNAT／Tailscale 的內網位址
    return "local" if ip.is_private or ip.is_loopback or ip.is_link_local or shared else "frontier"


_BASE_URL_HOST_LABEL = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")
_EXPLICIT_NON_PORT_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:/|$))")


def _valid_base_url_host(host: str) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    trimmed = host[:-1] if host.endswith(".") and len(host) > 1 else host
    labels = trimmed.split(".")
    if any(not lbl for lbl in labels):
        return False
    for lbl in labels:
        try:
            ascii_lbl = lbl.encode("idna").decode("ascii")
        except UnicodeError:
            return False
        if not _BASE_URL_HOST_LABEL.fullmatch(ascii_lbl):
            return False
    return True


def normalize_base_url(url: str) -> str:
    """OpenAI 相容服務的位址通常要以 /v1 結尾；只填主機和埠（例如 http://10.0.0.5:8080）時自動補上。"""
    url = url.replace("\r", "").replace("\n", "").strip().rstrip("/")
    if not url:
        return DEFAULT_BASE_URL
    if "\x00" in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f"base_url 不可包含空白或控制字元：{url!r}")
    if "://" in url:
        scheme = url.split("://", 1)[0].lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
    else:
        if _EXPLICIT_NON_PORT_SCHEME.match(url):
            raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
        url = "http://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"base_url 格式不正確：{url!r}（{exc}）") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError(f"base_url 必須使用 http:// 或 https://，收到 {url!r}")
    if port is not None and port < 1:
        raise ValueError(f"base_url 埠號無效：{url!r}")
    if not _valid_base_url_host(parts.hostname or ""):
        raise ValueError(f"base_url 缺少有效主機名稱：{url!r}")
    path = parts.path.rstrip("/")
    if path == "":
        path = "/v1"
    parts = parts._replace(path=path)
    out = urlunsplit(parts).rstrip("/")
    if out in ("http:", "https:"):
        raise ValueError(f"base_url 缺少有效主機名稱：{url!r}")
    return out


USER_CONFIG_DIR_NAME = ".penna"
USER_CONFIG_DIR_ENV = "PENNA_HOME"
PROJECT_DIR_NAME = ".penna"
PROJECT_KEY_MAX_CHARS = 100     # 專案鍵的長度上限（Windows 路徑上限 260）：名字被截短，雜湊不截
PROJECT_KEY_HASH_CHARS = 16     # 專案鍵尾端的雜湊長度（十六進位字元，64 位元）
PROJECT_MIGRATION_LOCK_SECONDS = 10.0


def _safe_home() -> Path | None:
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def user_config_dir() -> Path:
    explicit = os.environ.get(USER_CONFIG_DIR_ENV)
    if explicit:
        try:
            return Path(explicit).expanduser()
        except (RuntimeError, KeyError, OSError):
            return Path(explicit)
    home = _safe_home()
    if home is not None:
        return home / USER_CONFIG_DIR_NAME
    fallback = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    if fallback:
        return Path(fallback) / USER_CONFIG_DIR_NAME
    return Path(tempfile.gettempdir()) / USER_CONFIG_DIR_NAME


def legacy_dirs(workdir: Path) -> list[Path]:
    """改名前的資料夾（~/.agent、專案的 .agent）還在的話列出來；penna 不再讀它們，也不搬不刪。
    設了 PENNA_HOME 就是你自己指定了位置，不再看 ~/.agent。"""
    found = [Path(workdir) / ".agent"]
    if not os.environ.get(USER_CONFIG_DIR_ENV):
        home = _safe_home()
        if home is not None:
            found.insert(0, home / ".agent")
    return [d for d in dict.fromkeys(found) if d.is_dir()]


def penna_home(home: Path | None = None) -> Path:
    """使用者層級的 penna 資料夾。home 沒給時是 PENNA_HOME 或 ~/.penna；給了（測試）是 <home>/.penna。"""
    return user_config_dir() if home is None else Path(home) / USER_CONFIG_DIR_NAME


def project_dir(workdir: Path | str) -> Path:
    """專案層級的 penna 資料夾：<workdir>/.penna（設定、Skill、任務、worktree、計畫）。"""
    return Path(workdir) / PROJECT_DIR_NAME


def legacy_path_key(path: str) -> str:
    """0.0.337 以前的專案鍵，只留給搬家用（migrate_legacy_project_folders）。
    它把 / \\ : . - 都換成 -，只有出現別的字元才加雜湊，所以 foo-bar、foo/bar、foo.bar 會共用同一個資料夾。"""
    if not path.strip() or "\0" in path:
        raise ValueError("path key must be a non-empty string without NUL")
    key = re.sub(r"[^A-Za-z0-9_-]", "-", path)
    lossy = re.search(r"[^A-Za-z0-9_\-\\/:.]", path) is not None
    if lossy or len(key) > PROJECT_KEY_MAX_CHARS:
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
        key = f"{key[:PROJECT_KEY_MAX_CHARS - 9]}-{digest}"
    return key


def sanitize_path_key(path: str) -> str:
    """路徑 → 一個資料夾名：<可讀的名字>-<完整路徑的雜湊>。名字只是給人看的（只留英數與底線、保留尾端、可能被截短），
    身分全在雜湊裡：它算自 os.path.normcase 之後的整串路徑（Windows 不分大小寫、/ 與 \\ 相同），所以不同的路徑
    有不同的鍵，同一個路徑的不同寫法有同一個鍵。呼叫的人要先把路徑 resolve 成絕對路徑。"""
    if not path.strip() or "\0" in path:
        raise ValueError("path key must be a non-empty string without NUL")
    folded = os.path.normcase(path)
    digest = hashlib.sha256(folded.encode("utf-8", "surrogatepass")).hexdigest()[:PROJECT_KEY_HASH_CHARS]
    name = re.sub(r"[^A-Za-z0-9_]+", "-", folded).strip("-")
    name = name[-(PROJECT_KEY_MAX_CHARS - PROJECT_KEY_HASH_CHARS - 1):].lstrip("-")
    return f"{name}-{digest}" if name else digest


def _folded_path(path: Path | str) -> str | None:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, ValueError, RuntimeError):
        return None


def _manifest_workdir(manifest: Path) -> str | None:
    try:
        workdir = json.loads(manifest.read_text(encoding="utf-8")).get("workdir")
    except (OSError, ValueError, RecursionError, AttributeError):
        return None
    # 相對路徑（例如 "."）會被解成「現在在哪個資料夾」，等於替每個啟動的專案作證：只收絕對路徑
    return _folded_path(workdir) if isinstance(workdir, str) and Path(workdir).is_absolute() else None


def _owned_by(old: Path, path: Path) -> bool:
    """舊資料夾裡的每一次執行（對話存檔 <id>.jsonl 或 <id>.<名稱>.jsonl，加上 traces/<id>/）都有 manifest.json，
    而且它記的 workdir 全都是 path 才算數。沒有任何執行（例如只有 memory/）、少一份 manifest、或有一份指向別的路徑，
    都不能證明歸屬。只看 ~/.penna 裡的紀錄，不信專案資料夾裡的檔案。"""
    want = _folded_path(path)
    traces = old / "traces"
    runs = {p.name.split(".")[0] for p in old.glob("*.jsonl")}
    runs |= {d.name for d in traces.iterdir() if d.is_dir()} if traces.is_dir() else set()
    return want is not None and bool(runs) and all(_manifest_workdir(traces / run / "manifest.json") == want for run in runs)


def _move_memory_command(old: Path, new: Path, *, windows: bool) -> str:
    """把舊資料夾 memory/ 裡的檔案搬進新資料夾 memory/ 的一行指令，給使用者自己複製執行（penna 不自動搬）。
    搬的是裡面的內容，不是資料夾本身：新的 memory/ 不管存不存在（模型可能已經先存了一則記憶）都不會變成 memory/memory。
    已經有的同名檔案不蓋掉（POSIX 用 mv -n；PowerShell 先檢查名字，有就略過）。路徑都用單引號包起來：POSIX 用 shlex.quote；
    PowerShell 單引號裡只有單引號要加倍（彎單引號 PowerShell 也當引號，一樣加倍）。
    POSIX 用 find 列出裡面這一層：* 不含 .開頭的檔案（.notes.md 會留在舊資料夾），.[!.]* 在沒有符合的檔案時會原樣傳給 mv 而失敗；
    find 不會列出 . 與 ..，資料夾是空的時也成功結束。"""
    src, dst = str(old / "memory"), str(new / "memory")
    if not windows:
        return (f"mkdir -p {shlex.quote(dst)} && "
                f"find {shlex.quote(src + '/')} -mindepth 1 -maxdepth 1 -exec mv -n {{}} {shlex.quote(dst + '/')} ';'")

    def quote(text: str) -> str:
        return "'" + re.sub("['‘’‚‛]", lambda m: m.group() * 2, text) + "'"

    return (f"New-Item -ItemType Directory -Force -Path {quote(dst)} | Out-Null; "
            f"Get-ChildItem -LiteralPath {quote(src)} -Force | "
            f"Where-Object {{ -not (Test-Path -LiteralPath (Join-Path {quote(dst)} $_.Name)) }} | "
            f"Move-Item -Destination {quote(dst)}")


def _holds_files(folder: Path) -> bool:
    try:
        return folder.is_dir() and any(folder.iterdir())
    except OSError:
        return False


def legacy_memory_hints(workdir: Path | str, *, config_dir: Path | None = None) -> list[str]:
    """舊鍵資料夾裡的 memory/ 還有檔案、而新資料夾不是同一個時，每個這樣的資料夾回傳一則說明（內含可複製的搬移指令）。
    啟動時的通知只出現一次；這份是給 /context 隨時再查的。裡面的記憶屬不屬於這個專案由使用者決定，所以只是提示。"""
    projects = (Path(config_dir) if config_dir is not None else user_config_dir()) / "projects"
    here = Path(workdir).resolve()
    windows = sys.platform == "win32"
    hints = []
    for path in dict.fromkeys((here, git_repo_root(here))):
        old, new = projects / legacy_path_key(str(path)), projects / sanitize_path_key(str(path))
        if os.path.normcase(old) != os.path.normcase(new) and _holds_files(old / "memory"):
            hints.append(f"舊命名的資料夾 {old / 'memory'} 還有記憶檔。如果它們確實是這個專案的，複製下一行"
                         f"{'（PowerShell）' if windows else ''}可以搬到 {new / 'memory'}（已有的同名檔案不會被蓋掉）：\n"
                         f"{_move_memory_command(old, new, windows=windows)}")
    return hints


def _migrate_legacy_folder(projects: Path, path: Path) -> str:
    old, new = projects / legacy_path_key(str(path)), projects / sanitize_path_key(str(path))

    def pending() -> bool:
        return os.path.normcase(old) != os.path.normcase(new) and not new.exists() and old.is_dir()

    try:
        if not pending():
            return ""
        with file_lock(projects / ".migrate.lock", PROJECT_MIGRATION_LOCK_SECONDS):    # 只有真的要搬時才建鎖檔
            if not pending():          # 等鎖的時候，另一個行程已經搬完了
                return ""
            if not _owned_by(old, path):
                note = (f"· 找到舊命名的資料夾 {old}，但裡面的紀錄不能證明它只屬於 {path}（舊命名會讓不同路徑共用同一個資料夾），"
                        f"所以沒有動它；這個專案改用 {new}")
                if not _holds_files(old / "memory"):
                    return note
                windows = sys.platform == "win32"
                # 指令單獨一行，整行複製貼上就能執行；是否搬由使用者決定（猜錯會讓記憶跨專案外洩）
                return (f"{note}。如果裡面的 memory/ 確實是這個專案的，複製下一行{'（PowerShell）' if windows else ''}"
                        f"可以把它搬過去：\n{_move_memory_command(old, new, windows=windows)}")
            os.rename(old, new)        # 同一個磁碟上的改名是原子的：不複製、不刪除，中途當掉也只會是搬完或沒搬
    except OSError as e:
        return f"· 無法把 {old} 改名為 {new}（{e}）；兩個資料夾都留著，這個專案改用 {new}"
    return f"· 專案資料夾的命名規則改了：已把 {old} 改名為 {new}（對話、trace 與記憶都在裡面）"


def migrate_legacy_project_folders(workdir: Path | str, *, config_dir: Path | None = None) -> list[str]:
    """第一次用新鍵時，把舊鍵（legacy_path_key）的專案資料夾改名成新鍵，回傳要給使用者看的說明（沒事就是空的）。
    工作目錄與它的 git 根各算一次（對話存檔用工作目錄的鍵，記憶用 git 根的鍵）。
    只有「新資料夾還不存在、舊資料夾存在、而且舊資料夾裡的紀錄證明它屬於這個路徑」才搬（見 _owned_by）；
    證明不了就原地不動並說一聲，不猜：舊鍵讓不同路徑共用一個資料夾，那個資料夾可能是別的專案的。
    重跑沒有副作用（搬完舊資料夾就不在了）；永遠不刪資料，也不會蓋掉已有的新資料夾。"""
    projects = (Path(config_dir) if config_dir is not None else user_config_dir()) / "projects"
    here = Path(workdir).resolve()
    notes = [_migrate_legacy_folder(projects, p) for p in dict.fromkeys((here, git_repo_root(here)))]
    return [n for n in notes if n]


TRACE_DIR_CHOICES = ("user", "project")
THINKING_DISPLAY_CHOICES: tuple[str, ...] = ("hidden", "collapsed", "summary", "full")


def traces_root(workdir: Path | str, trace_dir: str) -> Path:
    """trace 的上層資料夾：預設在 ~/.penna/projects/<專案>/traces，設成 project 時在 <專案>/.penna/traces。"""
    return project_dir(workdir) / "traces" if trace_dir == "project" else user_project_dir(workdir) / "traces"


def user_project_dir(workdir: Path | str) -> Path:
    """~/.penna/projects/<工作目錄的代號>/：這個工作目錄的對話存檔與預設的 trace 位置。"""
    return user_config_dir() / "projects" / sanitize_path_key(str(Path(workdir).resolve()))


def user_env_path() -> Path:
    return user_config_dir() / ".env"


USER_ENV_HEADER = (
    "# penna 的金鑰檔（含金鑰，不要提交到 git）。\n"
    "# 端點位址、模型和其他設定都在同一個資料夾的 settings.json（用 /config set 或直接編輯）；這裡只放金鑰。\n"
    "# 伺服器用 --api-key 啟動時填同一個值；Ollama 隨便填（例如 ollama）；雲端 API 填金鑰；都沒有就留空。\n")


def dotenv_line(name: str, value: str) -> str:
    """`NAME=value` that python-dotenv reads back as `value` (single quotes when the text has characters it would cut)."""
    if any(ch in value for ch in ("\n", "\r", "\0")):
        raise ValueError(f"{name} 的值不可含換行")
    if not value or re.fullmatch(r"[A-Za-z0-9_.:/+=@-]+", value):
        return f"{name}={value}\n"
    if "\\" in value:
        raise ValueError(f"{name} 的值含反斜線，無法安全寫進 .env；請自己編輯 {user_env_path()}")
    if "'" in value:
        raise ValueError(f"{name} 的值含單引號，無法安全寫進 .env；請自己編輯 {user_env_path()}")
    return f"{name}='{value}'\n"


def init_user_env(api_key: str = "") -> tuple[Path, bool]:
    """Create ~/.penna/.env holding only the key (private file). An existing file is never touched."""
    path = user_env_path()
    try:
        if path.exists():
            return path, False
        path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    except OSError as exc:
        raise ValueError(f"無法建立使用者設定目錄 {path.parent}：{exc.strerror or type(exc).__name__}") from exc
    content = USER_ENV_HEADER + dotenv_line("OPENAI_API_KEY", api_key.strip())
    try:
        create_private_text(path, content)
    except FileExistsError:
        return path, False
    except OSError as exc:
        raise ValueError(f"無法建立使用者金鑰檔 {path}：{exc.strerror or type(exc).__name__}") from exc
    return path, True


NODE_KEY_ENV_PREFIX = "PENNA_KEY_"
USER_ENV_LOCK_SECONDS = 10


def node_key_env_name(node: str) -> str:
    """The variable a node's key lives in: PENNA_KEY_ plus the node name in upper case, anything but A-Z0-9_ turned into _."""
    return NODE_KEY_ENV_PREFIX + re.sub(r"[^A-Z0-9_]", "_", node.strip().upper())


def set_user_env_var(name: str, value: str, home: Path | None = None) -> Path:
    """Set one variable in ~/.penna/.env (Q21: a secret lives only in a Dotenv Source). The write is atomic and takes
    the file lock; every other line, comment and the line ending stay as they were; a missing file is created private
    with the header. Raises ValueError (never quoting the value) for a bad name or a value the file cannot hold."""
    if not _ENV_NAME.fullmatch(name):
        raise ValueError(f"環境變數名稱 {name!r} 不合格")
    line = dotenv_line(name, value.strip())
    path = penna_home(home) / ".env"
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    with file_lock(path.with_name(".env.lock"), USER_ENV_LOCK_SECONDS):
        text = path.read_bytes().decode("utf-8-sig") if path.is_file() else USER_ENV_HEADER
        eol = "\r\n" if "\r\n" in text else "\n"
        mine = re.compile(rf"\s*(?:export\s+)?{re.escape(name)}\s*=")
        out: list[str] = []
        done = False
        for old in text.splitlines(keepends=True):
            if not mine.match(old):
                out.append(old)
            elif not done:
                out.append(line.rstrip("\n") + eol)       # 第一處換成新值，同名的其餘行拿掉（dotenv 以最後一行為準）
                done = True
        if not done:
            if out and not out[-1].endswith(("\n", "\r")):
                out[-1] += eol
            out.append(line.rstrip("\n") + eol)
        tmp = sibling_temp(path.parent, ".tmp")
        try:
            tmp.write_bytes("".join(out).encode("utf-8"))
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    return path


def remove_user_env_var(name: str, home: Path | None = None) -> bool:
    """Take every line that sets `name` out of ~/.penna/.env (atomic, under the file lock; other lines, comments and the
    line ending stay as they were). True when a line was removed; False when the file or the name was not there.
    A copy of the value in this process that came from the file is dropped too."""
    path = penna_home(home) / ".env"
    if not path.is_file():
        return False
    with file_lock(path.with_name(".env.lock"), USER_ENV_LOCK_SECONDS):
        text = path.read_bytes().decode("utf-8-sig")
        mine = re.compile(rf"\s*(?:export\s+)?{re.escape(name)}\s*=")
        kept = [line for line in text.splitlines(keepends=True) if not mine.match(line)]
        if len(kept) == len(text.splitlines(keepends=True)):
            return False
        tmp = sibling_temp(path.parent, ".tmp")
        try:
            tmp.write_bytes("".join(kept).encode("utf-8"))
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    if name in injected_env_names():
        os.environ.pop(name, None)
        _INJECTED_ENV.pop(name, None)
    return True


def user_dotenv_file() -> DotenvFile | None:
    """~/.penna/.env as a Setting Source (every name it sets), or None when there is no such file."""
    path = user_env_path()
    try:
        return DotenvFile("user_env", str(path), _dotenv_values(str(path))) if path.is_file() else None
    except (UnicodeDecodeError, OSError, ValueError):          # 無法讀取或不是 UTF-8：當作沒有這個檔
        return None


_SECRET_NAME = re.compile(r"KEY|TOKEN(?!S)|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
_MIN_CREDENTIAL_CHARS = 8
_MIN_PARTIALLY_SHOWN_KEY_CHARS = 16


PROJECT_ENV_DENIED_NAMES = frozenset({
    "AGENT_TRUST", "AGENT_WORKDIR", "AGENT_MODE", "PENNA_HOME", "PENNA_SHELL", "PENNA_BROWSER_PATH",
    "PENNA_MEMORY_PATH_OVERRIDE", "PENNA_DISABLE_AUTO_MEMORY",
    "AGENT_MEMORY_RECALL", "AGENT_MEMORY_EXTRACTION", "AGENT_MEMORY_EXTRACTION_SKIP_EXTERNAL",
    "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS", "ZDOTDIR",
    "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "RIPGREP_CONFIG_PATH",
})
PROJECT_ENV_DENIED_PREFIXES = ("GIT_", "LD_", "DYLD_", "XDG_", "PYTHON", "NPM_CONFIG_")


def is_project_env_denied(name: str) -> bool:
    upper = name.upper()
    return upper in PROJECT_ENV_DENIED_NAMES or upper.startswith(PROJECT_ENV_DENIED_PREFIXES)


class LoadedEnv(NamedTuple):
    files: list[str]
    names: set[str]
    project_dotenv_names: frozenset[str] = frozenset()
    ignored_names: frozenset[str] = frozenset()
    dotenv: tuple[DotenvFile, ...] = ()
    unreadable: tuple[str, ...] = ()        # 不是 UTF-8、讀不進來而被略過的 .env 檔
    warnings: tuple[str, ...] = ()          # 個別變數超出環境限制或讀取異常而被略過的警告


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _env_name(name: str) -> str:
    return name.upper() if os.name == "nt" else name        # Windows 的環境變數名稱不分大小寫（os.environ 一律大寫）


def _warn_env_issue(message: str, warnings_out: list[str] | None = None) -> None:
    if warnings_out is not None:
        warnings_out.append(message)
    try:
        sys.stderr.write(f"警告：{message}\n")
    except OSError:
        pass


def _dotenv_values(path: str, *, interpolate: bool = True) -> dict[str, str]:
    from dotenv import dotenv_values

    return {_env_name(n): v for n, v in dotenv_values(path, interpolate=interpolate).items() if v is not None}


def _apply_env_entries(
    path: str,
    entries: Iterable[tuple[str, str | None]],
    warnings_out: list[str] | None = None,
    *,
    check_denied: bool = False,
) -> frozenset[str]:
    ignored: set[str] = set()
    for name, value in entries:
        if value is None or name in os.environ:
            continue
        if check_denied and is_project_env_denied(name):
            ignored.add(name)
            continue
        try:
            os.environ[name] = value
        except (ValueError, OSError) as exc:
            _warn_env_issue(f"略過 {path} 的環境變數 {name}（{exc}）", warnings_out)
    return frozenset(ignored)


def _load_project_env(path: str, warnings_out: list[str] | None = None) -> frozenset[str]:
    from dotenv import dotenv_values

    return _apply_env_entries(path, dotenv_values(path, interpolate=False).items(), warnings_out, check_denied=True)


_INJECTED_ENV: dict[str, str] = {}      # load_env 從 .env 檔複製進 os.environ 的名稱與值（行程內的紀錄）


def activate_user_env_var(name: str, value: str) -> bool:
    """Make a variable just written to ~/.penna/.env visible in this session, recorded as copied from a .env file (as
    `load_env` would at startup). False, and nothing changed, when a real environment variable of that name exists:
    it outranks the .env line, and the caller says so."""
    if name in os.environ and name not in injected_env_names():
        return False
    os.environ[name] = value.strip()
    _INJECTED_ENV[name] = value.strip()
    return True


def injected_env_names() -> set[str]:
    """Names in os.environ that came from a .env file, not from the real environment: copied in by any earlier
    `load_env` call in this process and still holding the copied value. A second load sees them already set."""
    return {n for n, v in _INJECTED_ENV.items() if os.environ.get(n) == v}


def load_env() -> LoadedEnv:
    """Copy .env values into os.environ (project .env first, then ~/.penna/.env, then the packaged one; a real
    variable always stays), and also return each file's own values so each can take its place in the source order."""
    try:
        from dotenv import dotenv_values, find_dotenv
    except ImportError:
        return LoadedEnv([], set())
    before = set(os.environ)
    loaded: list[str] = []
    project: set[str] = set()
    ignored: frozenset[str] = frozenset()
    unreadable: list[str] = []
    env_warnings: list[str] = []
    files: list[DotenvFile] = []
    package_env = str(Path(__file__).resolve().parents[1] / ".env")
    try:
        first = find_dotenv(usecwd=True)
    except OSError:
        first = ""
    user_env = str(user_env_path())
    for path in (first, user_env, package_env):
        if not path or path in loaded:
            continue
        try:
            if not Path(path).is_file():
                continue
            raw_no_interp = _dotenv_values(path, interpolate=False)
        except (UnicodeDecodeError, OSError, ValueError) as exc:
            unreadable.append(path)
            _warn_env_issue(f"略過無法讀取的 .env 檔 {path}（{exc}）", env_warnings)
            continue
        seen = set(os.environ)
        try:
            if path == first and not _same_file(path, user_env) and not _same_file(path, package_env):
                ignored = _load_project_env(path, env_warnings)
                project |= set(os.environ) - seen
                values = {n: v for n, v in raw_no_interp.items() if not is_project_env_denied(n)}
                files.append(DotenvFile("project_env", path, values))
            else:
                entries = dotenv_values(path, interpolate=True).items()
                _apply_env_entries(path, entries, env_warnings, check_denied=False)
                if not any(_same_file(path, f.path) for f in files):
                    files.append(DotenvFile("user_env" if _same_file(path, user_env) else "packaged_env",
                                            path, _dotenv_values(path)))
        except (UnicodeDecodeError, OSError, ValueError) as exc:
            unreadable.append(path)
            _warn_env_issue(f"略過無法讀取的 .env 檔 {path}（{exc}）", env_warnings)
            continue
        loaded.append(path)
    names = set(os.environ) - before
    _INJECTED_ENV.update({n: os.environ[n] for n in names})
    return LoadedEnv(loaded, names, frozenset(project), ignored, tuple(files), tuple(unreadable), tuple(env_warnings))


@dataclass
class ChildEnv:
    dotenv_names: set[str] = field(default_factory=set)
    credentials: set[str] = field(default_factory=set)

    def register_credential(self, value: str | None) -> None:
        value = (value or "").strip()
        if len(value) >= _MIN_CREDENTIAL_CHARS:
            self.credentials.add(value)

    def environ_without_secrets(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items()
                if not (k in self.dotenv_names and _SECRET_NAME.search(k)) and v.strip() not in self.credentials}


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def env_bool(name: str, default: bool) -> bool:
    """和 ConfigSpec.coerce 用同一組布林寫法（_TRUE、_FALSE）；空字串或認不得的值用預設值。"""
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


_ENV_NAMES = {
    "max_query_tokens": "AGENT_MAX_QUERY_TOKENS", "instruction_max_chars": "AGENT_INSTRUCTION_MAX_CHARS",
    "task_list": "AGENT_TASK_LIST",
    "subagent_max_turns": "AGENT_SUBAGENT_MAX_TURNS", "browser": "AGENT_BROWSER", "browser_headless": "AGENT_BROWSER_HEADLESS",
    "worktrees": "AGENT_WORKTREES", "classifier_model": "AGENT_CLASSIFIER_MODEL",
    "memory_recall": "AGENT_MEMORY_RECALL", "memory_extraction": "AGENT_MEMORY_EXTRACTION",
    "memory_extraction_skip_external": "AGENT_MEMORY_EXTRACTION_SKIP_EXTERNAL",
    "classifier_timeout": "AGENT_CLASSIFIER_TIMEOUT", "classifier_fail_limit": "AGENT_CLASSIFIER_FAIL_LIMIT",
    "classifier_retry_after": "AGENT_CLASSIFIER_RETRY_AFTER", "compact_keep_recent": "AGENT_COMPACT_KEEP_RECENT",
    "compact_threshold": "AGENT_COMPACT_THRESHOLD", "compact_clear_ratio": "AGENT_COMPACT_CLEAR_RATIO",
    "repetition_max_repeats": "AGENT_REPETITION_MAX_REPEATS", "repetition_max_chars": "AGENT_REPETITION_MAX_CHARS",
    "compaction_strategy": "AGENT_COMPACTION_STRATEGY", "compact_precompute_ratio": "AGENT_COMPACT_PRECOMPUTE_RATIO",
    "compact_swap_cap_tokens": "AGENT_COMPACT_SWAP_CAP_TOKENS", "compact_shard_min_tokens": "AGENT_COMPACT_SHARD_MIN_TOKENS",
    "compact_user_messages_budget": "AGENT_COMPACT_USER_MESSAGES_BUDGET",
    "trace_dir": "AGENT_TRACE_DIR",
    "show_turn_telemetry": "AGENT_SHOW_TURN_TELEMETRY",
    "thinking_display": "AGENT_THINKING_DISPLAY",
    "thinking_visual": "AGENT_THINKING_VISUAL",
    "spinner_preset": "AGENT_SPINNER_PRESET",
    "spinner_custom_frames": "AGENT_SPINNER_CUSTOM_FRAMES",
    "spinner_interval_ms": "AGENT_SPINNER_INTERVAL_MS",
    "spinner_ping_pong": "AGENT_SPINNER_PING_PONG",
    "spinner_shimmer": "AGENT_SPINNER_SHIMMER",
    "prefers_reduced_motion": "AGENT_PREFERS_REDUCED_MOTION",
}


def env_workdir() -> Path:
    return Path(env_str("AGENT_WORKDIR", os.getcwd())).expanduser().resolve()


@dataclass
class Config:
    base_url: str
    api_key: str
    model: str
    temperature: float
    mode: str
    workdir: Path
    context_tokens: int
    max_turns: int
    max_concurrent_model_calls: int | None
    compact_clear_tokens: int = 0
    compact_summary_tokens: int = 0
    max_query_tokens: int = 0
    instruction_max_chars: int = 12_000
    task_list: str = "default"
    trace_dir: str = "user"
    show_turn_telemetry: bool = False
    thinking_display: str = "collapsed"
    thinking_visual: str = "spinner"
    spinner_preset: str = "star"
    spinner_custom_frames: str = ""
    spinner_interval_ms: int = 100
    spinner_ping_pong: bool = True
    spinner_shimmer: bool = True
    prefers_reduced_motion: bool = False
    theme: str | None = None            # /theme 存的主題；生效中的主題看 penna.cli.theme.current_theme()
    task_reminder_turns: int = 3
    subagent_max_turns: int = 50
    browser: bool = True
    browser_headless: bool = True
    worktrees: bool = True
    language: str = DEFAULT_LANGUAGE
    model_profile: str = "local"
    classifier_model: str = ""
    llm_judges_enabled: bool = False
    classifier_timeout: float = 60.0
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0
    compact_keep_recent: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_RECENT_TURNS"))
    compact_threshold: float = field(default_factory=lambda: float_constant("COMPACT_HARD_RATIO"))
    compact_clear_ratio: float = field(default_factory=lambda: float_constant("COMPACT_SOFT_RATIO"))
    compaction_strategy: str = "sync"           # "sync" (default) or "precompute"
    compact_precompute_ratio: float = field(default_factory=lambda: float_constant("COMPACT_PRECOMPUTE_RATIO"))
    compact_swap_cap_tokens: int = 0            # optional absolute cap on the Swap Point (0 = off)
    compact_shard_min_tokens: int = field(default_factory=lambda: int_constant("COMPACT_SHARD_MIN_TOKENS"))
    compact_user_messages_budget: int = field(default_factory=lambda: int_constant("COMPACT_USER_MESSAGES_BUDGET"))
    memory_select: bool = True
    memory_recall: str = "index_only"
    memory_extraction: bool = True
    memory_extraction_skip_external: bool = True
    auto_memory: bool = True
    repetition_guard: bool = True
    loop_guard_rules: bool = True
    loop_guard_state: bool = True
    loop_guard_llm: bool = True
    inline_tool_calls: bool = True
    edit_reindent: bool = True
    repetition_max_repeats: int = 4
    repetition_max_chars: int = 32_000
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    extra_body: dict[str, Any] | None = None
    effort: str | None = None
    engine: str = "auto"
    context_explicit: bool = False
    endpoint_fields_above_env: frozenset[str] = frozenset()
    endpoint_ranks: dict[str, float] = field(default_factory=dict, compare=False)   # base_url／model／api_key 生效值的來源順位（config.sources.RANK 的尺度）；模型池用它和 models.nodes.default 比高低
    endpoint_sources: dict[str, str] = field(default_factory=dict, compare=False)   # base_url／api_key／model／provider 的有效來源名稱（default/flag/env/user/...）
    provider: str = LOCAL_PROVIDER      # AGENT_PROVIDER 的原值（小寫）；是不是合法的 provider 由 model.pool 檢查
    base_url_explicit: bool = False     # OPENAI_BASE_URL 有設；雲端 provider 不採用它，只用來在啟動時說明它被略過
    base_url_from_flag: bool = False    # 位址來自 --base-url 旗標：雲端 provider 只認這個（settings 存的位址多半是本機服務）
    provider_from_settings: bool = False   # provider 來自 settings（/config set provider）而不是 AGENT_PROVIDER
    provider_explicit: bool = field(default=False, compare=False)  # AGENT_PROVIDER 在環境變數或 .env 有設（即使首次同步進 settings.json）
    restrict_project: bool = False    # 專案尚未受信任：/config 重新讀設定檔時也要拿掉專案的風險項目
    source_inputs: Any = field(default=None, repr=False)    # 啟動時的來源快照（.env 檔、真實環境變數、旗標；只含設定用的名稱），/config 用它重新解析來源
    resolved_values: dict[str, Any] = field(default_factory=dict, repr=False)    # 設定檔目前生效的值（設定鍵 → 值），/config reload 用它判斷哪些鍵被檔案改過

    @classmethod
    def from_env(cls) -> "Config":
        """Only the process environment and built-in defaults. Startup resolves every source (`from_resolved`)."""
        inputs = SourceInputs(real_env={k: v for k, v in os.environ.items() if k in SETTING_ENV_NAMES})
        cfg = cls.from_resolved(resolve_config_settings(inputs))
        cfg.source_inputs = inputs
        return cfg

    @classmethod
    def from_resolved(cls, resolved: Mapping[str, Resolved]) -> "Config":
        """`Config` from resolved settings, plus the facts about where the endpoint fields came from."""
        values: dict[str, Any] = {d.config_field: resolved[key].value for key, d in SETTING_DEFS.items()
                                  if key not in _NOT_CONFIG_FIELDS}
        base_url = resolved["base_url"]
        values.update(workdir=env_workdir(),
                      max_concurrent_model_calls=resolved["max_concurrent_model_calls"].value or None,
                      auto_memory=not resolved["disable_auto_memory"].value,
                      theme=resolved["theme"].value,
                      context_explicit=_context_explicit(resolved["context_tokens"]),
                      base_url_explicit=any(c.source in ENV_SOURCES for c in (
                          base_url.effective, *base_url.shadowed, *(c for c, _why in base_url.rejected))),
                      base_url_from_flag=base_url.source == "flag",
                      provider_from_settings=_written_in_settings(resolved["provider"]),
                      provider_explicit=any(c.source in ENV_SOURCES for c in (
                          resolved["provider"].effective, *resolved["provider"].shadowed)),
                      endpoint_ranks={k: effective_rank(resolved[k]) for k in ("base_url", "api_key", "model")},
                      endpoint_sources={k: resolved[k].source for k in ("base_url", "api_key", "model", "provider")},
                      endpoint_fields_above_env=frozenset(k for k in ("base_url", "api_key", "model")
                                                          if resolved[k].source == "flag" or _written_in_settings(resolved[k])))
        cfg = cls(**values)
        cfg.resolved_values = {key: resolved[key].value for key in CONFIG_SPECS}
        explicit_profile = explicit_profile_fields(resolved)
        apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile)
        recall_resolved = resolved.get("memory_recall")
        if recall_resolved is not None and recall_resolved.source == "default" and "memory_select" in explicit_profile:
            cfg.memory_recall = "llm" if cfg.memory_select else "index_only"
        else:
            cfg.memory_select = cfg.memory_recall != "index_only"
        return cfg


class ProfileRow(NamedTuple):
    local: Any
    frontier: Any
    env: str


PROFILE_REGISTRY: dict[str, ProfileRow] = {
    "repetition_guard": ProfileRow(True, False, "AGENT_REPETITION_GUARD"),
    "loop_guard_rules": ProfileRow(True, True, "AGENT_LOOP_GUARD_RULES"),
    "loop_guard_state": ProfileRow(True, True, "AGENT_LOOP_GUARD_STATE"),
    "loop_guard_llm": ProfileRow(True, True, "AGENT_LOOP_GUARD_LLM"),
    "task_reminder_turns": ProfileRow(3, 0, "AGENT_TASK_REMINDER_TURNS"),
    "inline_tool_calls": ProfileRow(True, False, "AGENT_INLINE_TOOL_CALLS"),
    "edit_reindent": ProfileRow(True, False, "AGENT_EDIT_REINDENT"),
    "compact_clear_tokens": ProfileRow(0, 0, "AGENT_COMPACT_CLEAR_TOKENS"),
    "compact_summary_tokens": ProfileRow(0, 0, "AGENT_COMPACT_SUMMARY_TOKENS"),
    "memory_select": ProfileRow(False, False, "AGENT_MEMORY_SELECT"),   # 本機也關：挑選請求跟主對話開頭不同，快取幫不上忙，每輪多一次冷的提示處理
}


def profile_guards(cfg: "Config") -> dict[str, Any]:
    return {"model_profile": cfg.model_profile, **{field: getattr(cfg, field) for field in PROFILE_REGISTRY}}


def apply_model_profile(cfg: "Config", requested: str, explicit: set[str]) -> None:
    cfg.model_profile = resolve_model_profile(requested, cfg.base_url, cfg.api_key, cfg.model,
                                              provider=getattr(cfg, "provider", ""))
    for field, row in PROFILE_REGISTRY.items():
        if field not in explicit:
            setattr(cfg, field, row.local if cfg.model_profile == "local" else row.frontier)


def compaction_for(cfg: Config, context_tokens: int | None = None) -> "CompactionConfig":
    from .compact import CompactionConfig

    window = cfg.context_tokens if context_tokens is None else context_tokens
    comp = CompactionConfig.for_window(window, cfg.compact_clear_tokens, cfg.compact_summary_tokens,
                                       clear_ratio=cfg.compact_clear_ratio,
                                       summary_ratio=cfg.compact_threshold,
                                       strategy=cfg.compaction_strategy,
                                       precompute_ratio=cfg.compact_precompute_ratio,
                                       swap_cap=cfg.compact_swap_cap_tokens,
                                       shard_min_tokens=cfg.compact_shard_min_tokens,
                                       user_messages_budget=cfg.compact_user_messages_budget)
    return replace(comp, keep_recent_turns=max(0, int(cfg.compact_keep_recent)))


_TRUE = ("1", "true", "yes", "on", "y", "開")
_FALSE = ("0", "false", "no", "off", "n", "關")


ConfigSpecKind = Literal["str", "int", "float", "bool", "json"]
THEME_NAMES = ("nebula", "sunset", "forest", "sakura")      # 和 penna.cli.theme.THEMES 一致（測試檢查）
# 跟著使用者走、不跟著專案走的設定：/settings 與 /config set 沒指定範圍時一律寫到使用者層 ~/.penna/settings.json
USER_SCOPE_KEYS = ("theme", "llm_judges_enabled")


_SECRET_BODY_KEYS = ("key", "token", "secret", "password", "passwd", "auth", "authorization", "credential")


def _reject_non_finite_json(obj: Any) -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"JSON 不可包含非有限浮點數 {obj!r}")
    elif isinstance(obj, dict):
        for v in obj.values():
            _reject_non_finite_json(v)
    elif isinstance(obj, list):
        for v in obj:
            _reject_non_finite_json(v)


def mask_extra_body(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if any(tok in kl for tok in _SECRET_BODY_KEYS) and isinstance(v, str) and v:
                out[k] = mask_api_key(v)
            else:
                out[k] = mask_extra_body(v)
        return out
    if isinstance(value, list):
        return [mask_extra_body(v) for v in value]
    return value


def _strict_json_constant(const: str) -> Any:
    raise ValueError(f"不允許非標準 JSON 常數 {const!r}")


@dataclass(frozen=True)
class ConfigSpec:
    key: str
    kind: ConfigSpecKind
    description: str
    choices: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    secret: bool = False
    allow_empty: bool = True
    optional: bool = False

    def coerce(self, raw: Any) -> Any:
        if self.optional and (raw is None or (isinstance(raw, str) and not raw.strip())):
            return None
        if self.kind == "json":
            try:
                val = json.loads(raw, parse_constant=_strict_json_constant) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, ValueError) as e:
                raise ValueError(f"{self.key} 需要合法 JSON 物件：{e}；收到 {raw!r}"
                                 "（Windows PowerShell 5.1 會去掉引號內的 \"，請寫成 '{\\\"mirostat\\\": 2}'）") from None
            if not isinstance(val, dict):
                raise ValueError(f"{self.key} 需要 JSON 物件，例如 {{\"mirostat\": 2}}，收到 {raw!r}")
            _reject_non_finite_json(val)
            return val
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            low = str(raw).strip().lower()
            if low in _TRUE:
                return True
            if low in _FALSE:
                return False
            raise ValueError(f"{self.key} 需要布林值（true/false、on/off、1/0），收到 {raw!r}")
        if self.kind in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError(f"{self.key} 需要數字，收到 {raw!r}")
            raw_str = str(raw).strip()
            if self.kind == "int":
                cleaned = raw_str.replace("_", "")
                if len(cleaned.lstrip("+-")) > 18:
                    raise ValueError(f"{self.key} 整數位數過長，收到 {raw!r}")
                try:
                    num: float = int(cleaned)
                except ValueError:
                    raise ValueError(f"{self.key} 需要整數，收到 {raw!r}") from None
            else:
                try:
                    num = float(raw_str)
                except ValueError:
                    raise ValueError(f"{self.key} 需要數字，收到 {raw!r}") from None
                if not math.isfinite(num):
                    raise ValueError(f"{self.key} 必須是有限數字，收到 {raw!r}")
            if self.min_value is not None and num < self.min_value:
                raise ValueError(f"{self.key} 不可小於 {self.min_value:g}")
            if self.max_value is not None and num > self.max_value:
                raise ValueError(f"{self.key} 不可大於 {self.max_value:g}")
            return num
        if self.key == "spinner_custom_frames":
            frames = validate_custom_frames(raw if isinstance(raw, (list, tuple)) else str(raw or ""))
            return ",".join(frames)
        val = "" if raw is None else str(raw).strip()
        if "\x00" in val:
            raise ValueError(f"{self.key} 不可包含 NUL 字元")
        if not val and not self.allow_empty:
            raise ValueError(f"{self.key} 不可為空")
        if self.key == "base_url":
            return normalize_base_url(val)
        if self.key == "permission_mode":
            return normalize_mode(val)
        if self.key == "trace_dir" and val:
            norm_td = val.replace("\\", "/")
            if ".." in norm_td.split("/"):
                raise ValueError(f"{self.key} 不可包含上層目錄穿越 '..'")
        if self.key in ("provider", "effort", "theme", "memory_recall", "thinking_display",
                        "thinking_visual", "spinner_preset"):
            val = val.lower()
        if self.choices and val not in self.choices:
            raise ValueError(f"{self.key} 必須是 {', '.join(self.choices)} 之一，收到 {val!r}")
        return val

    def format(self, value: Any) -> str:
        if self.secret:
            key = str(value or "")
            if not key or key == "local":
                return key or "(未設定)"
            return "****" if len(key) < _MIN_PARTIALLY_SHOWN_KEY_CHARS else f"{key[:3]}...{key[-4:]}"
        if self.kind == "bool":
            return "true" if value else "false"
        if value == "" or value is None:
            return "(未設定)"
        if self.kind == "json":
            return json.dumps(mask_extra_body(value) if self.key == "extra_body" else value, ensure_ascii=False)
        if self.key == "base_url":
            return mask_url_password(str(value))
        return str(value)


def _spec(key: str, kind: ConfigSpecKind, description: str, **kw: Any) -> tuple[str, ConfigSpec]:
    return key, ConfigSpec(key, kind, description, **kw)


CONFIG_SPECS: dict[str, ConfigSpec] = {key: spec for key, spec in [
    _spec("model", "str", "主模型名稱（留空＝向伺服器自動偵測）"),
    _spec("base_url", "str", "OpenAI 相容端點位址（只填主機:埠會自動補 /v1）", allow_empty=False),
    _spec("api_key", "str", "端點 API key", secret=True),
    _spec("provider", "str", "模型供應商：openai（本機或 OpenAI 相容端點）、anthropic、gemini、codex（下次啟動生效）",
          choices=PROVIDER_NAMES),
    _spec("temperature", "float", "取樣溫度", min_value=0.0, max_value=2.0),
    _spec("top_p", "float", "nucleus 取樣機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    _spec("top_k", "int", "只從機率最高的 k 個 token 取樣（0＝停用；留空＝伺服器預設）", min_value=0, optional=True),
    _spec("min_p", "float", "相對最高機率的最小機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0,
          optional=True),
    _spec("presence_penalty", "float", "已出現 token 的懲罰（留空＝伺服器預設）", min_value=-2.0, max_value=2.0,
          optional=True),
    _spec("repetition_penalty", "float", "重複 token 的乘法懲罰，1＝不懲罰（留空＝伺服器預設）", min_value=0.0,
          max_value=5.0, optional=True),
    _spec("max_tokens", "int", "單次回覆的最大輸出 token 數（留空＝伺服器預設）", min_value=1, optional=True),
    _spec("seed", "int", "取樣亂數種子（留空＝不固定）", optional=True),
    _spec("extra_body", "json", "原樣附加到請求的伺服器參數（JSON 物件，例如 {\"mirostat\": 2}）", optional=True),
    _spec("effort", "str", "模型推論程度（none/minimal/low/medium/high/xhigh/max；留空＝模型預設，視 provider 支援而定）",
          choices=EFFORT_VALUES, optional=True),
    _spec("max_turns", "int", "單次請求的最大輪數", min_value=1),
    _spec("max_query_tokens", "int", "單次請求（含子 agent）的 token 預算（0＝自動：模型視窗 × 100；沒有不限）", min_value=0),
    _spec("context_tokens", "int", "模型上下文視窗大小（tokens）", min_value=1024),
    _spec("compact_keep_recent", "int", "摘要壓縮時原樣保留的最近輪數", min_value=0, max_value=50),
    _spec("compact_threshold", "float", "上下文達可用視窗（扣掉輸出預留）多少比例時摘要壓縮", min_value=0.1, max_value=1.0),
    _spec("compact_clear_ratio", "float", "上下文達可用視窗（扣掉輸出預留）多少比例時清除較舊的工具輸出；precompute 策略下不單獨執行", min_value=0.05, max_value=1.0),
    _spec("compaction_strategy", "str", "壓縮策略：sync（預設，達門檻時同步摘要）或 precompute（先在背景寫好摘要，到門檻時直接換上）",
          choices=("sync", "precompute"), allow_empty=False),
    _spec("compact_precompute_ratio", "float", "precompute 策略：上下文達換手點的多少比例時開始在背景寫摘要",
          min_value=0.1, max_value=0.95),
    _spec("compact_swap_cap_tokens", "int", "precompute 策略：換手點的 token 上限（0＝不封頂）", min_value=0),
    _spec("compact_shard_min_tokens", "int", "precompute 策略：前綴達這個 token 數才分三路平行寫摘要，否則單一請求", min_value=0),
    _spec("compact_user_messages_budget", "int", "precompute 策略：摘要裡「所有使用者訊息」一節的 token 預算", min_value=500),
    _spec("language", "str", "回覆語言（留空＝關閉語言指示）"),
    _spec("permission_mode", "str", "權限模式（default、acceptEdits、plan、bypassPermissions、dontAsk、auto）"),
    _spec("memory_select", "bool", "相容開關：啟用記憶動態召回（建議改用 memory_recall）"),
    _spec("memory_recall", "str", "記憶召回模式：index_only（預設，僅靜態索引與豐富通知）、keyword（零模型成本關鍵字召回）、llm（分類器挑選）",
          choices=("index_only", "keyword", "llm"), allow_empty=False),
    _spec("memory_extraction", "bool", "在受信任互動會話中啟用背景記憶萃取（只寫入專案記憶層；預設開）"),
    _spec("memory_extraction_skip_external", "bool", "背景萃取遇到含 WebFetch、Browser 或 MCP 外部輸出的對話片段時自動跳過以防汙染（預設開）"),
    _spec("repetition_guard", "bool", "偵測並中止模型的重複迴圈輸出"),
    _spec("loop_guard_rules", "bool", "啟用迴圈守衛規則層（重複呼叫、週期循環與連續錯誤偵測；預設開）"),
    _spec("loop_guard_state", "bool", "啟用迴圈守衛狀態層（範圍感知讀檔帳本與交錯搜尋飽和偵測；預設開）"),
    _spec("loop_guard_llm", "bool", "啟用迴圈守衛語意層（長時間無進展時呼叫輔助 LLM 引導轉向，逾時放行；與 llm_judges_enabled 獨立；預設開）"),
    _spec("repetition_max_repeats", "int", "同一片段連續重複幾次視為迴圈", min_value=2, max_value=100),
    _spec("repetition_max_chars", "int", "單一頻道輸出字元上限（超過即中止）", min_value=1000),
    _spec("browser", "bool", "啟用瀏覽器工具（下次啟動生效）"),
    _spec("worktrees", "bool", "啟用任務 git worktree 隔離（下次啟動生效）"),
    _spec("classifier_model", "str", "auto 模式分類器模型（留空＝共用主模型；下次啟動生效）"),
    _spec("llm_judges_enabled", "bool", "允許 LLM 協助權限分類器與 prompt hook（預設關閉；只能在使用者設定開啟，專案設定只能關閉）"),
    _spec("theme", "str", "TUI 配色主題（nebula、sunset、forest、sakura；存在使用者層，環境變數 PENNA_THEME 優先）",
          choices=THEME_NAMES, optional=True),
    _spec("trace_dir", "str", "trace 放哪裡：user（~/.penna/projects/<專案>/traces）或 project（<專案>/.penna/traces）；"
          "下個對話生效", choices=TRACE_DIR_CHOICES),
    _spec("show_turn_telemetry", "bool", "主對話逐字稿每輪顯示耗時與 token 標頭（預設關，平時看底部狀態列）"),
    _spec("thinking_display", "str",
          "思考／推理顯示模式：hidden（隱藏）、collapsed（預設，單行折疊）、summary（精簡摘要）、full（完整展開）",
          choices=THINKING_DISPLAY_CHOICES, allow_empty=False),
    _spec("thinking_visual", "str",
          "思考動態樣式：spinner（預設，動態轉輪）或 minimal（靜態指示）",
          choices=THINKING_VISUAL_CHOICES, allow_empty=False),
    _spec("spinner_preset", "str",
          "思考轉輪預設集：star（預設）、braille、pulse 或 ascii",
          choices=SPINNER_PRESET_CHOICES, allow_empty=False),
    _spec("spinner_custom_frames", "str",
          "自訂轉輪影格（逗號分隔，顯示寬度必須一致且不可含變體選擇符；留空＝使用預設集）"),
    _spec("spinner_interval_ms", "int",
          "轉輪影格間隔毫秒（60..500，預設 100）",
          min_value=60, max_value=500),
    _spec("spinner_ping_pong", "bool",
          "轉輪影格來回擺盪（ping-pong；預設開）"),
    _spec("spinner_shimmer", "bool",
          "思考文字微光掃描效果（預設開；受 reduced motion 與 NO_COLOR 關閉）"),
    _spec("prefers_reduced_motion", "bool",
          "偏好減少動態效果（停用轉輪動畫與微光掃描；預設關）"),
]}

CONFIG_FIELD = {"permission_mode": "mode"}
SAMPLING_ENV_KEYS = ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "seed",
                     "extra_body", "effort")


def config_value(cfg: Any, key: str) -> Any:
    return getattr(cfg, CONFIG_FIELD.get(key, key), None)


# ---- 每個設定從哪些來源取值（ADR 0001）-----------------------------------------------------------
# 設定鍵 → 環境變數與讀法。優先順序本身在 config/sources.py（resolve）；這裡只回答「這個鍵有哪些來源可以給值」。

FLAG_NAMES: dict[str, str] = {"base_url": "--base-url", "model": "--model", "api_key": "--api-key",
                              "effort": "--effort", "permission_mode": "--mode"}
_NOT_CONFIG_FIELDS = ("model_profile", "disable_auto_memory", "max_concurrent_model_calls")   # 另外處理的來源鍵


def _text(raw: str) -> str:
    return raw.strip()


def _lower(raw: str) -> str:
    return raw.strip().lower()


def _int(raw: str) -> int:
    return int(raw.strip())


def _float(raw: str) -> float:
    return float(raw.strip())


def _bool(raw: str) -> bool:
    low = raw.strip().lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ValueError(f"需要布林值（true/false、on/off、1/0），收到 {raw!r}")


def _theme_name(raw: str) -> str:
    low = raw.strip().lower()
    if low not in THEME_NAMES:
        raise ValueError(f"{raw.strip()} 不是 {'、'.join(THEME_NAMES)} 之一")
    return low


def _field_default(name: str) -> Any:
    f = Config.__dataclass_fields__[name]
    return f.default if f.default is not MISSING else cast(Callable[[], Any], f.default_factory)()


def _default_of(name: str) -> Callable[[], Any]:
    return lambda: _field_default(name)


def _constant(value: Any) -> Callable[[], Any]:
    return lambda: value


def _by_type(sample: Any) -> Callable[[str], Any]:
    return {bool: _bool, int: _int, float: _float}.get(type(sample), _text)


def _build_setting_defs() -> dict[str, SettingDef]:
    defs: dict[str, SettingDef] = {}

    def add(key: str, env: str, parse: Callable[[str], Any], default: Callable[[], Any], **kw: Any) -> None:
        defs[key] = SettingDef(key, env, parse, default, **kw)

    def _spec_parse(key: str, fallback: Callable[[str], Any]) -> Callable[[str], Any]:
        spec = CONFIG_SPECS.get(key)
        return spec.coerce if spec is not None else fallback

    add("base_url", "OPENAI_BASE_URL", lambda raw: normalize_base_url(raw.strip()), _constant(DEFAULT_BASE_URL),
        local_only=True)
    add("api_key", "OPENAI_API_KEY", _text, _constant("local"), local_only=True)
    add("model", "AGENT_MODEL", _text, _constant(""))
    add("provider", "AGENT_PROVIDER", _spec_parse("provider", _lower), _constant(LOCAL_PROVIDER))
    add("temperature", "AGENT_TEMPERATURE", _spec_parse("temperature", _float), _constant(0.0))
    add("permission_mode", "AGENT_MODE", _spec_parse("permission_mode", _text), _constant("default"), field="mode")
    add("context_tokens", "AGENT_CONTEXT_TOKENS", _spec_parse("context_tokens", _int), lambda: int_constant("DEFAULT_CONTEXT_WINDOW"))
    add("max_turns", "AGENT_MAX_TURNS", _spec_parse("max_turns", _int), lambda: int_constant("DEFAULT_MAX_TURNS"))
    add("language", "AGENT_LANGUAGE", _text, _constant(DEFAULT_LANGUAGE), empty_ok=True)
    add("engine", "AGENT_ENGINE", _spec_parse("engine", _text), _constant("auto"))
    add("model_profile", "AGENT_MODEL_PROFILE", _spec_parse("model_profile", _text), _constant("auto"))
    add("max_concurrent_model_calls", "AGENT_MAX_CONCURRENT_MODEL_CALLS", _spec_parse("max_concurrent_model_calls", _int), _constant(0))
    add("disable_auto_memory", "PENNA_DISABLE_AUTO_MEMORY", _bool, _constant(False))
    add("theme", "PENNA_THEME", _theme_name, _constant(None))
    add("llm_judges_enabled", "", _bool, _constant(False))
    for key, env in _ENV_NAMES.items():
        add(key, env, _spec_parse(key, _by_type(_field_default(key))), _default_of(key))
    for key in SAMPLING_ENV_KEYS:
        add(key, f"AGENT_{key.upper()}", CONFIG_SPECS[key].coerce, _constant(None))
    for key, row in PROFILE_REGISTRY.items():
        add(key, row.env, _spec_parse(key, _bool if isinstance(row.local, bool) else _int), _constant(row.local))
    return defs


SETTING_DEFS: dict[str, SettingDef] = _build_setting_defs()
SETTING_KEYS: tuple[str, ...] = tuple(dict.fromkeys([*SETTING_DEFS, *CONFIG_SPECS]))     # CONFIG_SPECS 的 theme 只有設定檔
SETTING_ENV_NAMES = frozenset(d.env for d in SETTING_DEFS.values())


def _is_cloud_provider(provider: Resolved) -> bool:
    return provider.value in PROVIDER_NAMES and provider.value != LOCAL_PROVIDER


def resolve_config_settings(inputs: SourceInputs, layers: Mapping[str, Mapping[str, Any]] | None = None,
                            generated: Collection[str] = ()) -> dict[str, Resolved]:
    """One `Resolved` record (value, Effective Source, Shadowed Values) per setting key. `generated` = the setting
    keys whose User Scope value is a Generated Default (`Settings.generated_settings()`)."""
    return resolve_settings(SETTING_DEFS, SETTING_KEYS, inputs, layers, FLAG_NAMES, _is_cloud_provider,
                            generated=generated)


def collect_sources(loaded: LoadedEnv, injected_names: Iterable[str], flags: Mapping[str, Any]) -> SourceInputs:
    """The non-JSON sources of this start: `loaded` .env files, the real environment (os.environ without the names
    copied in from .env files, by this call chain or an earlier `load_env` in the process) and the CLI flags."""
    return SourceInputs.collect(SETTING_ENV_NAMES, loaded.dotenv, {*injected_names, *injected_env_names()}, flags)


def flags_from_args(args: Any) -> dict[str, Any]:
    flags: dict[str, Any] = {}
    if args.base_url:
        flags["base_url"] = normalize_base_url(args.base_url)
    if args.model:
        flags["model"] = args.model
    if args.api_key:
        flags["api_key"] = args.api_key
    if getattr(args, "effort", None) is not None:
        flags["effort"] = CONFIG_SPECS["effort"].coerce(args.effort)
    if args.mode:
        flags["permission_mode"] = args.mode
    return flags


def explicit_profile_fields(resolved: Mapping[str, Resolved]) -> set[str]:
    """Profile switches the user set somewhere (not the built-in default): the model profile must not override them."""
    return {f for f in PROFILE_REGISTRY if resolved[f].chosen}


def _written_in_settings(r: Resolved) -> bool:
    """A settings file holds this value because someone wrote it, not because Penna generated it (ADR 0002)."""
    return r.source in JSON_SOURCES and not r.generated


def _context_explicit(r: Resolved) -> bool:
    """The user chose a window: from a JSON file or flag, or an environment value that differs from the built-in
    default (the template .env writes the default itself, which must not stop the server's real window from being used).
    A Generated Default in the User file is not a choice."""
    if r.generated:
        return False
    return r.source in (*JSON_SOURCES, "flag") or (r.source != "default" and r.value != int_constant("DEFAULT_CONTEXT_WINDOW"))
