"""Runtime configuration loading, dotenv handling, and layered source resolution."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import MISSING, dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, Protocol
from urllib.parse import urlsplit

from penna.config.defaults import float_constant, int_constant
from penna.config.primitives import (
    DEFAULT_BASE_URL,
    DEFAULT_LANGUAGE,
    FALSE_VALUES,
    LOCAL_PROVIDER,
    PROVIDER_NAMES,
    TRUE_VALUES,
    USER_CONFIG_DIR_ENV,
    env_items,
    env_names,
    env_pop,
    env_present,
    env_raw,
    env_set,
    env_str,
    is_placeholder_api_key,
    normalize_base_url,
    penna_home,
    safe_home,
    user_config_dir,
    user_env_path,
    valid_env_name,
)
from penna.config.sources import (
    ENV_SOURCES,
    JSON_SOURCES,
    DotenvFile,
    Resolved,
    SettingDef,
    SourceInputs,
    effective_rank,
    resolve_settings,
)
from penna.config.specs import (
    CONFIG_FIELD,
    CONFIG_SPECS,
    SAMPLING_ENV_KEYS,
)
from penna.context.compact import CompactionConfig
from penna.context.session_layout import BUNDLE_WAL_NAME, RESERVED_PROJECT_DIRS
from penna.utils import project_paths
from penna.utils.file_lock import file_lock
from penna.utils.gitroot import git_repo_root
from penna.utils.private_files import PRIVATE_DIR_MODE, create_private_text
from penna.utils.temp_files import sibling_temp

_FRONTIER_MODEL = re.compile(r"^(?!gpt-oss)(gpt-|chatgpt|o\d+(-|$)|claude|gemini|grok)", re.IGNORECASE)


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
    host = (urlsplit(base_url or "").hostname or "").lower().rstrip(".")   # 完整網域名稱結尾的點不算
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        local_name = not host or host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal"))
        return "local" if local_name else "frontier"
    shared = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")   # CGNAT／Tailscale 的內網位址
    return "local" if ip.is_private or ip.is_loopback or ip.is_link_local or shared else "frontier"


PROJECT_KEY_MAX_CHARS = project_paths.PROJECT_KEY_MAX_CHARS
PROJECT_KEY_HASH_CHARS = project_paths.PROJECT_KEY_HASH_CHARS
legacy_path_key = project_paths.legacy_path_key
sanitize_path_key = project_paths.sanitize_path_key
user_project_dir = project_paths.user_project_dir
PROJECT_MIGRATION_LOCK_SECONDS = 10.0


def legacy_dirs(workdir: Path) -> list[Path]:
    """改名前的資料夾（~/.agent、專案的 .agent）還在的話列出來；penna 不再讀它們，也不搬不刪。
    設了 PENNA_HOME 就是你自己指定了位置，不再看 ~/.agent。"""
    found = [Path(workdir) / ".agent"]
    if not env_raw(USER_CONFIG_DIR_ENV):
        home = safe_home()
        if home is not None:
            found.insert(0, home / ".agent")
    return [d for d in dict.fromkeys(found) if d.is_dir()]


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
    """舊資料夾裡的每一次執行（對話存檔 <id>.jsonl、<id>.<名稱>.jsonl、<id>/session.jsonl，加上 traces/<id>/）
    都有 manifest.json，而且它記的 workdir 全都是 path 才算數。沒有任何執行（例如只有 memory/）、少一份 manifest、
    或有一份指向別的路徑，都不能證明歸屬。只看 ~/.penna 裡的紀錄，不信專案資料夾裡的檔案。"""
    want = _folded_path(path)
    traces = old / "traces"
    runs = {p.name.split(".")[0] for p in old.glob("*.jsonl")}
    if old.is_dir():
        runs |= {
            d.name
            for d in old.iterdir()
            if d.is_dir()
            and not d.name.startswith(".")
            and d.name not in RESERVED_PROJECT_DIRS
            and (d / BUNDLE_WAL_NAME).is_file()
        }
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


def traces_root(workdir: Path | str, trace_dir: str = "user") -> Path:
    """Return ``~/.penna/projects/<project_key>/traces``.

    The legacy ``trace_dir="project"`` parameter is accepted for config backward
    compatibility but no longer writes traces inside ``<workdir>/.penna/``.
    """
    _ = trace_dir
    return user_project_dir(workdir) / "traces"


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


def _write_private_env_bytes(path: Path, data: bytes) -> None:
    tmp = sibling_temp(path.parent, ".tmp")
    replaced = False
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            tmp.unlink(missing_ok=True)


def set_user_env_var(name: str, value: str, home: Path | None = None) -> Path:
    """Set one variable in ~/.penna/.env (Q21: a secret lives only in a Dotenv Source). The write is atomic and takes
    the file lock; every other line, comment and the line ending stay as they were; a missing file is created private
    with the header. Raises ValueError (never quoting the value) for a bad name or a value the file cannot hold."""
    if not valid_env_name(name):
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
        _write_private_env_bytes(path, "".join(out).encode("utf-8"))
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
        _write_private_env_bytes(path, "".join(kept).encode("utf-8"))
    if name in injected_env_names():
        env_pop(name, None)
        _INJECTED_ENV.pop(name, None)
    return True


def user_dotenv_file() -> DotenvFile | None:
    """~/.penna/.env as a Setting Source (every name it sets), or None when there is no such file."""
    path = user_env_path()
    try:
        return DotenvFile("user_env", str(path), _dotenv_values(str(path))) if path.is_file() else None
    except (UnicodeDecodeError, OSError, ValueError):          # 無法讀取或不是 UTF-8：當作沒有這個檔
        return None


PROJECT_ENV_DENIED_NAMES = frozenset({
    "AGENT_TRUST", "AGENT_WORKDIR", "AGENT_MODE", "PENNA_HOME", "PENNA_SHELL", "PENNA_BROWSER_PATH",
    "PENNA_MEMORY_PATH_OVERRIDE", "PENNA_DISABLE_AUTO_MEMORY",
    "AGENT_MEMORY_RECALL", "AGENT_MEMORY_EXTRACTION", "AGENT_MEMORY_EXTRACTION_SKIP_EXTERNAL",
    "SEARXNG_URL", "SEARXNG_BASE_URL", "BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY",
    "TAVILY_API_KEY", "EXA_API_KEY",
    "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS", "ZDOTDIR",
    "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "RIPGREP_CONFIG_PATH",
})
PROJECT_ENV_DENIED_PREFIXES = ("GIT_", "LD_", "DYLD_", "XDG_", "PYTHON", "NPM_CONFIG_", "PENNA_SEARCH_", "AGENT_SANDBOX_")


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
        if value is None or env_present(name):
            continue
        if check_denied and is_project_env_denied(name):
            ignored.add(name)
            continue
        try:
            env_set(name, value)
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
    if env_present(name) and name not in injected_env_names():
        return False
    env_set(name, value.strip())
    _INJECTED_ENV[name] = value.strip()
    return True


def injected_env_names() -> set[str]:
    """Names in os.environ that came from a .env file, not from the real environment: copied in by any earlier
    `load_env` call in this process and still holding the copied value. A second load sees them already set."""
    return {n for n, v in _INJECTED_ENV.items() if env_raw(n) == v and env_present(n)}


def load_env() -> LoadedEnv:
    """Copy .env values into os.environ (project .env first, then ~/.penna/.env, then the packaged one; a real
    variable always stays), and also return each file's own values so each can take its place in the source order."""
    try:
        from dotenv import dotenv_values, find_dotenv
    except ImportError:
        return LoadedEnv([], set())
    before = env_names()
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
        seen = env_names()
        try:
            if path == first and not _same_file(path, user_env) and not _same_file(path, package_env):
                ignored = _load_project_env(path, env_warnings)
                project |= env_names() - seen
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
    names = env_names() - before
    _INJECTED_ENV.update({n: env_raw(n) for n in names})
    return LoadedEnv(loaded, names, frozenset(project), ignored, tuple(files), tuple(unreadable), tuple(env_warnings))


_ENV_NAMES = {
    "max_query_tokens": "AGENT_MAX_QUERY_TOKENS", "instruction_max_chars": "AGENT_INSTRUCTION_MAX_CHARS",
    "task_list": "AGENT_TASK_LIST",
    "subagent_max_turns": "AGENT_SUBAGENT_MAX_TURNS", "browser": "AGENT_BROWSER", "browser_headless": "AGENT_BROWSER_HEADLESS",
    "worktrees": "AGENT_WORKTREES",
    "memory_recall": "AGENT_MEMORY_RECALL", "memory_extraction": "AGENT_MEMORY_EXTRACTION",
    "memory_extraction_skip_external": "AGENT_MEMORY_EXTRACTION_SKIP_EXTERNAL",
    "compact_keep_recent": "AGENT_COMPACT_KEEP_RECENT",
    "compact_threshold": "AGENT_COMPACT_THRESHOLD", "compact_clear_ratio": "AGENT_COMPACT_CLEAR_RATIO",
    "repetition_max_repeats": "AGENT_REPETITION_MAX_REPEATS", "repetition_max_chars": "AGENT_REPETITION_MAX_CHARS",
    "compaction_strategy": "AGENT_COMPACTION_STRATEGY", "compact_precompute_ratio": "AGENT_COMPACT_PRECOMPUTE_RATIO",
    "compact_swap_cap_tokens": "AGENT_COMPACT_SWAP_CAP_TOKENS", "compact_shard_min_tokens": "AGENT_COMPACT_SHARD_MIN_TOKENS",
    "compact_user_messages_budget": "AGENT_COMPACT_USER_MESSAGES_BUDGET",
    "trace_enabled": "PENNA_TRACE",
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
    "sandbox_backend": "AGENT_SANDBOX_BACKEND",
    "sandbox_allow_network": "AGENT_SANDBOX_ALLOW_NETWORK",
    "sandbox_allowed_domains": "AGENT_SANDBOX_ALLOWED_DOMAINS",
    "sandbox_docker_image": "AGENT_SANDBOX_DOCKER_IMAGE",
    "sandbox_wsl_distro": "AGENT_SANDBOX_WSL_DISTRO",
}


def env_workdir() -> Path:
    return Path(env_str("AGENT_WORKDIR", os.getcwd())).expanduser().resolve()


def _req_str(val: object, key: str) -> str:
    if isinstance(val, str):
        return val
    raise TypeError(f"resolved setting {key!r} expected str, got {type(val).__name__}")


def _req_bool(val: object, key: str) -> bool:
    if isinstance(val, bool):
        return val
    raise TypeError(f"resolved setting {key!r} expected bool, got {type(val).__name__}")


def _req_int(val: object, key: str) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    raise TypeError(f"resolved setting {key!r} expected int, got {type(val).__name__}")


def _req_float(val: object, key: str) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    raise TypeError(f"resolved setting {key!r} expected float, got {type(val).__name__}")


def _opt_str(val: object, key: str) -> str | None:
    if val is None or isinstance(val, str):
        return val
    raise TypeError(f"resolved setting {key!r} expected str | None, got {type(val).__name__}")


def _opt_int(val: object, key: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    raise TypeError(f"resolved setting {key!r} expected int | None, got {type(val).__name__}")


def _opt_float(val: object, key: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    raise TypeError(f"resolved setting {key!r} expected float | None, got {type(val).__name__}")


def _opt_dict(val: object, key: str) -> dict[str, object] | None:
    if val is None:
        return None
    if isinstance(val, dict):
        return {str(k): v for k, v in val.items()}
    raise TypeError(f"resolved setting {key!r} expected dict | None, got {type(val).__name__}")


def _pos_int_or_none(val: object, key: str) -> int | None:
    if val is None:
        return None
    num = _req_int(val, key)
    return num if num > 0 else None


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
    trace_enabled: bool = False
    trace_dir: str = "user"
    show_turn_telemetry: bool = False
    thinking_display: str = "collapsed"
    thinking_visual: str = "spinner"
    spinner_preset: str = "nib"
    spinner_custom_frames: str = ""
    spinner_interval_ms: int = 100
    spinner_ping_pong: bool = True
    spinner_shimmer: bool = True
    prefers_reduced_motion: bool = False
    sandbox_backend: str = "auto"
    sandbox_allow_network: bool = False
    sandbox_allowed_domains: str = ""
    sandbox_docker_image: str = "alpine:latest"
    sandbox_wsl_distro: str = ""
    task_reminder_turns: int = 3
    subagent_max_turns: int = 50
    browser: bool = True
    browser_headless: bool = True
    worktrees: bool = True
    language: str = DEFAULT_LANGUAGE
    model_profile: str = "local"
    llm_judges_enabled: bool = False
    compact_keep_recent: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_RECENT_TURNS"))
    compact_threshold: float = field(default_factory=lambda: float_constant("COMPACT_HARD_RATIO"))
    compact_clear_ratio: float = field(default_factory=lambda: float_constant("COMPACT_SOFT_RATIO"))
    compaction_strategy: str = "sync"           # "sync" (default) or "precompute"
    compact_precompute_ratio: float = field(default_factory=lambda: float_constant("COMPACT_PRECOMPUTE_RATIO"))
    compact_swap_cap_tokens: int = field(default_factory=lambda: int_constant("COMPACT_SWAP_CAP_TOKENS"))  # optional absolute cap on the Swap Point (0 = off)
    compact_shard_min_tokens: int = field(default_factory=lambda: int_constant("COMPACT_SHARD_MIN_TOKENS"))
    compact_user_messages_budget: int = field(default_factory=lambda: int_constant("COMPACT_USER_MESSAGES_BUDGET"))
    memory_select: bool = True
    memory_recall: str = "auto"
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
    extra_body: dict[str, object] | None = None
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
    source_inputs: SourceInputs | None = field(default=None, repr=False)    # 啟動時的來源快照（.env 檔、真實環境變數、旗標；只含設定用的名稱），/config 用它重新解析來源
    resolved_values: dict[str, object] = field(default_factory=dict, repr=False)    # 設定檔目前生效的值（設定鍵 → 值），/config reload 用它判斷哪些鍵被檔案改過

    @classmethod
    def from_env(cls) -> Config:
        """Only the process environment and built-in defaults. Startup resolves every source (`from_resolved`)."""
        inputs = SourceInputs(real_env={k: v for k, v in env_items() if k in SETTING_ENV_NAMES})
        cfg = cls.from_resolved(resolve_config_settings(inputs))
        cfg.source_inputs = inputs
        return cfg

    @classmethod
    def from_resolved(cls, resolved: Mapping[str, Resolved]) -> Config:
        """`Config` from resolved settings, plus the facts about where the endpoint fields came from."""
        base_url = resolved["base_url"]
        auto_mem_r = resolved["auto_memory"]
        disable_mem_r = resolved["disable_auto_memory"]
        if disable_mem_r.chosen and (not auto_mem_r.chosen or effective_rank(disable_mem_r) >= effective_rank(auto_mem_r)):
            auto_memory_val = not bool(disable_mem_r.value)
        else:
            auto_memory_val = bool(auto_mem_r.value)
        cfg = cls(
            base_url=_req_str(base_url.value, "base_url"),
            api_key=_req_str(resolved["api_key"].value, "api_key"),
            model=_req_str(resolved["model"].value, "model"),
            temperature=_req_float(resolved["temperature"].value, "temperature"),
            mode=_req_str(resolved["permission_mode"].value, "permission_mode"),
            workdir=env_workdir(),
            context_tokens=_req_int(resolved["context_tokens"].value, "context_tokens"),
            max_turns=_req_int(resolved["max_turns"].value, "max_turns"),
            max_concurrent_model_calls=_pos_int_or_none(
                resolved["max_concurrent_model_calls"].value, "max_concurrent_model_calls",
            ),
            compact_clear_tokens=_req_int(resolved["compact_clear_tokens"].value, "compact_clear_tokens"),
            compact_summary_tokens=_req_int(resolved["compact_summary_tokens"].value, "compact_summary_tokens"),
            max_query_tokens=_req_int(resolved["max_query_tokens"].value, "max_query_tokens"),
            instruction_max_chars=_req_int(resolved["instruction_max_chars"].value, "instruction_max_chars"),
            task_list=_req_str(resolved["task_list"].value, "task_list"),
            trace_enabled=_req_bool(resolved["trace_enabled"].value, "trace_enabled"),
            trace_dir=_req_str(resolved["trace_dir"].value, "trace_dir"),
            show_turn_telemetry=_req_bool(resolved["show_turn_telemetry"].value, "show_turn_telemetry"),
            thinking_display=_req_str(resolved["thinking_display"].value, "thinking_display"),
            thinking_visual=_req_str(resolved["thinking_visual"].value, "thinking_visual"),
            spinner_preset=_req_str(resolved["spinner_preset"].value, "spinner_preset"),
            spinner_custom_frames=_req_str(resolved["spinner_custom_frames"].value, "spinner_custom_frames"),
            spinner_interval_ms=_req_int(resolved["spinner_interval_ms"].value, "spinner_interval_ms"),
            spinner_ping_pong=_req_bool(resolved["spinner_ping_pong"].value, "spinner_ping_pong"),
            spinner_shimmer=_req_bool(resolved["spinner_shimmer"].value, "spinner_shimmer"),
            prefers_reduced_motion=_req_bool(resolved["prefers_reduced_motion"].value, "prefers_reduced_motion"),
            sandbox_backend=_req_str(resolved["sandbox_backend"].value, "sandbox_backend"),
            sandbox_allow_network=_req_bool(resolved["sandbox_allow_network"].value, "sandbox_allow_network"),
            sandbox_allowed_domains=_req_str(resolved["sandbox_allowed_domains"].value, "sandbox_allowed_domains"),
            sandbox_docker_image=_req_str(resolved["sandbox_docker_image"].value, "sandbox_docker_image"),
            sandbox_wsl_distro=_req_str(resolved["sandbox_wsl_distro"].value, "sandbox_wsl_distro"),
            task_reminder_turns=_req_int(resolved["task_reminder_turns"].value, "task_reminder_turns"),
            subagent_max_turns=_req_int(resolved["subagent_max_turns"].value, "subagent_max_turns"),
            browser=_req_bool(resolved["browser"].value, "browser"),
            browser_headless=_req_bool(resolved["browser_headless"].value, "browser_headless"),
            worktrees=_req_bool(resolved["worktrees"].value, "worktrees"),
            language=_req_str(resolved["language"].value, "language"),
            llm_judges_enabled=_req_bool(resolved["llm_judges_enabled"].value, "llm_judges_enabled"),
            compact_keep_recent=_req_int(resolved["compact_keep_recent"].value, "compact_keep_recent"),
            compact_threshold=_req_float(resolved["compact_threshold"].value, "compact_threshold"),
            compact_clear_ratio=_req_float(resolved["compact_clear_ratio"].value, "compact_clear_ratio"),
            compaction_strategy=_req_str(resolved["compaction_strategy"].value, "compaction_strategy"),
            compact_precompute_ratio=_req_float(
                resolved["compact_precompute_ratio"].value, "compact_precompute_ratio",
            ),
            compact_swap_cap_tokens=_req_int(resolved["compact_swap_cap_tokens"].value, "compact_swap_cap_tokens"),
            compact_shard_min_tokens=_req_int(resolved["compact_shard_min_tokens"].value, "compact_shard_min_tokens"),
            compact_user_messages_budget=_req_int(
                resolved["compact_user_messages_budget"].value, "compact_user_messages_budget",
            ),
            memory_select=_req_bool(resolved["memory_select"].value, "memory_select"),
            memory_recall=_req_str(resolved["memory_recall"].value, "memory_recall"),
            memory_extraction=_req_bool(resolved["memory_extraction"].value, "memory_extraction"),
            memory_extraction_skip_external=_req_bool(
                resolved["memory_extraction_skip_external"].value, "memory_extraction_skip_external",
            ),
            auto_memory=auto_memory_val,
            repetition_guard=_req_bool(resolved["repetition_guard"].value, "repetition_guard"),
            loop_guard_rules=_req_bool(resolved["loop_guard_rules"].value, "loop_guard_rules"),
            loop_guard_state=_req_bool(resolved["loop_guard_state"].value, "loop_guard_state"),
            loop_guard_llm=_req_bool(resolved["loop_guard_llm"].value, "loop_guard_llm"),
            inline_tool_calls=_req_bool(resolved["inline_tool_calls"].value, "inline_tool_calls"),
            edit_reindent=_req_bool(resolved["edit_reindent"].value, "edit_reindent"),
            repetition_max_repeats=_req_int(resolved["repetition_max_repeats"].value, "repetition_max_repeats"),
            repetition_max_chars=_req_int(resolved["repetition_max_chars"].value, "repetition_max_chars"),
            top_p=_opt_float(resolved["top_p"].value, "top_p"),
            top_k=_opt_int(resolved["top_k"].value, "top_k"),
            min_p=_opt_float(resolved["min_p"].value, "min_p"),
            presence_penalty=_opt_float(resolved["presence_penalty"].value, "presence_penalty"),
            repetition_penalty=_opt_float(resolved["repetition_penalty"].value, "repetition_penalty"),
            max_tokens=_opt_int(resolved["max_tokens"].value, "max_tokens"),
            seed=_opt_int(resolved["seed"].value, "seed"),
            extra_body=_opt_dict(resolved["extra_body"].value, "extra_body"),
            effort=_opt_str(resolved["effort"].value, "effort"),
            engine=_req_str(resolved["engine"].value, "engine"),
            provider=_req_str(resolved["provider"].value, "provider"),
            context_explicit=_context_explicit(resolved["context_tokens"]),
            base_url_explicit=any(c.source in ENV_SOURCES for c in (
                base_url.effective, *base_url.shadowed, *(c for c, _why in base_url.rejected))),
            base_url_from_flag=base_url.source == "flag",
            provider_from_settings=_written_in_settings(resolved["provider"]),
            provider_explicit=any(c.source in ENV_SOURCES for c in (
                resolved["provider"].effective, *resolved["provider"].shadowed)),
            endpoint_ranks={k: effective_rank(resolved[k]) for k in ("base_url", "api_key", "model")},
            endpoint_sources={k: resolved[k].source for k in ("base_url", "api_key", "model", "provider")},
            endpoint_fields_above_env=frozenset(
                k for k in ("base_url", "api_key", "model")
                if resolved[k].source == "flag" or _written_in_settings(resolved[k])
            ),
        )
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
    local: bool | int
    frontier: bool | int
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


def _get_profile_field(cfg: Config, name: str) -> bool | int:
    if name == "repetition_guard":
        return cfg.repetition_guard
    if name == "loop_guard_rules":
        return cfg.loop_guard_rules
    if name == "loop_guard_state":
        return cfg.loop_guard_state
    if name == "loop_guard_llm":
        return cfg.loop_guard_llm
    if name == "task_reminder_turns":
        return cfg.task_reminder_turns
    if name == "inline_tool_calls":
        return cfg.inline_tool_calls
    if name == "edit_reindent":
        return cfg.edit_reindent
    if name == "compact_clear_tokens":
        return cfg.compact_clear_tokens
    if name == "compact_summary_tokens":
        return cfg.compact_summary_tokens
    if name == "memory_select":
        return cfg.memory_select
    raise KeyError(name)


def _set_profile_field(cfg: Config, name: str, value: bool | int) -> None:
    if name == "repetition_guard":
        cfg.repetition_guard = bool(value)
    elif name == "loop_guard_rules":
        cfg.loop_guard_rules = bool(value)
    elif name == "loop_guard_state":
        cfg.loop_guard_state = bool(value)
    elif name == "loop_guard_llm":
        cfg.loop_guard_llm = bool(value)
    elif name == "task_reminder_turns":
        cfg.task_reminder_turns = int(value)
    elif name == "inline_tool_calls":
        cfg.inline_tool_calls = bool(value)
    elif name == "edit_reindent":
        cfg.edit_reindent = bool(value)
    elif name == "compact_clear_tokens":
        cfg.compact_clear_tokens = int(value)
    elif name == "compact_summary_tokens":
        cfg.compact_summary_tokens = int(value)
    elif name == "memory_select":
        cfg.memory_select = bool(value)
    else:
        raise KeyError(name)


def profile_guards(cfg: Config) -> dict[str, str | int | bool]:
    out: dict[str, str | int | bool] = {"model_profile": cfg.model_profile}
    for name in PROFILE_REGISTRY:
        out[name] = _get_profile_field(cfg, name)
    return out


def apply_model_profile(cfg: Config, requested: str, explicit: set[str]) -> None:
    cfg.model_profile = resolve_model_profile(requested, cfg.base_url, cfg.api_key, cfg.model,
                                              provider=cfg.provider)
    for name, row in PROFILE_REGISTRY.items():
        if name not in explicit:
            _set_profile_field(cfg, name, row.local if cfg.model_profile == "local" else row.frontier)


def compaction_for(cfg: Config, context_tokens: int | None = None) -> CompactionConfig:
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


# 跟著使用者走、不跟著專案走的設定：/settings 與 /config set 沒指定範圍時一律寫到使用者層 ~/.penna/settings.json
USER_SCOPE_KEYS = ("llm_judges_enabled",)


def config_value(cfg: Config, key: str) -> object:
    return cfg.__dict__.get(CONFIG_FIELD.get(key, key))


# ---- 每個設定從哪些來源取值 ----------------------------------------------------------------------
# 設定鍵 → 環境變數與讀法。優先順序本身在 config/sources.py（resolve）；這裡只回答「這個鍵有哪些來源可以給值」。

FLAG_NAMES: dict[str, str] = {"base_url": "--base-url", "model": "--model", "api_key": "--api-key",
                              "effort": "--effort", "permission_mode": "--mode", "trace_enabled": "--trace"}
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
    if low in TRUE_VALUES:
        return True
    if low in FALSE_VALUES:
        return False
    raise ValueError(f"需要布林值（true/false、on/off、1/0），收到 {raw!r}")


def _field_default(name: str) -> object:
    f = Config.__dataclass_fields__[name]
    if f.default is not MISSING:
        return f.default
    factory = f.default_factory
    if callable(factory):
        return factory()
    raise ValueError(f"Config field {name!r} has no default or default_factory")


def _default_of(name: str) -> Callable[[], object]:
    return lambda: _field_default(name)


def _constant(value: object) -> Callable[[], object]:
    return lambda: value


def _by_type(sample: object) -> Callable[[str], object]:
    parsers: dict[type[object], Callable[[str], object]] = {bool: _bool, int: _int, float: _float}
    return parsers.get(type(sample), _text)


def _build_setting_defs() -> dict[str, SettingDef]:
    defs: dict[str, SettingDef] = {}

    def add(
        key: str,
        env: str,
        parse: Callable[[str], object],
        default: Callable[[], object],
        *,
        field: str = "",
        empty_ok: bool = False,
        local_only: bool = False,
    ) -> None:
        defs[key] = SettingDef(key, env, parse, default, field=field, empty_ok=empty_ok, local_only=local_only)

    def _spec_parse(key: str, fallback: Callable[[str], object]) -> Callable[[str], object]:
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
    add("auto_memory", "", _bool, _constant(True))
    add("disable_auto_memory", "PENNA_DISABLE_AUTO_MEMORY", _bool, _constant(False))
    add("llm_judges_enabled", "", _bool, _constant(False))
    for key, env in _ENV_NAMES.items():
        add(key, env, _spec_parse(key, _by_type(_field_default(key))), _default_of(key))
    for key in SAMPLING_ENV_KEYS:
        add(key, f"AGENT_{key.upper()}", CONFIG_SPECS[key].coerce, _constant(None))
    for key, row in PROFILE_REGISTRY.items():
        add(key, row.env, _spec_parse(key, _bool if isinstance(row.local, bool) else _int), _constant(row.local))
    return defs


SEARCH_ENV_NAMES = frozenset({
    "PENNA_SEARCH_PROVIDER",
    "PENNA_SEARCH_BASE_URL",
    "PENNA_SEARCH_API_KEY",
    "PENNA_SEARCH_TIMEOUT",
    "SEARXNG_URL",
    "SEARXNG_BASE_URL",
    "BRAVE_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "TAVILY_API_KEY",
    "EXA_API_KEY",
})

SETTING_DEFS: dict[str, SettingDef] = _build_setting_defs()
SETTING_KEYS: tuple[str, ...] = tuple(dict.fromkeys([*SETTING_DEFS, *CONFIG_SPECS]))
SETTING_ENV_NAMES = frozenset(d.env for d in SETTING_DEFS.values()) | {"AGENT_TRACE"} | SEARCH_ENV_NAMES


def _with_trace_env_alias(inputs: SourceInputs) -> SourceInputs:
    def _alias(mapping: Mapping[str, str]) -> dict[str, str] | None:
        if "AGENT_TRACE" not in mapping or str(mapping.get("PENNA_TRACE") or "").strip():
            return None
        out = dict(mapping)
        out["PENNA_TRACE"] = mapping["AGENT_TRACE"]
        return out

    new_real = _alias(inputs.real_env)
    new_dotenv: list[DotenvFile] = []
    dotenv_changed = False
    for f in inputs.dotenv:
        aliased = _alias(f.values)
        if aliased is not None:
            dotenv_changed = True
            new_dotenv.append(DotenvFile(f.source, f.path, aliased))
        else:
            new_dotenv.append(f)
    if new_real is None and not dotenv_changed:
        return inputs
    return SourceInputs(
        real_env=new_real if new_real is not None else inputs.real_env,
        dotenv=tuple(new_dotenv) if dotenv_changed else inputs.dotenv,
        flags=inputs.flags,
    )


def _is_cloud_provider(provider: Resolved) -> bool:
    return provider.value in PROVIDER_NAMES and provider.value != LOCAL_PROVIDER


def resolve_config_settings(inputs: SourceInputs, layers: Mapping[str, Mapping[str, object]] | None = None,
                            generated: Collection[str] = ()) -> dict[str, Resolved]:
    """One `Resolved` record (value, Effective Source, Shadowed Values) per setting key. `generated` = the setting
    keys whose User Scope value is a Generated Default (`Settings.generated_settings()`)."""
    return resolve_settings(SETTING_DEFS, SETTING_KEYS, _with_trace_env_alias(inputs), layers, FLAG_NAMES, _is_cloud_provider,
                            generated=generated)


def collect_sources(loaded: LoadedEnv, injected_names: Iterable[str], flags: Mapping[str, object]) -> SourceInputs:
    """The non-JSON sources of this start: `loaded` .env files, the real environment (os.environ without the names
    copied in from .env files, by this call chain or an earlier `load_env` in the process) and the CLI flags."""
    return SourceInputs.collect(SETTING_ENV_NAMES, loaded.dotenv, {*injected_names, *injected_env_names()}, flags)


_PROVIDER_URL_ENV: dict[str, tuple[str, ...]] = {
    "searxng": ("SEARXNG_URL", "SEARXNG_BASE_URL"),
}
_PROVIDER_KEY_ENV: dict[str, tuple[str, ...]] = {
    "brave": ("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY"),
    "tavily": ("TAVILY_API_KEY",),
    "exa": ("EXA_API_KEY",),
}
_PROVIDER_DETECT_ENV: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("searxng", ("SEARXNG_URL", "SEARXNG_BASE_URL")),
    ("brave", ("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY")),
    ("tavily", ("TAVILY_API_KEY",)),
    ("exa", ("EXA_API_KEY",)),
)


def _lookup_env_value(mapping: Mapping[str, str], names: Iterable[str], blocked: Collection[str]) -> str:
    blocked_upper = {n.upper() for n in blocked}
    for name in names:
        if name.upper() in blocked_upper:
            continue
        val = str(mapping.get(name) or "").strip()
        if val:
            return val
    return ""


def _user_env_maps(
    inputs: SourceInputs | None,
    project_env_names: Collection[str],
) -> tuple[dict[str, str], dict[str, str], bool]:
    blocked = {n.upper() for n in project_env_names}
    if inputs is not None:
        real = {k.upper(): v for k, v in inputs.real_env.items() if k.upper() not in blocked}
        user_env: dict[str, str] = {}
        has_user_env = False
        for f in inputs.dotenv:
            if f.source == "user_env":
                has_user_env = True
                user_env.update({k.upper(): v for k, v in f.values.items()})
        return real, user_env, has_user_env
    injected = {n.upper() for n in injected_env_names()}
    real = {
        k.upper(): v
        for k, v in env_items()
        if k.upper() not in injected and k.upper() not in blocked
    }
    uf = user_dotenv_file()
    user_env = {k.upper(): v for k, v in uf.values.items()} if uf is not None else {}
    return real, user_env, True


def _resolve_custom_env_var(
    name: str,
    real: Mapping[str, str],
    user_env: Mapping[str, str],
    project_env_names: Collection[str],
    *,
    user_env_loaded: bool = False,
) -> str:
    upper = name.strip().upper()
    if not upper or upper in {n.upper() for n in project_env_names}:
        return ""
    val = str(real.get(upper) or "").strip()
    if val:
        return val
    val = str(user_env.get(upper) or "").strip()
    if val:
        return val
    injected = {n.upper() for n in injected_env_names()}
    if upper not in injected:
        raw = env_raw(name.strip()) or env_raw(upper) or ""
        if raw.strip():
            return raw.strip()
    if not user_env_loaded:
        uf = user_dotenv_file()
        if uf is not None:
            raw = uf.values.get(upper) or uf.values.get(name.strip()) or ""
            if raw.strip():
                return raw.strip()
    return ""


@dataclass(frozen=True)
class WebSearchSettings:
    provider: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    api_key_env: str = ""
    timeout_s: float = 15.0

    @property
    def is_configured(self) -> bool:
        return bool(self.provider)


def resolve_web_search_settings(
    settings_ws: WebSearchSettings,
    inputs: SourceInputs | None = None,
    *,
    project_env_names: Collection[str] = (),
) -> tuple[WebSearchSettings, list[str]]:
    """Resolve user-scope WebSearch settings from real env > user JSON > ~/.penna/.env.

    Project settings, local settings, and project .env files are strictly excluded.
    """
    errors: list[str] = []
    real, user_env, user_env_loaded = _user_env_maps(inputs, project_env_names)

    provider = (
        _lookup_env_value(real, ("PENNA_SEARCH_PROVIDER",), project_env_names).lower()
        or str(getattr(settings_ws, "provider", "") or "").strip().lower()
        or _lookup_env_value(user_env, ("PENNA_SEARCH_PROVIDER",), project_env_names).lower()
    )
    if not provider:
        detected = [
            name
            for name, env_names in _PROVIDER_DETECT_ENV
            if _lookup_env_value(real, env_names, project_env_names)
            or _lookup_env_value(user_env, env_names, project_env_names)
        ]
        if len(detected) > 1:
            errors.append(
                f"偵測到多個搜尋供應商環境變數（{', '.join(detected)}）；請設定 PENNA_SEARCH_PROVIDER 或 ~/.penna/settings.json 的 webSearch.provider"
            )
            return WebSearchSettings(), errors
        if len(detected) == 1:
            provider = detected[0]

    if not provider:
        return WebSearchSettings(), errors

    url_envs = ("PENNA_SEARCH_BASE_URL", *_PROVIDER_URL_ENV.get(provider, ()))
    base_url = (
        _lookup_env_value(real, url_envs, project_env_names)
        or str(getattr(settings_ws, "base_url", "") or "").strip()
        or _lookup_env_value(user_env, url_envs, project_env_names)
    )

    key_envs = ("PENNA_SEARCH_API_KEY", *_PROVIDER_KEY_ENV.get(provider, ()))
    json_key = str(getattr(settings_ws, "api_key", "") or "").strip()
    json_key_env = str(getattr(settings_ws, "api_key_env", "") or "").strip()
    if not json_key and json_key_env:
        json_key = _resolve_custom_env_var(
            json_key_env,
            real,
            user_env,
            project_env_names,
            user_env_loaded=user_env_loaded,
        )
        if not json_key:
            errors.append(f"webSearch.api_key_env 指到的使用者環境變數 {json_key_env} 沒有設定")

    api_key = (
        _lookup_env_value(real, key_envs, project_env_names)
        or json_key
        or _lookup_env_value(user_env, key_envs, project_env_names)
    )

    timeout_s = float(getattr(settings_ws, "timeout_s", 15.0) or 15.0)
    raw_timeout = (
        _lookup_env_value(real, ("PENNA_SEARCH_TIMEOUT",), project_env_names)
        or _lookup_env_value(user_env, ("PENNA_SEARCH_TIMEOUT",), project_env_names)
    )
    if raw_timeout:
        try:
            parsed_timeout = float(raw_timeout)
        except ValueError:
            errors.append(f"PENNA_SEARCH_TIMEOUT 必須是數字，收到 {raw_timeout!r}")
        else:
            if parsed_timeout > 0:
                timeout_s = parsed_timeout
            else:
                errors.append(f"PENNA_SEARCH_TIMEOUT 必須大於 0，收到 {raw_timeout!r}")

    return WebSearchSettings(
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        api_key_env=json_key_env,
        timeout_s=timeout_s,
    ), errors


class _FlagsArgs(Protocol):
    base_url: str | None
    model: str | None
    api_key: str | None
    mode: str | None


def flags_from_args(args: _FlagsArgs) -> dict[str, object]:
    flags: dict[str, object] = {}
    if args.base_url:
        flags["base_url"] = normalize_base_url(args.base_url)
    if args.model:
        flags["model"] = args.model
    if args.api_key:
        flags["api_key"] = args.api_key
    effort = getattr(args, "effort", None)
    if effort is not None:
        flags["effort"] = CONFIG_SPECS["effort"].coerce(effort)
    if args.mode:
        flags["permission_mode"] = args.mode
    if getattr(args, "trace", False):
        flags["trace_enabled"] = True
    return flags


def explicit_profile_fields(resolved: Mapping[str, Resolved]) -> set[str]:
    """Profile switches the user set somewhere (not the built-in default): the model profile must not override them."""
    return {f for f in PROFILE_REGISTRY if resolved[f].chosen}


def _written_in_settings(r: Resolved) -> bool:
    """A settings file holds this value because someone wrote it, not because Penna generated it."""
    return r.source in JSON_SOURCES and not r.generated


def _context_explicit(r: Resolved) -> bool:
    """The user chose a window: from a JSON file or flag, or an environment value that differs from the built-in
    default (the template .env writes the default itself, which must not stop the server's real window from being used).
    A Generated Default in the User file is not a choice."""
    if r.generated:
        return False
    return r.source in (*JSON_SOURCES, "flag") or (r.source != "default" and r.value != int_constant("DEFAULT_CONTEXT_WINDOW"))
