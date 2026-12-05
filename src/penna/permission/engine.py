"""權限治理：給每個工具呼叫 allow / ask / deny。

規則格式（寫在 settings.json 的 permissions.allow / ask / deny）：
  Bash                     所有 Bash 指令
  Bash(npm run test:*)     前綴比對（:* 結尾）
  Bash(git status)         完整比對；可用 * 萬用字元
  Read(src/**)  Edit(*.md) 路徑 glob；Read 規則也套用到 Glob/Grep，Edit 規則套用到 Write/Edit
                           //abs 為絕對路徑、~/ 為家目錄、其他相對於工作目錄；不含 / 的樣式比對任意層的檔名
  WebFetch(domain:x.com)   網域（含子網域）
  其他工具名稱             整個工具

判定順序：deny 規則 → 硬拒絕清單 → 工具自帶放行 → plan 模式擋非唯讀 → ask 規則 → 自動記憶資料夾 → allow 規則（含本次對話記住的）
          → 權限模式（bypassPermissions / dontAsk）→ 各類工具預設 → auto 模式的分類器。
Bash 複合指令（&& ; | ||）會拆段：deny/ask 任一段命中即生效，allow 需每一段都被允許。

六種模式（MODES，說明見 MODE_LABELS）：
  default            標準互動模式，使用者逐一批准
  acceptEdits        工作區內的檔案編輯自動批准（.git、.agent（worktrees 與 plans 除外）、.env、AGENTS.md 仍提示），其他變更操作仍提示
  plan               唯讀，所有變更操作被擋下
  bypassPermissions  一切允許、不詢問（deny 規則、硬拒絕清單仍生效，合併 worktree 仍要確認）；僅內部／測試用
  dontAsk            全部允許、不提示使用者，但每次仍發出 PermissionDecision 記錄
  auto               本來要詢問的呼叫交給對話分類器（LLM）決定；失敗或回 ASK 就退回詢問
規則層永遠優先於模式；合併 worktree（NO_ALWAYS_KINDS）在任何模式下都要使用者親自確認。
自動記憶資料夾（見 context/memory.py）：Read、Glob、Grep、Write、Edit 的目標通過 validate_memory_path 的三層驗證就不詢問，
並且不算受保護的檔案（它在 ~/.penna 底下，否則會被當成使用者設定資料夾）；字面上在資料夾裡卻驗證失敗（.. 或指向外面的連結）就拒絕。
資料夾裡的 .env、.git、.agent、AGENTS.md 這類名稱仍走一般判定；Bash 碰到資料夾仍照 Bash 的規則（擋寫入 ~/.penna）。
讀取 .env 或 .env.*（Read／Grep 指向它，或 Bash 指令提到它；.env.example、.env.sample、.env.template 除外）
和修改受保護的檔案一樣：「一律允許」與 auto 分類器都不涵蓋，bypassPermissions 與 dontAsk 照舊放行。
"""

from __future__ import annotations

import fnmatch
import itertools
import os
import re
import shlex
import socket
import sys
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path, PurePath, PurePosixPath
from typing import Callable, Literal, Protocol

from ..context.config import USER_CONFIG_DIR_ENV, USER_CONFIG_DIR_NAME, user_config_dir
from ..context.memory import MemoryLayout, PathTraversalError, memory_target
from ..context.project import guard_root
from ..tools.base import Tool, is_secret_env_name
from ..tools.web import url_host
from .bash_policy import (
    DENY_PATTERNS,
    _ASSIGNMENT,
    _bash_spec_matches,
    _command_name,
    _looks_like_path,
    bash_outside_paths,
    bash_segments,
    command_index,
    exact_only,
    exact_rule_spec,
    is_read_only_bash,
    known_test_command,
    plain_test_args,
    prefix_rule_covers,
    runs_never_always,
    runs_other_commands,
    split_words,
)
from .modes import MODE_ALIASES, MODES

Verdict = Literal["allow", "ask", "deny"]
NO_ALWAYS_KINDS = {"git_merge"}
MODE_LABELS: dict[str, str] = {
    "default": "標準互動模式。使用者逐一批准每個操作。",
    "acceptEdits": "檔案編輯自動批准（.git、.agent（worktrees 與 plans 除外）、.env、AGENTS.md 除外）；其他所有變更操作需提示。",
    "plan": "唯讀。所有變更操作被阻擋。",
    "bypassPermissions": "一切允許。不檢查。僅內部/測試用。",
    "dontAsk": "全部允許，但仍記錄。不提示使用者。",
    "auto": "對話分類器（LLM）決定允許/拒絕。",
}
MODE_ORDER = ("bypassPermissions", "dontAsk", "auto", "acceptEdits", "default", "plan")
RULE_RX = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*(?:\((.*)\))?\s*$", re.S)


def mode_table() -> str:
    """六種模式一行一行的說明，順序固定。"""
    return "\n".join(f"{m:<18} {MODE_LABELS[m]}" for m in MODE_ORDER)


def normalize_mode(mode: str) -> str:
    mode = MODE_ALIASES.get(mode, mode)
    if mode not in MODES:
        raise ValueError(f"unknown permission mode {mode!r}; choose from {', '.join(MODES)}")
    return mode



# 只用來比對 Read 規則的替身（不會被執行）
READ_PROBE = Tool("Read", "", {}, run=None, kind="read", read_only=True, path_arg="file_path")

RULE_SOURCES = ("managed", "user", "project", "local", "cli", "session")   # 規則來自哪一層（"" = 沒記錄）


@dataclass(frozen=True)
class Rule:
    tool: str
    spec: str | None = None
    source: str = field(default="", compare=False)   # 只給人看（/permissions、拒絕訊息）；不參與相等與去重

    def __str__(self) -> str:
        return self.tool if self.spec is None else f"{self.tool}({self.spec})"

    def labeled(self) -> str:
        """規則加上來源，給要顯示的訊息用：Bash(rm *)（來自 managed）；沒記來源就只有規則。"""
        return f"{self}（來自 {self.source}）" if self.source else str(self)


def parse_rule(text: str, source: str = "") -> Rule:
    m = RULE_RX.match(text)
    if not m:
        raise ValueError(f"bad permission rule: {text!r}")
    spec = m.group(2)
    return Rule(m.group(1), spec.strip() if spec is not None and spec.strip() not in ("", "*") else None, source)


@dataclass
class Decision:
    verdict: Verdict
    reason: str = ""
    source: str = ""
    record: bool = False


CASE_INSENSITIVE_PATHS = sys.platform in ("win32", "darwin")
_EXTENDED_PREFIX = re.compile(r"^\\\\[?.]\\(?:(UNC)\\|(?=[A-Za-z]:))", re.IGNORECASE)
_ADMIN_SHARE = re.compile(r"^\\\\([^\\]+)\\([A-Za-z])\$(?=\\|$)")


def _local_computer_names() -> frozenset[str]:
    names = {"localhost", "127.0.0.1", socket.gethostname().lower(), os.environ.get("COMPUTERNAME", "").lower()}
    return frozenset(names - {""})


def _without_stream_and_trailing_dots(part: str) -> str:
    return part.split(":")[0].rstrip(" .")


def canonical_target(path: Path) -> Path:
    if os.name != "nt":
        return path
    text = str(path)
    if prefix := _EXTENDED_PREFIX.match(text):
        text = ("\\\\" if prefix.group(1) else "") + text[prefix.end():]
    if (share := _ADMIN_SHARE.match(text)) and share.group(1).lower() in _local_computer_names():
        text = f"{share.group(2)}:" + text[share.end():]
    canonical = Path(text).resolve() if text != str(path) else path
    names = [name for name in map(_without_stream_and_trailing_dots, canonical.parts[1:]) if name]
    return Path(canonical.anchor, *names)


def normalized_host(host: str) -> str:
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return host.lower().rstrip(".")


@lru_cache(maxsize=1024)
def _glob_to_regex(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + "$", re.IGNORECASE if CASE_INSENSITIVE_PATHS else 0)


def _strip_anchor(path: PurePath) -> tuple[str, str]:
    """回傳 (磁碟機代號小寫, 去掉根之後的 posix 路徑)。Linux 的磁碟機代號是空字串。"""
    drive = path.drive.rstrip(":").lower()
    return drive, path.as_posix()[len(path.anchor.replace("\\", "/")):]


PROTECTED_NAMES = ("agents.md", "agent.md")
ORDINARY_AGENT_DIRS = ("worktrees", "plans")   # .agent/ 底下不受保護的子資料夾
# Bash 另外放過 skills/：skill 附帶的腳本要能執行（python .agent/skills/x/run.py）。改 skill 檔案用 Write/Edit 仍受保護。
BASH_ORDINARY_AGENT_DIRS = (*ORDINARY_AGENT_DIRS, "skills")
PROTECTED_REASON = "修改 penna 設定、git 或 .env 這類檔案"
SECRET_ENV_REASON = "讀取 .env 或 .agent/settings.local.json 這類放金鑰的檔案"
_GLOB_CHARS = re.compile(r"[*?\[]")


_SHORT_NAME_ALIAS = re.compile(r"^([^~.]+)~\d+(?:\.([^.]*))?$")
_SHORT_STEM_TO_LONG_NAME = {"agent": ".agent", "git": ".git", USER_CONFIG_DIR_NAME.lstrip("."): USER_CONFIG_DIR_NAME}


def _long_form(name: str) -> str:
    alias = _SHORT_NAME_ALIAS.match(name)
    if alias is None:
        return name
    stem, ext = alias.groups()
    if ext is None and stem in _SHORT_STEM_TO_LONG_NAME:
        return _SHORT_STEM_TO_LONG_NAME[stem]
    if stem == "env":
        return ".env" if ext is None else f".env.{ext}"
    if stem == "settin" and ext == "jso":
        return KEY_FILE
    return name


def _norm_part(part: str) -> str:
    """Windows 把 AGENTS.md:x（資料流）、"AGENTS.md."、".env "（結尾的點與空白會被去掉）都當成同一個檔案。"""
    return _long_form(part.split(":")[0].rstrip(" .").lower())


def _protected_parts(parts: list[str], ordinary: tuple[str, ...] = ORDINARY_AGENT_DIRS) -> bool:
    """路徑（各層名稱已經過 _norm_part）是不是改了會改變 penna 行為的檔案：任何 .git、.penna（使用者設定資料夾：
    放金鑰的 .env 與信任清單）、.agent/ 底下 ordinary 以外的東西、專案說明檔、.env。"""
    if not parts:
        return False
    if ".git" in parts or USER_CONFIG_DIR_NAME in parts:   # sub/.git/hooks，以及名為 .git 的檔案（gitlink，會把 git 導到別的資料夾）
        return True
    for i, p in enumerate(parts):
        if p == ".agent" and (i >= len(parts) - 2 or parts[i + 1] not in ordinary):
            return True
    name = parts[-1]
    return name in PROTECTED_NAMES or name == ".env" or name.startswith(".env.")


KEY_FILE = "settings.local.json"   # /config api_key 把端點金鑰寫在 .agent/ 底下的這個檔案


def _is_key_file(parts: list[str]) -> bool:
    """路徑含 .agent/settings.local.json（工作資料夾或家目錄的 .agent 都算；後面接資料流 ::$DATA 也算）。
    檔名可以是會展開成它的萬用字元（.agent/s*、.agent/*）。"""
    return any(a == ".agent" and (b == KEY_FILE or (_GLOB_CHARS.search(b) and fnmatch.fnmatchcase(KEY_FILE, b)))
               for a, b in itertools.pairwise(parts))


def _path_pieces(word: str) -> list[str]:
    pieces: list[str] = []
    for segment in re.split(r"[\\/]", word):
        head, *after_colon = segment.split(":")
        pieces.append(head)
        if not _is_stream_owner(head):
            pieces.extend(after_colon)
    return pieces


def _is_stream_owner(name: str) -> bool:
    normalized = _norm_part(name)
    return normalized in PROTECTED_NAMES or normalized == ".env" or normalized.startswith(".env.")


def _word_parts(word: str) -> list[str]:
    """一個路徑詞拆成各層：去掉引號（.ag"ent"）、以 / \\ : 分層（HEAD:.env、C:\\x）、合併 . 與 ..
    （.agent/worktrees/../x 就是 .agent/x）；以點開頭的萬用字元（.ag*、.gi?、.pen*）會展開成 .agent、.git、.penna，就當成它們。"""
    parts: list[str] = []
    dot_names = (".agent", ".git", USER_CONFIG_DIR_NAME)
    for raw in _path_pieces(word.replace('"', "").replace("'", "")):
        p = _norm_part(raw) if raw != ".." else ".."
        if not p:
            continue
        if p == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append(p)
            continue
        parts.append(next((n for n in dot_names if p.startswith(".") and _GLOB_CHARS.search(p)
                           and fnmatch.fnmatchcase(n, p)), p))
    return parts


def _bash_path_words(cmd: str) -> list[str]:
    """Bash 指令裡可能是路徑的詞。依 shell 斷詞：引號包住的字串（commit 訊息 'update AGENTS.md'）是一個詞，
    不再往下拆；其他詞再依 < > & ( ) = , 拆開（2>.git/x、--out=.agent/x、{.agent,x}）。
    POSIX shell 的反斜線是跳脫字元（.ag\\ent 是 .agent），所以另外加上去掉反斜線的寫法。"""
    out: list[str] = []
    for seg in bash_segments(cmd):
        try:
            words = shlex.split(seg, posix=False)
        except ValueError:
            words = seg.split()
        for w in words:
            pieces = [w[1:-1]] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else re.split(r"[<>&()=,]+", w)
            for p in pieces:
                if p:
                    out += [p, p.replace("\\", "")] if "\\" in p else [p]
    return out


# 看不出展開後是什麼的詞（$X、`x`、{a,b}）：只要有一層以 .a 或 .g 開頭（.age$X、${X:-.agent}、.g{i,}t），就當成受保護的路徑
_UNKNOWN_EXPANSION = re.compile(r"[$`{]")
_DOT_AG = re.compile(r"(?:^|[/\\{,:=-])\.[ag]", re.IGNORECASE)


# $PENNA_HOME、${PENNA_HOME}、%PENNA_HOME%、$env:PENNA_HOME；搬到別處的設定資料夾另外用真正的路徑比對
_USER_CONFIG_ENV_REF = re.compile(re.escape(USER_CONFIG_DIR_ENV), re.IGNORECASE)


def _squash(text: str) -> str:
    """路徑寫法抹平：反斜線改正斜線、去掉引號、小寫。"""
    return text.replace("\\", "/").replace('"', "").replace("'", "").lower()


def _is_prefix(prefix: list[str], parts: list[str]) -> bool:
    return bool(prefix) and parts[:len(prefix)] == prefix


def _config_dir_prefixes(workdir: Path) -> list[list[str]]:
    """使用者設定資料夾（user_config_dir()，PENNA_HOME 可改位置）在路徑詞裡的樣子：絕對路徑，以及它在工作資料夾裡面時的
    相對路徑（penna-data/trust.json、cd penna-data）。每次呼叫才解析，PENNA_HOME 改了就跟著改。"""
    cfg = user_config_dir().resolve()
    prefixes = [_word_parts(str(cfg))]
    try:
        prefixes.append(_word_parts(str(cfg.relative_to(workdir.resolve()))))
    except ValueError:
        pass
    return [p for p in prefixes if p]


def _bash_touches_config_dir(cmd: str, workdir: Path) -> bool:
    """指令裡有詞指向使用者設定資料夾：寫出它的路徑（絕對或相對於工作資料夾），或用 PENNA_HOME 這個環境變數稱呼它。
    預設位置 ~/.penna 靠 _protected_parts 的 .penna 層名稱攔下，和 ~/.agent 同一套寫法（~、$HOME、%USERPROFILE%、引號、大小寫）。"""
    prefixes = _config_dir_prefixes(workdir)
    if any(_USER_CONFIG_ENV_REF.search(w) or any(_is_prefix(p, _word_parts(w)) for p in prefixes)
           for w in _bash_path_words(cmd)):
        return True
    # 路徑中間有空白（C:\Users\My Name\penna）時，依空白斷詞會把它切開；再用整行指令比對一次絕對路徑的寫法
    cfg = _squash(str(user_config_dir().resolve()))
    return bool(cfg) and re.search(re.escape(cfg) + r"(?![\w.-])", _squash(cmd)) is not None


def _bash_touches_protected(cmd: str) -> bool:
    """指令裡有詞指向受保護的路徑，不論在工作資料夾內外：~/.agent/memory、$HOME/.agent/settings.json、
    .git/hooks/x、AGENTS.md。只看字面：cd .agent 之後的相對路徑，靠 cd 那一段的 .agent 攔下。
    擋不住的寫法（python -c 在執行時拼出路徑）列在已知限制。"""
    return any(_protected_parts(_word_parts(w), BASH_ORDINARY_AGENT_DIRS)
               or (_UNKNOWN_EXPANSION.search(w) and _DOT_AG.search(w))
               for w in _bash_path_words(cmd))


def _bash_names_key_file(cmd: str) -> bool:
    """指令會不會讀到 .agent/settings.local.json：直接寫出路徑（含萬用字元、..、跳脫），或是指令裡提到 .agent
    又寫了 settings.local.json 這個檔名（cd .agent && cat settings.local.json）。"""
    parts = [_word_parts(w) for w in _bash_path_words(cmd)]
    if any(_is_key_file(p) for p in parts):
        return True
    names_key = any(p and (p[-1] == KEY_FILE or (_GLOB_CHARS.search(p[-1]) and fnmatch.fnmatchcase(KEY_FILE, p[-1])))
                    for p in parts)
    return names_key and any(".agent" in p for p in parts)


def _bash_mentions_secret_env(cmd: str) -> bool:
    """指令裡有任何一個詞指向 .env 或 .env.*：cat .env、type sub\\.env、--env-file=.env、<.env、HEAD:.env、
    cat .e"nv"、cat .e*。範本檔（.env.example 等）不算。遞迴搜尋（grep -r KEY .）看不出檔名，不在這裡處理。
    .agent/settings.local.json（放端點金鑰）也算，見 _bash_names_key_file。"""
    if _bash_names_key_file(cmd):
        return True
    for seg in bash_segments(cmd):
        try:
            words = split_words(seg)
        except ValueError:
            continue
        for w in words[1:]:
            if w.startswith("-"):   # --env-file=.env、-Path:.env 取等號或冒號後面
                w = re.split(r"[=:]", w, maxsplit=1)[1] if re.search(r"[=:]", w) else ""
            w = w.lstrip("<").replace('"', "").replace("'", "")
            for name in {re.split(r"[\\/]", w)[-1], re.split(r"[\\/:]", w)[-1]}:
                if is_secret_env_name(_long_form(name.lower())):
                    return True
                low = name.lower()   # 以點開頭的萬用字元（.e*、.*）會展開成 .env；只攔這種：sh／bash 的 * 不含點檔，
                # 但 PowerShell 與 cmd 的 * 含點檔（Get-Content *、type *.env）——看不出殼層，這裡不處理，列在已知缺口
                if low.startswith(".") and _GLOB_CHARS.search(low) and any(
                        fnmatch.fnmatchcase(c, low) for c in (".env", ".env.local")):
                    return True
    return False


def path_spec_matches(spec: str, path: PurePath, workdir: Path) -> bool:
    return _spec_matches_under(spec, path, workdir.resolve())


def _relative_posix(path: PurePath, base: PurePath) -> str | None:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        pass
    prefix = len(base.parts)
    if not CASE_INSENSITIVE_PATHS or len(path.parts) < prefix:
        return None
    if any(a.casefold() != b.casefold() for a, b in zip(path.parts, base.parts)):
        return None
    return PurePosixPath(*path.parts[prefix:]).as_posix()


def _spec_matches_under(spec: str, path: PurePath, resolved_workdir: Path) -> bool:
    if spec.startswith("//"):
        # 絕對路徑。Windows 上 //etc/** 對任何磁碟機的 \etc 都成立；
        # 要指定磁碟機可寫 //c/Users/** 或 //C:/Users/**
        pat = spec[2:]
        drive, rel = _strip_anchor(path)
        m = re.match(r"^([A-Za-z]):?/(.*)$", pat)
        if drive and m:
            if m.group(1).lower() != drive:
                return False
            pat = m.group(2)
    else:
        if spec.startswith("~/"):
            base, pat = Path.home(), spec[2:]
        else:
            base, pat = resolved_workdir, spec.lstrip("/").removeprefix("./")
            if "/" not in pat:
                pat = "**/" + pat
        rel = _relative_posix(path, base if base is resolved_workdir else base.resolve())
        if rel is None:
            return False
    rx = _glob_to_regex(pat)
    return bool(rx.match(rel) or rx.match(rel + "/"))


_FINE_SPLIT = re.compile(r"\|\||&&|\|&|\$\(|<\(|>\(|[;|&\n\r`(){}]")
_LAUNCHERS = {"command", "time", "nohup", "exec", "builtin", "nice", "env", "setsid", "stdbuf"}
_SHELL_KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "!", "in"}
_POSIX_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
_OPAQUE_HEADS = {"xargs", "eval", "iex", "invoke-expression", "cmd", "powershell", "pwsh", "wsl"}
_COMMAND_RUNNERS = {"unbuffer", "script", "chrt", "taskset", "strace", "ltrace", "nsenter", "unshare"}
_FIND_WORD = re.compile(r"(?<![\w-])find(?:\.exe)?(?![\w-])", re.IGNORECASE)
_FIND_EXEC_OPTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
_FIND_DELETE_AS = "rm -rf"
_FIND_PLACEHOLDER = "{}"
_VIEW_DEPTH = 4


def _bare(word: str) -> str:
    return word.replace('"', "").replace("'", "")


def _fragment_tokenizations(fragment: str) -> list[list[str]]:
    """Windows 路徑要保留反斜線（非 POSIX 切法），含空白的引號值要整個一詞（POSIX 切法）：兩種都試。"""
    found = []
    for splitter in (split_words, lambda f: shlex.split(f, posix=True)):
        try:
            found.append(splitter(fragment))
        except ValueError:
            continue
    return found or [fragment.split()]


def _opaque_head(head: str, words: list[str]) -> bool:
    if head in _OPAQUE_HEADS:
        return True
    return head in _POSIX_SHELLS and any(w.startswith("-") and not w.startswith("--") and "c" in w for w in words[1:])


def _fragment_views(fragment: str, depth: int, finds: bool) -> tuple[list[str], bool]:
    """一段指令實際會執行的指令字串（去掉 NAME=值、shell 關鍵字、env／command／time／nohup 這類前導、路徑與 .exe、引號），
    以及這段是不是看不出內容（bash -c、xargs、eval）。包裝程式（或帶選項的前導）後面每個詞都當成可能的指令再各產生一個字串。"""
    views: list[str] = []
    opaque = False
    for words in _fragment_tokenizations(fragment):
        found, hidden = _words_views(words, depth, finds)
        views += found
        opaque = opaque or hidden
    return views, opaque


def _find_views(words: list[str], depth: int) -> tuple[list[str], bool]:
    views: list[str] = []
    opaque = False
    arguments = words[1:] if _command_name(words[0]) == "find" else words
    for k, word in enumerate(words):
        if word == "-delete":
            views.append(" ".join([_FIND_DELETE_AS, *arguments]))
        elif word in _FIND_EXEC_OPTIONS and depth < _VIEW_DEPTH:
            inner, hidden = _words_views([*words[k + 1:], _FIND_PLACEHOLDER], depth + 1, True)
            views += inner
            opaque = opaque or hidden
    return views, opaque


def _words_views(words: list[str], depth: int, finds: bool) -> tuple[list[str], bool]:
    i = 0
    wide = False
    while i < len(words):
        name = _command_name(_bare(words[i]))
        if _ASSIGNMENT.match(words[i]) or name in _SHELL_KEYWORDS:
            i += 1
        elif name in _LAUNCHERS:
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
                wide = True
        else:
            break
    rest = [_bare(w) for w in words[i:]]
    if not rest:
        return [], False
    head = _command_name(rest[0])
    views = [" ".join([head, *rest[1:]])]
    opaque = _opaque_head(head, rest)
    if finds:
        found, hidden = _find_views(rest, depth)
        views += found
        opaque = opaque or hidden
    if wide or opaque or head in _COMMAND_RUNNERS or runs_other_commands(rest):
        for j in range(1, len(rest)):
            name = _command_name(rest[j])
            views.append(" ".join([name, *rest[j + 1:]]))
            opaque = opaque or _opaque_head(name, rest[j:])
            if depth < _VIEW_DEPTH and re.search(r"[\s;&|()`$]", rest[j]):
                inner, inner_opaque = bash_views(rest[j], depth + 1, finds)
                views += inner
                opaque = opaque or inner_opaque
    return views, opaque


def bash_views(command: str, depth: int = 0, finds: bool = False) -> tuple[list[str], bool]:
    """deny／ask 規則要比對的所有字串：每個片段的原文與還原後的指令（/bin/rm、FOO=1 rm、env rm、bash -c 'rm' 都還原成 rm ...）。
    $( )、反引號、( )、{ }、&、|& 裡的指令也各自成為片段。第二個值為 True 表示指令看不出內容（bash -c、xargs、eval）或無法解析。"""
    views: list[str] = list(bash_segments(command)) if depth == 0 else []
    opaque = False
    if depth == 0:
        try:
            shlex.split(command, posix=True)
        except ValueError:
            opaque = True
    finds = finds or bool(_FIND_WORD.search(_bare(command)))
    for fragment in _FINE_SPLIT.split(command):
        fragment = fragment.strip()
        if not fragment:
            continue
        views.append(fragment)
        found, hidden = _fragment_views(fragment, depth, finds)
        views += found
        opaque = opaque or hidden
    return list(dict.fromkeys(views)), opaque


@dataclass(frozen=True)
class CheckScope:
    """一次權限判定所在的位置：發出呼叫的 agent 目前的權限模式與工作目錄。
    規則與分類器屬於整個會話（PermissionEngine，所有 agent 共用）；模式與工作目錄屬於各個 agent，每次判定時傳進來。"""
    mode: str
    workdir: Path


class Classifier(Protocol):
    """auto 模式的對話分類器：回傳 (verdict, reason)，verdict 為 allow / deny / ask。
    context 是最近幾則對話（role/content），用來判斷這次呼叫是否符合使用者原本的意圖。"""

    async def classify(self, tool: Tool, args: dict, context: list[dict]) -> tuple[str, str]:
        ...


@dataclass
class PermissionEngine:
    allow: list[Rule] = field(default_factory=list)
    ask: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    session_allow: list[Rule] = field(default_factory=list)
    local_settings: Path | None = None
    classifier: "Classifier | None" = None
    classifier_fail_limit: int = 2
    classifier_retry_after: float = 60.0
    disabled_modes: frozenset[str] = frozenset()
    managed_rules_only: bool = False
    memory_layout: MemoryLayout | None = None   # 自動記憶資料夾（Agent.use_project 設定）；None 或 enabled=False 時沒有免詢問的通道
    _classifier_failures: int = field(default=0, repr=False)
    _classifier_paused_until: float = field(default=0.0, repr=False)
    _clock: "Callable[[], float]" = field(default=time.monotonic, repr=False)

    @classmethod
    def from_strings(cls, allow=(), ask=(), deny=(), sources: "dict[str, list[str]] | None" = None) -> "PermissionEngine":
        """sources：{"allow": [...], "ask": [...], "deny": [...]}，和各清單逐筆對應的來源層（Settings.rule_sources）。"""
        def build(kind: str, items) -> list[Rule]:
            layers = (sources or {}).get(kind, [])
            return [parse_rule(r, layers[i] if i < len(layers) else "") for i, r in enumerate(items)]
        return cls(build("allow", allow), build("ask", ask), build("deny", deny))

    def effective_mode(self, mode: str) -> str:
        """實際用來判定的模式：管理員停用的模式一律當 default，不管 mode 被誰改成什麼。"""
        return "default" if mode in self.disabled_modes else mode

    def _session_rules(self) -> list[Rule]:
        """/allow 與「一律允許」加的規則；管理員要求只用它的規則時不算數。"""
        return [] if self.managed_rules_only else self.session_allow

    def _rule_applies(self, rule: Rule, tool: Tool) -> bool:
        if rule.tool == tool.name:
            return True
        return (rule.tool == "Read" and tool.kind == "read") or (rule.tool == "Edit" and tool.kind == "edit")

    def _match_call(self, at: CheckScope, rule: Rule, tool: Tool, args: dict, segment: str | None = None) -> bool:
        if not self._rule_applies(rule, tool):
            return False
        if rule.spec is None:
            return True
        if tool.kind == "bash":
            return segment is not None and _bash_spec_matches(rule.spec, segment)
        if tool.kind in ("read", "edit"):
            path = self._target(at, tool, args)
            return path is not None and path_spec_matches(rule.spec, path, at.workdir)
        if tool.kind in ("web", "browser") and rule.spec.startswith("domain:"):
            host, dom = self._host(tool, args), normalized_host(rule.spec[7:])
            return bool(host) and (host == dom or host.endswith("." + dom))
        return False

    def _plain_read_only(self, at: CheckScope, segment: str) -> bool:
        """這一段單獨執行時不用規則就會放行：唯讀、不碰工作區外的路徑，也不讀 .env 這類金鑰檔
        （npm run:* 不能順便放行 npm run build && cat .env）。"""
        return (is_read_only_bash(segment) and not bash_outside_paths(segment, at.workdir)
                and not _bash_mentions_secret_env(segment))

    def _allows(self, at: CheckScope, rule: Rule, tool: Tool, args: dict, segment: str) -> bool:
        """允許規則放不放行這一段：先照一般方式比對，Bash 的前綴規則再看前綴之後的部分（prefix_rule_covers）。"""
        return (self._match_call(at, rule, tool, args, segment)
                and (tool.kind != "bash" or rule.spec is None or prefix_rule_covers(rule.spec, segment)))

    def read_deny_filter(self, at: CheckScope) -> Callable[[Path], bool] | None:
        rules = [r for r in self.deny if self._rule_applies(r, READ_PROBE)]
        if not rules:
            return None
        resolved_workdir = at.workdir.resolve()

        def denied(path: Path) -> bool:
            target = canonical_target(path)
            return any(r.spec is None or _spec_matches_under(r.spec, target, resolved_workdir) for r in rules)

        return denied

    def hidden(self, tool: Tool) -> bool:
        """沒有範圍的 deny 規則（例如 "Bash"）整個擋掉的工具：不送給模型，免得小模型一直呼叫、一直被拒絕。"""
        return any(r.spec is None and self._rule_applies(r, tool) for r in self.deny)

    def _any(self, at: CheckScope, rules: list[Rule], tool: Tool, args: dict) -> Rule | None:
        if tool.kind == "bash":
            for seg in bash_views(str(args.get("command", "")))[0] or [""]:
                for r in rules:
                    if self._match_call(at, r, tool, args, seg):
                        return r
            return None
        return next((r for r in rules if self._match_call(at, r, tool, args)), None)

    def _all_allowed(self, at: CheckScope, rules: list[Rule], tool: Tool, args: dict) -> Rule | None:
        if tool.kind != "bash":
            return self._any(at, rules, tool, args)
        segs = bash_segments(str(args.get("command", "")))
        if not segs:
            return None
        hit = None
        for seg in segs:
            if self._plain_read_only(at, seg):
                continue   # 自己就會放行的唯讀段（npm run build | tail 的 tail）不需要規則
            hit = next((r for r in rules if self._allows(at, r, tool, args, seg)), None)
            if hit is None:
                return None
        return hit

    @staticmethod
    def _host(tool: Tool, args: dict) -> str:
        if tool.kind == "browser" and tool.target_host is not None:
            return normalized_host(tool.target_host(args))
        return normalized_host(url_host(args))

    @staticmethod
    def _target(at: CheckScope, tool: Tool, args: dict) -> Path | None:
        path = tool.target_path(args, at.workdir)
        return None if path is None else canonical_target(path)

    def _inside(self, at: CheckScope, tool: Tool, args: dict) -> bool:
        p = self._target(at, tool, args)
        return p is None or p.is_relative_to(at.workdir)

    def _is_read_only_call(self, tool: Tool, args: dict) -> bool:
        if tool.kind == "bash":
            return is_read_only_bash(str(args.get("command", "")))
        return tool.is_read_only(args)

    def _read_source(self, tool: Tool, args: dict) -> dict | None:
        """工具另外會讀的檔案，改寫成 Read 的參數，讓 Read 的 deny／ask 規則也管得到它。"""
        if not tool.read_path_arg or not args.get(tool.read_path_arg):
            return None
        return {"file_path": str(args[tool.read_path_arg])}

    def _protected(self, at: CheckScope, tool: Tool, args: dict) -> bool:
        """改了會改變 penna 自己的行為或之後會執行的檔案：.agent/（設定、記住的 Bash 規則、信任、MCP、skills、
        記憶、對話紀錄與任務都會被 penna 讀回來）、任何 .git（hooks、gitlink）、.env、專案說明檔。
        .agent/ 底下只有 worktrees/（worktree 任務在裡面改檔）與 plans/ 是一般檔案；新的子資料夾預設受保護。
        工作資料夾外看兩處：git repo 根（從子資料夾啟動時，repo 根的 .agent/ 與 AGENTS.md 也會被讀進來，見 context/project.py
        guard_root）、家目錄的 ~/.agent/（使用者層級的設定、skills、AGENTS.md），以及使用者設定資料夾
        （~/.penna 或 PENNA_HOME：金鑰與信任清單）；其他地方本來就會詢問。"""
        path = self._target(at, tool, args)
        return path is not None and self._protected_path(at, path)

    def _protected_path(self, at: CheckScope, path: Path) -> bool:
        """_protected 的路徑部分：path 是已解析的絕對路徑。"""
        # 使用者設定資料夾（~/.penna 或 PENNA_HOME）：放金鑰的 .env 與信任清單。要先比，PENNA_HOME 可能就在工作資料夾裡面
        if _is_prefix(_word_parts(str(user_config_dir().resolve())), _word_parts(str(path))):
            return True
        for base in dict.fromkeys((at.workdir.resolve(), guard_root(at.workdir).resolve())):
            try:
                return _protected_parts([_norm_part(p) for p in path.relative_to(base).parts])
            except ValueError:
                continue
        try:
            parts = path.relative_to(Path.home().resolve()).parts
        except ValueError:
            return False
        return bool(parts) and _norm_part(parts[0]) in (".agent", USER_CONFIG_DIR_NAME)

    def _memory_root_trusted(self, at: CheckScope, layout: MemoryLayout) -> bool:
        """記憶資料夾本身可不可以享有免詢問：預設位置（設定資料夾/projects/<專案>/memory）一定可以。
        使用者用環境變數或設定檔指到別處時，那裡不能是受保護的位置（.agent、.git、~/.penna…），
        也不能是家目錄或設定資料夾的上層（指到 ~ 或磁碟根目錄就等於整個家目錄都免詢問）。"""
        if layout.source == "default":
            return True
        root = Path(os.path.abspath(layout.dir)).resolve()
        if self._protected_path(at, root):
            return False
        return not any(guarded.resolve().is_relative_to(root) for guarded in (Path.home(), user_config_dir()))

    def _memory_decision(self, at: CheckScope, tool: Tool, args: dict) -> Decision | None:
        """自動記憶資料夾的通道：Read、Glob、Grep、Write、Edit 這類以路徑參數指定目標的檔案工具。
        None = 不是記憶資料夾（或通道關閉），照一般規則；allow = 目標通過三層驗證，不詢問；
        deny = 字面上在資料夾裡卻驗證失敗（.. 或指向外面的連結），fail-closed。Bash 不走這條。"""
        layout = self.memory_layout
        if (layout is None or not layout.enabled or self.managed_rules_only or tool.kind not in ("read", "edit")
                or not tool.path_arg or self._read_source(tool, args) is not None):
            return None
        raw = args.get(tool.path_arg)
        if not isinstance(raw, str) or not raw.strip():
            return None   # Grep、Glob 沒給 path：搜尋工作資料夾，不是記憶資料夾
        if not self._memory_root_trusted(at, layout):
            return None   # 不可信的自訂位置：通道完全不作用，連拒絕都不做
        try:
            target = memory_target(raw, at.workdir, layout)
        except PathTraversalError as e:
            return Decision("deny", f"記憶資料夾的路徑不合格：{e}", "memory")
        if target is None:
            return None
        # 搜尋工具的樣式參數有 .. 一層：Glob 會把樣式開頭不含萬用字元的幾層接在 path 後面，.. 就走出資料夾了。
        # 只看這兩個參數：Write 的 content、Edit 的 old_string 是檔案內容，寫了 a/../b 也不能因此失去通道
        if tool.kind == "read" and any(isinstance(args.get(k), str) and ".." in re.split(r"[\\/]", args[k])
                                       for k in ("pattern", "glob")):
            return None
        try:
            parts = [_norm_part(p) for p in target.relative_to(Path(os.path.abspath(layout.dir))).parts]
        except ValueError:
            return None
        if _protected_parts(parts) or _is_key_file(parts) or (parts and is_secret_env_name(parts[-1])):
            return None   # 資料夾裡的 .env、.git、.agent、AGENTS.md 這類名稱：和別處一樣走一般判定
        return Decision("allow", "自動記憶資料夾", "memory")

    def _secret_env(self, at: CheckScope, tool: Tool, args: dict) -> bool:
        """讀取 .env 或 .env.*（範本 .env.example 等除外）或 .agent/settings.local.json：Read/Grep/Glob 的目標是這個檔案，
        或 Bash 指令的任何一個詞指向它。不限工作資料夾內；資料夾搜尋會自己略過這些檔案（.agent 是隱藏資料夾），不在這裡問。"""
        if tool.kind == "bash":
            return _bash_mentions_secret_env(str(args.get("command", "")))
        if tool.kind == "read":
            path = self._target(at, tool, args)
            return path is not None and (is_secret_env_name(path.name)
                                         or _is_key_file([_norm_part(p) for p in path.parts]))
        return False

    def _guarded(self, at: CheckScope, tool: Tool, args: dict) -> bool:
        """「一律允許」與 auto 分類器都不涵蓋、每次都問的呼叫：修改受保護的檔案（Bash 指令提到受保護的路徑也算）、
        或讀取 .env 這類金鑰檔。"""
        return ((tool.kind == "edit" and self._protected(at, tool, args)) or self._secret_env(at, tool, args)
                or (tool.kind == "bash" and (_bash_touches_protected(str(args.get("command", "")))
                                             or _bash_touches_config_dir(str(args.get("command", "")), at.workdir))))

    def _rule_check(self, at: CheckScope, tool: Tool, args: dict) -> Decision | None:
        """規則層與模式層：回傳最終判定，或 None 表示要看各類工具預設。
        deny 規則、硬拒絕清單、工具自帶放行、plan 模式永遠優先於後續的模式。"""
        if r := self._any(at, self.deny, tool, args):
            return Decision("deny", f"命中 deny 規則 {r.labeled()}", "rule")
        source = self._read_source(tool, args)
        if source is not None and (r := self._any(at, self.deny, READ_PROBE, source)):
            return Decision("deny", f"來源檔命中 deny 規則 {r.labeled()}", "rule")
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            for pat in DENY_PATTERNS:
                if re.search(pat, cmd):
                    return Decision("deny", f"命中硬拒絕清單：{pat}", "hard_deny")
        if tool.auto_allow:
            return Decision("allow", "", "tool")
        plan_ok = self._is_read_only_call(tool, args) or (tool.kind == "browser" and args.get("action") == "navigate")
        if self.effective_mode(at.mode) == "plan" and not plan_ok:
            return Decision("deny", "plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式", "mode")
        if r := self._any(at, self.ask, tool, args):
            return Decision("ask", f"命中 ask 規則 {r}", "rule")
        if source is not None and (r := self._any(at, self.ask, READ_PROBE, source)):
            return Decision("ask", f"來源檔命中 ask 規則 {r}", "rule")
        if tool.kind == "bash" and bash_views(str(args.get("command", "")))[1]:
            return Decision("ask", "指令包在 bash -c、xargs、eval 裡或無法解析，看不出實際執行的內容", "rule")
        if (memory := self._memory_decision(at, tool, args)) is not None:   # 要在受保護路徑的判定之前：預設位置在 ~/.penna 底下
            return memory
        allowed = self.allow + self._session_rules()
        if self._guarded(at, tool, args):
            allowed = self.allow   # penna 設定、git、.env、專案說明檔、讀 .env：「一律允許」按鈕不涵蓋，每次都問
        if r := self._all_allowed(at, allowed, tool, args):
            # 「允許 Edit」只放行寫入；要讀工作區外的來源檔，還是要有 Read 的 allow 規則，否則照一般讀取先問
            if (source is not None and not self._inside(at, READ_PROBE, source)
                    and not self._all_allowed(at, self.allow + self._session_rules(), READ_PROBE, source)):
                return Decision("ask", "讀取工作區之外的路徑", "default")
            return Decision("allow", f"命中 allow 規則 {r}", "rule")
        if self.effective_mode(at.mode) == "bypassPermissions" and tool.kind not in NO_ALWAYS_KINDS:
            return Decision("allow", "bypassPermissions 模式", "mode")
        return None

    def check(self, at: CheckScope, tool: Tool, args: dict) -> Decision:
        """同步判定。auto 模式的分類器需要 await，所以走 check_async；
        這裡（例如測試或 hook 預覽）退回逐一詢問。"""
        d = self._rule_check(at, tool, args)
        if d is not None:
            return d
        if self.effective_mode(at.mode) == "dontAsk":
            return self._dont_ask(at, tool, args)
        return self._default(at, tool, args)

    async def check_async(self, at: CheckScope, tool: Tool, args: dict, context: list[dict] | None = None) -> Decision:
        """Agent 迴圈用的判定：auto 模式在這裡呼叫分類器（需要 await）。
        context 是目前的對話（role/content），只給分類器看，規則層不看。"""
        d = self.check(at, tool, args)
        if d.verdict == "ask" and self.effective_mode(at.mode) == "auto" and d.source != "rule" \
                and tool.kind not in NO_ALWAYS_KINDS \
                and not self._guarded(at, tool, args):   # 受保護的檔案與 .env 金鑰檔不交給分類器
            return await self._classify(tool, args, context or [])
        return d

    def _dont_ask(self, at: CheckScope, tool: Tool, args: dict) -> Decision:
        """dontAsk：不詢問，但合併 worktree 仍要使用者親自確認。"""
        if tool.kind in NO_ALWAYS_KINDS:
            return self._default(at, tool, args)
        d = self._default(at, tool, args)
        if d.verdict == "ask":
            return Decision("allow", f"dontAsk 模式（原判定：{d.reason or '需確認'}）", "mode", record=True)
        return d

    async def _classify(self, tool: Tool, args: dict, context: list[dict]) -> Decision:
        """auto 模式：把本來要詢問的呼叫交給對話分類器。
        沒有分類器、正在暫停（連續失敗後）、或分類器出錯 → 維持詢問；
        暫停滿 classifier_retry_after 秒後會再試一次，模型慢或暫時掛掉不會讓整個 session 都退回詢問。"""
        if self.classifier is None:
            return Decision("ask", "auto 模式：未設定分類器，改回詢問", "classifier")
        if self._classifier_paused_until and self._clock() < self._classifier_paused_until:
            left = int(self._classifier_paused_until - self._clock()) + 1
            return Decision("ask", f"auto 模式：分類器暫停中（{left}s 後重試），改回詢問", "classifier")
        try:
            verdict, reason = await self.classifier.classify(tool, args, context)
        except Exception as e:  # noqa: BLE001  CancelledError 不是 Exception，取消照常往外傳
            self._classifier_failures += 1
            note = ""
            if self.classifier_fail_limit and self._classifier_failures >= self.classifier_fail_limit:
                self._classifier_paused_until = self._clock() + self.classifier_retry_after
                self._classifier_failures = 0
                note = f"，暫停 {int(self.classifier_retry_after)}s"
            return Decision("ask", f"auto 模式：分類器失敗（{type(e).__name__}: {e}），改回詢問{note}",
                            "classifier")
        self._classifier_failures = 0
        self._classifier_paused_until = 0.0
        if verdict not in ("allow", "deny", "ask"):
            return Decision("ask", f"auto 模式：分類器回傳不明（{verdict!r}），改回詢問", "classifier")
        return Decision(verdict, reason, "classifier", record=True)

    def _default(self, at: CheckScope, tool: Tool, args: dict) -> Decision:
        if self._secret_env(at, tool, args):   # 任何模式（dontAsk 另當別論，見 _dont_ask）都問；Bash 不論是否唯讀
            return Decision("ask", SECRET_ENV_REASON, "default")
        if tool.kind == "read":
            return Decision("allow", "", "default") if self._inside(at, tool, args) else \
                Decision("ask", "讀取工作區之外的路徑", "default")
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            if not is_read_only_bash(cmd):
                return Decision("ask", "執行可能修改系統的指令", "default")
            outside = bash_outside_paths(cmd, at.workdir)
            if outside:
                return Decision("ask", f"讀取工作區之外的路徑：{', '.join(outside[:3])}", "default")
            return Decision("allow", "", "default")
        if tool.kind == "edit":
            if not self._inside(at, tool, args):
                return Decision("ask", "修改工作區之外的檔案", "default")
            source = self._read_source(tool, args)
            if source is not None and not self._inside(at, READ_PROBE, source):
                return Decision("ask", "讀取工作區之外的路徑", "default")
            if self._protected(at, tool, args):   # .git/hooks、penna 設定、.env：acceptEdits 與 auto 也要問
                return Decision("ask", PROTECTED_REASON, "default")
            if self.effective_mode(at.mode) == "acceptEdits":
                return Decision("allow", "acceptEdits 模式", "mode")
            return Decision("ask", "修改檔案", "default")
        if tool.kind == "web":
            return Decision("ask", f"連線到 {url_host(args) or '外部網址'}", "default")
        if tool.kind == "browser":
            if tool.is_read_only(args):
                return Decision("allow", "", "default")
            return Decision("ask", f"瀏覽器 {args.get('action')} {self._host(tool, args) or ''}".rstrip(), "default")
        if tool.kind == "git_merge":
            return Decision("ask", f"合併任務 #{str(args.get('taskId', '')).lstrip('#')} 的 worktree 到主目錄", "default")
        if tool.is_read_only(args):
            return Decision("allow", "", "default")
        return Decision("ask", f"工具 {tool.name} 沒有對應規則", "default")

    def suggest_rules(self, at: CheckScope, tool: Tool, args: dict) -> list[Rule]:
        """使用者選「一律允許」時要新增的規則。空清單 = 這個呼叫不提供一律允許（例如 rm）。"""
        if self.managed_rules_only:
            return []   # 管理者只允許設定檔裡的規則：記不住，就不提供按鈕
        if self._guarded(at, tool, args):
            return []   # 受保護的檔案、讀 .env：按鈕規則不涵蓋，提供了也沒用
        if tool.kind == "bash":
            if bash_views(str(args.get("command", "")))[1]:
                return []
            rules: list[Rule] = []
            for seg in bash_segments(str(args.get("command", ""))):
                try:
                    words = split_words(seg)
                except ValueError:
                    return []
                if not words:
                    continue
                if (runs_never_always(seg, words)   # env rm、ls & rm x、$(rm x) 也算 rm
                        or any(re.search(p, seg) for p in DENY_PATTERNS)):
                    return []
                if self._plain_read_only(at, seg):
                    continue
                if any(self._allows(at, r, tool, args, seg) for r in self.allow + self._session_rules()):
                    continue
                # 前綴取得盡量窄，不靠清單猜哪些指令會執行參數：指令名稱後面連續的普通詞全部寫進前綴，
                # 再加上第一個路徑（要執行的腳本），遇到選項、引號或 NAME=值 就停。
                # git commit -m x → git commit:*；npm run test -- -k a → npm run test:*；python tests/x.py →
                # python tests/x.py:*（不涵蓋 python -c）；bundle exec rspec → bundle exec rspec:*。
                # 只記整段原文的情況：後面沒有詞或下一個詞就是選項（git → git:*、git -C . status → git:* 會放行
                # git reset）；選項寫在前面的執行器（docker exec -it c sh、timeout 5 x、bash -c）；env 帶選項。
                # FOO=1 與 env X=1 會一起寫進前綴。
                # 例外：測試指令的一般用法（pytest -k a、go test ./...）給整個測試指令的前綴 pytest:*，比對時只放行
                # 一般的測試用法（見 bash_policy.TEST_COMMANDS）；EXACT_ONLY 的破壞性子指令（git push、rsync）只記原文。
                start = command_index(words)
                cmd = words[start:] if start >= 0 else []
                k = known_test_command(cmd)
                n = 1
                if k and plain_test_args(cmd[:k], cmd[k:]):
                    n = k
                else:
                    while n < len(cmd) and re.fullmatch(r"[A-Za-z][\w:.-]*", cmd[n]) and not _looks_like_path(cmd[n]):
                        n += 1
                    stop = cmd[n] if n < len(cmd) else ""
                    if stop and _looks_like_path(stop) and not stop.startswith("-"):
                        n += 1
                    elif stop and not stop.startswith("-"):
                        n = 0   # 停在不是選項、也不是路徑的詞（nixpkgs#hello、'a b'）：看不出它是什麼，只記整段原文
                rule = Rule(tool.name, exact_rule_spec(seg))
                if not runs_other_commands(cmd) and not exact_only(cmd) and (n >= 2 or (k and n == k)):
                    spec = " ".join(words[:start + n]) + ":*"
                    # 比對時連這一段都不放行的前綴（帶 > 檔案、uniq IN OUT、去掉引號後對不上原文的 'a b' x），
                    # 給了也是按完下一次又問：改記整段原文
                    if _bash_spec_matches(spec, seg) and prefix_rule_covers(spec, seg):
                        rule = Rule(tool.name, spec)
                if rule not in rules:
                    rules.append(rule)
            return rules
        if tool.kind in ("web", "browser") and self._host(tool, args):
            return [Rule(tool.name, f"domain:{self._host(tool, args)}")]
        if tool.kind == "edit":   # 只涵蓋工作資料夾：沒有範圍的 Edit 規則會連 C:\Windows 的檔案都不再詢問
            source = self._read_source(tool, args)
            if source is not None and not self._inside(at, READ_PROBE, source):
                return []   # 來源檔在工作資料夾外：記住 Edit 也不會讓下一次不問
            return [Rule("Edit", "./**")] if self._inside(at, tool, args) else []
        if tool.kind in NO_ALWAYS_KINDS:
            return []
        return [Rule(tool.name)]

    def persists(self, tool: Tool) -> bool:
        """Bash 與 WebFetch 的一律允許寫進設定檔；修改檔案只在本次對話有效（不想永久變成 acceptEdits）。"""
        return self.local_settings is not None and tool.kind in ("bash", "web", "browser")

    def remember(self, at: CheckScope, tool: Tool, args: dict) -> list[Rule]:
        """使用者選「一律允許」：加入本次對話的規則，Bash / WebFetch 也寫進 local_settings。"""
        if self.managed_rules_only:
            return []
        rules = [replace(r, source="session") for r in self.suggest_rules(at, tool, args)]
        if not rules and tool.kind in NO_ALWAYS_KINDS:
            return []
        if not rules and (tool.kind == "edit" or self._guarded(at, tool, args)):
            return []   # 工作資料夾外或受保護的檔案、.env 金鑰檔：不記，每次都問
        if not rules:
            rules = [Rule(tool.name, exact_rule_spec(str(args.get("command", ""))), "session") if tool.kind == "bash"
                     else Rule(tool.name, source="session")]
            self.session_allow.extend(rules)
            return rules
        self.session_allow.extend(r for r in rules if r not in self.session_allow)
        if self.persists(tool):
            from ..context.settings import add_local_allow
            add_local_allow(self.local_settings, [str(r) for r in rules])
        return rules
