"""自動記憶：每個專案一個記憶資料夾，模型用既有的 Read / Write / Edit 讀寫，沒有專屬的記憶工具。

資料夾（resolve_layout，優先序由高到低）：
  1. 環境變數 PENNA_MEMORY_PATH_OVERRIDE（完整路徑）；專案 .env 帶進來的不算（repo 不能自己指定記憶資料夾）
  2. 受信任設定的 autoMemoryDirectory：只讀使用者層（~/.agent/settings.json）與管理員設定，不讀專案與本機設定
  3. 預設 <user_config_dir()>/projects/<專案鍵>/memory；專案鍵 = git repo 根的路徑經 sanitize_path_key
     （git worktree 指回主 repo 的根，所以同一個 repo 的 worktree 共用一份）
載入時只解析路徑，不建立資料夾；第一次寫入時 Write 工具自己建父資料夾。

資料夾裡：
  MEMORY.md             索引，一個主題一行；整份放進系統提示（200 行與 25 KB 兩個上限都套）
  <type>_<topic>.md     一個主題一個檔案，frontmatter 有 name、description、type（user / feedback / project / reference）
  team/                 團隊記憶（旗標開啟時才讀；必須是真資料夾，不跟 symlink）
  logs/YYYY/MM/…        每日日誌（長期模式；不當主題掃描）

路徑驗證（validate_memory_path）三層，任何一層失敗都丟 PathTraversalError：
  1. 輸入清理：控制字元、百分比編碼的點與分隔符、`..` 段、裝置名稱（CON、NUL…）、資料流與磁碟代號以外的冒號
  2. 正規化後的前綴比對（結尾帶分隔符，memory-evil/ 不算在 memory/ 裡）
  3. 對「最深的已存在祖先」做 realpath，再接回不存在的尾段，仍須在資料夾的真實路徑底下（擋 symlink / junction 逃逸）

回憶：scan_headers 只讀每個檔案的前 30 行；選擇器（select_relevant_memories）請模型從標題清單挑，
模型失敗或回傳無效 JSON 時退回關鍵字重疊評分（結果可重現）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Literal, cast, get_args

from .config import user_config_dir
from .project import git_repo_root, parse_frontmatter, strip_frontmatter

MemoryType = Literal["user", "feedback", "project", "reference"]
Ownership = Literal["private", "team"]
LayoutSource = Literal["env", "settings", "default"]

MEMORY_TYPES: tuple[str, ...] = get_args(MemoryType)
INDEX_NAME = "MEMORY.md"
TEAM_DIR_NAME = "team"
LOGS_DIR_NAME = "logs"
OVERRIDE_ENV = "PENNA_MEMORY_PATH_OVERRIDE"
DISABLE_ENV = "PENNA_DISABLE_AUTO_MEMORY"
TRUE_WORDS = ("true", "yes", "1", "on")
HEADER_LINES = 30               # 掃描只讀每個檔案的前幾行（frontmatter 在檔頭）
MAX_HEADERS = 200               # 最多列出幾個主題（新的優先）
MAX_SCAN_DEPTH = 3              # 主題檔放在資料夾第一層；容許少數子資料夾，但不無限往下走
INDEX_MAX_LINES = 200           # 索引放進系統提示的上限：行數與位元組兩個都套，先到者截斷
INDEX_MAX_BYTES = 25 * 1024
MAX_KEY_CHARS = 100             # 專案鍵的長度上限，超過時截斷並加短雜湊（Windows 路徑上限 260）
INDEX_TRUNCATED = (f"[Index truncated: it has more than {INDEX_MAX_LINES} lines or {INDEX_MAX_BYTES // 1024} KB. "
                   "Merge or remove entries in MEMORY.md to shorten it.]")


class PathTraversalError(ValueError):
    """路徑不在記憶資料夾裡，或試圖跳出去（.. 、前綴相似的兄弟資料夾、symlink / junction）。"""


@dataclass(frozen=True)
class MemoryHeader:
    """掃描結果，不含內文。"""
    rel: str                       # 相對記憶資料夾的 POSIX 路徑，例如 "feedback_testing.md"、"team/project_release.md"
    path: Path                     # 已通過 validate_memory_path 的絕對路徑
    name: str
    description: str
    type: MemoryType | None        # 缺或不是四種之一：None（照樣列出）
    ownership: Ownership
    mtime: float


@dataclass(frozen=True)
class MemoryLayout:
    """一次解析、整個工作階段共用。"""
    enabled: bool                  # False 時其他欄位不用：沒有提示段落、不回憶、權限引擎不開免詢問通道
    dir: Path                      # 私有記憶資料夾（已解析成絕對路徑；不保證已存在）
    team_dir: Path | None          # dir / "team"；團隊旗標關閉時 None
    daily_log: bool                # 長期模式：只往 logs/ 附加
    source: LayoutSource


# ---- 開關與資料夾 ------------------------------------------------------------

def is_auto_memory_enabled(config: Any = None, env: Mapping[str, str] | None = None) -> bool:
    """自動記憶開不開的唯一判斷點。PENNA_DISABLE_AUTO_MEMORY 設成真值一律關（蓋過設定）；
    否則看 config.auto_memory（沒有 config 或沒有這個欄位時視為開）。"""
    environ = os.environ if env is None else env
    if environ.get(DISABLE_ENV, "").strip().lower() in TRUE_WORDS:
        return False
    return bool(getattr(config, "auto_memory", True))


def sanitize_path_key(path: str) -> str:
    """路徑變成資料夾名稱：路徑分隔符、冒號、點與其他不在 [A-Za-z0-9_-] 的字元都換成 `-`。
    太長，或有分隔符、冒號、點以外的字元被換掉（空白、中文：D:\\專案\\a 與 D:\\報告\\a 會撞成同一個）時，
    截斷並加上原文的短雜湊，不同路徑才不會共用同一份記憶。空字串與 NUL 丟 ValueError。"""
    if not path.strip() or "\0" in path:
        raise ValueError("path key must be a non-empty string without NUL")
    key = re.sub(r"[^A-Za-z0-9_-]", "-", path)
    lossy = re.search(r"[^A-Za-z0-9_\-\\/:.]", path) is not None
    if lossy or len(key) > MAX_KEY_CHARS:
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
        key = f"{key[:MAX_KEY_CHARS - 9]}-{digest}"
    return key


def _absolute_dir(raw: str) -> Path | None:
    """設定給的資料夾路徑：~ 展開後必須是絕對路徑，否則忽略（回 None）。"""
    raw = raw.strip()
    if not raw or "\0" in raw:
        return None
    try:
        p = Path(raw).expanduser() if raw == "~" or raw.startswith(("~/", "~\\")) else Path(raw)
    except RuntimeError:
        return None
    return p if p.is_absolute() else None


def resolve_layout(workdir: Path | str, *, enabled: bool = True, team: bool = False, daily_log: bool = False,
                   env: Mapping[str, str] | None = None, project_env_names: Collection[str] = (),
                   trusted_dir: str = "", config_dir: Path | None = None) -> MemoryLayout:
    """解析記憶資料夾（純函式：只看參數與檔案系統，不建立任何東西）。
    env 沒給就用 os.environ；project_env_names 是專案 .env 帶進環境的變數名稱（load_env 回報），
    其中的 PENNA_MEMORY_PATH_OVERRIDE 不算。trusted_dir 是使用者層或管理員設定的 autoMemoryDirectory
    （呼叫端只能傳這兩層的值）。config_dir 沒給就用 user_config_dir()。"""
    environ = os.environ if env is None else env
    chosen: Path | None = None
    source: LayoutSource = "default"
    if OVERRIDE_ENV not in project_env_names and (chosen := _absolute_dir(environ.get(OVERRIDE_ENV, ""))):
        source = "env"
    elif chosen := _absolute_dir(trusted_dir):
        source = "settings"
    if chosen is None:
        root = Path(config_dir) if config_dir is not None else user_config_dir()
        chosen = root / "projects" / sanitize_path_key(str(git_repo_root(workdir))) / "memory"
    mem_dir = Path(os.path.abspath(chosen))
    return MemoryLayout(enabled=enabled, dir=mem_dir, team_dir=mem_dir / TEAM_DIR_NAME if enabled and team else None,
                        daily_log=enabled and daily_log, source=source)


# ---- 路徑驗證 ----------------------------------------------------------------

_ENCODED = re.compile(r"%(?:2e|2f|5c|00)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f]")
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                           *(f"lpt{i}" for i in range(1, 10))})


def _clean_input(raw: str) -> None:
    """第一層：輸入清理。"""
    if not raw.strip():
        raise PathTraversalError("empty path")
    if _CONTROL.search(raw):
        raise PathTraversalError("control character in path")
    if _ENCODED.search(raw):
        raise PathTraversalError("percent-encoded dot or separator in path")
    if raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
        raise PathTraversalError("device namespace path")
    rest = raw[2:] if re.match(r"^[A-Za-z]:", raw) else raw   # 只有開頭的磁碟代號可以有冒號
    if ":" in rest:
        raise PathTraversalError("colon in path (alternate data stream)")
    for part in re.split(r"[\\/]+", rest):
        bare = part.rstrip(" .")   # Windows 會去掉結尾的點與空白："..." 與 ".. " 都等於 ..
        if part not in ("", ".") and not bare:
            raise PathTraversalError("'..' segment in path")
        if bare.split(".")[0].lower() in _DEVICE_NAMES:
            raise PathTraversalError("device name in path")


def _within(child: str, root: str) -> bool:
    """child 是 root 本身，或在它底下（比對時 root 結尾帶分隔符）。兩者都已 normcase。"""
    return child == root or child.startswith(root.rstrip(os.sep) + os.sep)


def _real_effective(path: str) -> str:
    """路徑實際會落在哪裡：對最深的「存在」祖先做 realpath（壞掉的 symlink 也算存在，會被解到它指的地方），
    再接回不存在的尾段。"""
    cur, tail = path, []
    while not os.path.lexists(cur):
        parent, name = os.path.split(cur)
        if parent == cur:
            break
        tail.append(name)
        cur = parent
    try:
        real = os.path.realpath(cur)
    except (OSError, ValueError) as e:
        raise PathTraversalError(f"cannot resolve {cur!r}: {e}") from e
    return os.path.join(real, *reversed(tail)) if tail else real


def validate_memory_path(candidate: str | Path, layout: MemoryLayout) -> Path:
    """candidate 必須在記憶資料夾裡（含資料夾本身；相對路徑從資料夾算起）。回傳正規化後的絕對路徑；
    不合格丟 PathTraversalError。三層都過才算過。"""
    raw = os.fspath(candidate)
    _clean_input(raw)
    target = raw if os.path.isabs(raw) else os.path.join(layout.dir, raw)
    absolute = os.path.abspath(target)
    root = os.path.abspath(layout.dir)
    if not _within(os.path.normcase(absolute), os.path.normcase(root)):
        raise PathTraversalError(f"{raw!r} is outside the memory directory")
    if not _within(os.path.normcase(_real_effective(absolute)), os.path.normcase(_real_effective(root))):
        raise PathTraversalError(f"{raw!r} resolves outside the memory directory (symlink or junction)")
    return Path(absolute)


def memory_target(raw: str, base: Path | str, layout: MemoryLayout) -> Path | None:
    """權限引擎用：工具的路徑參數（相對路徑從 base，也就是工作資料夾算起，和工具自己的解析一致）指向記憶資料夾嗎？
    回傳 None：不在資料夾的字面範圍裡，照一般規則判定。回傳路徑：在裡面，而且三層驗證都過。
    丟 PathTraversalError：字面上在資料夾裡，卻驗證失敗（引擎要拒絕，不能退回一般規則）。
    `..` 要用原字串檢查：先被 abspath 抹平的話，symlink 加 .. 實際會落在別處。"""
    if not layout.enabled or not isinstance(raw, str):
        return None
    text = raw
    if text == "~" or text.startswith(("~/", "~\\") if os.name == "nt" else "~/"):
        text = os.path.expanduser(text)
    try:
        absolute = os.path.abspath(text if os.path.isabs(text) else os.path.join(base, text))
        root = os.path.abspath(layout.dir)
    except (ValueError, OSError):
        return None
    if not _within(os.path.normcase(absolute), os.path.normcase(root)):
        return None
    _clean_input(raw)
    return validate_memory_path(absolute, layout)


# ---- 掃描與索引 --------------------------------------------------------------

def _read_head(path: Path) -> str:
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        return "".join(islice(f, HEADER_LINES))


def scan_headers(layout: MemoryLayout) -> list[MemoryHeader]:
    """資料夾裡每個主題檔的標題（只讀前 30 行）。不含 MEMORY.md 與 logs/；team/ 只在團隊開啟時掃；
    不進入以點開頭的資料夾（.git）；每個檔案都要通過路徑驗證。新的在前，最多 MAX_HEADERS 個。"""
    if not layout.enabled or not layout.dir.is_dir():
        return []
    found: list[MemoryHeader] = []
    for dirpath, dirnames, filenames in os.walk(layout.dir, followlinks=False):
        here = Path(dirpath)
        rel_dir = here.relative_to(layout.dir).as_posix()
        depth = 0 if rel_dir == "." else rel_dir.count("/") + 1
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != LOGS_DIR_NAME and depth < MAX_SCAN_DEPTH
                             and not (depth == 0 and d == TEAM_DIR_NAME and layout.team_dir is None))
        for fn in sorted(filenames):
            if not fn.lower().endswith(".md") or fn.lower() == INDEX_NAME.lower():
                continue
            try:
                path = validate_memory_path(here / fn, layout)
                mtime = path.stat().st_mtime
                meta = parse_frontmatter(_read_head(path))
            except (PathTraversalError, OSError):
                continue
            rel = path.relative_to(os.path.abspath(layout.dir)).as_posix()
            kind = meta.get("type", "").strip().lower()
            found.append(MemoryHeader(
                rel=rel, path=path, name=meta.get("name", "").strip() or path.stem,
                description=" ".join(meta.get("description", "").split()),
                type=cast(MemoryType, kind) if kind in MEMORY_TYPES else None,
                ownership="team" if rel.startswith(TEAM_DIR_NAME + "/") else "private", mtime=mtime))
    found.sort(key=lambda h: (-h.mtime, h.rel))
    return found[:MAX_HEADERS]


def _index_lines(path: Path, layout: MemoryLayout) -> tuple[list[str], bool]:
    """一份索引檔的非空行，以及是否讀到上限就停了（檔案比上限大）。不存在、讀不到、驗證不過：空。"""
    try:
        validate_memory_path(path, layout)
        with open(path, "rb") as f:
            raw = f.read(INDEX_MAX_BYTES + 1)
    except (PathTraversalError, OSError):
        return [], False
    over = len(raw) > INDEX_MAX_BYTES
    text = raw.decode("utf-8-sig", errors="replace")
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return (lines[:-1] if over else lines), over


def load_index(layout: MemoryLayout) -> str:
    """私有 MEMORY.md，接著團隊的（若開啟）。合計最多 200 行與 25 KB，先到的那個上限截斷，
    截斷時最後附一行警告。沒有任何索引檔時回空字串。"""
    if not layout.enabled:
        return ""
    lines: list[str] = []
    over = False
    for src in (layout.dir / INDEX_NAME, *((layout.team_dir / INDEX_NAME,) if layout.team_dir else ())):
        got, big = _index_lines(src, layout)
        lines += got
        over = over or big
    shown: list[str] = []
    used = 0
    for ln in lines:
        size = len(ln.encode("utf-8")) + 1
        if len(shown) >= INDEX_MAX_LINES or used + size > INDEX_MAX_BYTES:
            over = True
            break
        shown.append(ln)
        used += size
    if over:
        shown.append(INDEX_TRUNCATED)
    return "\n".join(shown)


def legacy_memory_notice(workdir: Path | str, layout: MemoryLayout, home: Path | None = None) -> str:
    """舊版放在 <repo 根>/.agent/memory 與 ~/.agent/memory 的記憶：還有 .md 檔就回一行提示，沒有就回空字串。
    penna 不再讀它們，也不搬、不刪。"""
    if not layout.enabled:
        return ""
    candidates = [git_repo_root(workdir) / ".agent" / "memory", (home if home is not None else Path.home()) / ".agent" / "memory"]
    found: list[tuple[Path, int]] = []
    for d in dict.fromkeys(candidates):
        try:
            n = sum(1 for p in d.rglob("*.md") if p.is_file())
        except OSError:
            continue
        if n:
            found.append((d, n))
    if not found:
        return ""
    where = "、".join(f"{d}（{n} 個 .md）" for d, n in found)
    return f"舊的記憶資料夾 {where} 不會再被讀取，penna 也不會搬動或刪除。新的記憶資料夾是 {layout.dir}；需要的話請自己複製過去。"


# ---- 系統提示段落 ------------------------------------------------------------

_TYPES_TEXT = """\
## Types of memory
- user: who the user is: role, goals, expertise, preferences. Save it when you learn a detail that should change how you work with them.
- feedback: guidance the user gave about how to work with you. Save corrections AND confirmations of a non-obvious choice you made. Body: the rule, then a `**Why:**` line (the reason the user gave) and a `**How to apply:**` line (when it applies).
- project: ongoing work, goals, deadlines and decisions that the code and git history do not show. Turn relative dates ("Thursday", "next week") into absolute dates (YYYY-MM-DD) before saving. Body: the fact or decision, then `**Why:**` and `**How to apply:**` lines.
- reference: where information lives outside the project (a dashboard, a tracker, a shared document) and what it is for.

## What not to save
Even if the user asks you to save one of these, ask what was surprising or non-obvious in it and save that instead.
- Code patterns, conventions, architecture, file paths: read them from the project when needed.
- Git history and who changed what: use git.
- Debugging solutions and fix recipes: the fix is in the code and the commit message.
- Anything already in AGENTS.md or agent.md.
- Details of the current task or conversation, which a plan or task list should hold.
- Secrets (keys, tokens, passwords) and personal data that the memory does not need."""

_SAVE_TEXT = """\
## How to save a memory
Saving takes two steps.
1. Write the memory to its own file in the directory above, named `<type>_<topic>.md` (for example `feedback_testing.md`), with this frontmatter and then the body:
---
name: short title
description: one line that lets a later conversation judge whether the memory is relevant
type: user | feedback | project | reference
---
2. Add one line to `MEMORY.md` in the same directory: `- [Title](file.md) — one-line hook`, under 150 characters. MEMORY.md is only an index: it has no frontmatter and never holds a memory itself.
Before you write, look for an existing memory on the same topic (Glob, Grep, Read) and update it instead of creating a duplicate. Delete a memory, and its MEMORY.md line, when it turns out to be wrong or outdated.
MEMORY.md is loaded into every conversation. Lines after the 200th, or past 25 KB, are cut."""

_USE_TEXT = """\
## When to use memory
Use it when a memory looks relevant, when the user refers to earlier work, and always when the user asks you to remember or recall something. If the user tells you to ignore memory, do not read or mention it.
A memory is a fact from the day it was written. If a memory has an age warning, or names a file, function or flag, check it against the current code before you rely on it. If it conflicts with what you see now, trust what you see and update or delete the memory."""

_TEAM_TEXT = """\
## Team memory
The folder `{team_dir}` holds memories shared with teammates; its index is `team/MEMORY.md`. Save to it only when the user asks you to share something with the team.
Before you save a private feedback memory, check the team memory for a rule that conflicts with it. If one does, do not save the private memory silently; tell the user about the conflict."""

_LOG_TEXT = """\
## Daily log mode
In this mode you only append notes to a log file under `{dir}` named `logs/YYYY/MM/YYYY-MM-DD.md`, using the date after `Today:` in <env>. Do not edit the topic files; a later consolidation step turns the logs into topic files."""


def memory_prompt_section(layout: MemoryLayout, index_text: str) -> str:
    """系統提示裡的記憶段落：固定說明加索引內容。固定部分只隨資料夾路徑與兩個旗標變；
    日誌段落只寫檔名的格式、不寫今天的日期，系統提示才不會每天變、引擎的前綴快取才有用。
    layout.enabled 是 False 時回空字串。"""
    if not layout.enabled:
        return ""
    parts = [
        "<memory>",
        "# Auto memory",
        f"You have a persistent, file-based memory in `{layout.dir}`. It lasts across conversations. "
        "The directory may not exist yet; Write creates it. Read, Write, Edit, Grep and Glob work on it "
        "without asking the user. There is no separate memory tool. "
        "Keep it so that a later conversation knows who the user is, how they want you to work, what to repeat "
        "or avoid, and the context behind their work.",
        _TYPES_TEXT,
        _SAVE_TEXT,
        _USE_TEXT,
    ]
    if layout.team_dir is not None:
        parts.append(_TEAM_TEXT.format(team_dir=layout.team_dir))
    if layout.daily_log:
        parts.append(_LOG_TEXT.format(dir=layout.dir))
    parts.append("## MEMORY.md (the index)\n" + (index_text if index_text.strip() else "(empty: nothing saved yet)"))
    parts.append("</memory>")
    return "\n\n".join(parts)


# ---- 挑選 -------------------------------------------------------------------

def _tokens(text: str) -> set[str]:
    """英數字詞（長度 >= 2）加上中日韓文字的二字組。"""
    low = text.lower()
    toks = {w for w in re.findall(r"[a-z0-9_]+", low) if len(w) >= 2}
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff]+", low):
        if len(run) == 1:
            toks.add(run)
        toks.update(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def keyword_select(headers: list[MemoryHeader], user_prompt: str, limit: int) -> list[MemoryHeader]:
    """關鍵字重疊評分：name 權重 2，description 與檔名權重 1；同分維持原順序（新的在前）。"""
    if limit <= 0:
        return []
    want = _tokens(user_prompt)
    if not want:
        return []
    scored: list[tuple[int, int, MemoryHeader]] = []
    for i, h in enumerate(headers):
        strong = _tokens(h.name)
        weak = _tokens(h.description + " " + h.rel.removesuffix(".md").replace("-", " ").replace("/", " "))
        score = 2 * len(want & strong) + len(want & (weak - strong))
        if score > 0:
            scored.append((-score, i, h))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [h for _, _, h in scored[:limit]]


SELECT_SYSTEM = ("You pick which saved memories are relevant to the user's next message. "
                 "Reply with JSON only: a list of the chosen entries' index numbers, e.g. [0, 3]. "
                 "Reply [] when none is relevant.")


def _catalog(h: MemoryHeader, index: int) -> dict[str, Any]:
    return {"index": index, "scope": h.ownership, "slug": h.rel, "name": h.name, "description": h.description,
            "type": h.type}


async def _ask_model(model: Any, catalog: list[dict[str, Any]], user_prompt: str, limit: int) -> str:
    from ..runtime import events as ev

    messages = [{"role": "system", "content": SELECT_SYSTEM},
                {"role": "user", "content": f"Pick at most {limit}.\n<memories>\n"
                 + "\n".join(json.dumps(c, ensure_ascii=False) for c in catalog)
                 + f"\n</memories>\n<user-message>\n{user_prompt}\n</user-message>"}]
    return await ev.stream_text(model.stream(messages, []))


def _extract_json(text: str) -> Any:
    """從模型回覆取出 JSON（容許 ``` 圍欄或前後說明文字）；找不到時丟 ValueError。"""
    s = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    if fence:
        s = fence.group(1).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    for open_, close in (("[", "]"), ("{", "}")):
        a, b = s.find(open_), s.rfind(close)
        if a != -1 and b > a:
            try:
                return json.loads(s[a:b + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("no JSON in model reply")


def _parse_selection(reply: str, candidates: list[MemoryHeader], limit: int) -> list[MemoryHeader]:
    data = _extract_json(reply)
    if isinstance(data, dict):
        data = next((data[k] for k in ("selected", "indices", "memories", "slugs") if k in data), None)
    if not isinstance(data, list):
        raise ValueError("selection must be a JSON list")
    by_key: dict[str, MemoryHeader] = {}
    for h in candidates:
        by_key.setdefault(h.rel, h)
        by_key.setdefault(h.rel.removesuffix(".md"), h)
        by_key.setdefault(h.name, h)
    out: list[MemoryHeader] = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("index", item.get("slug"))
        hit: MemoryHeader | None = None
        if isinstance(item, bool):
            hit = None
        elif isinstance(item, int):
            hit = candidates[item] if 0 <= item < len(candidates) else None
        elif isinstance(item, str):
            hit = by_key.get(item.strip())
            if hit is None and item.strip().isdigit():
                n = int(item.strip())
                hit = candidates[n] if n < len(candidates) else None
        if hit is not None and hit not in out:
            out.append(hit)
    if data and not out:
        raise ValueError("selection matched no memory")
    return out[:limit]


@dataclass(frozen=True)
class MemorySelection:
    """挑選結果。method：model（模型挑，含明確回空清單）、keyword（沒有模型，或模型出錯、回覆無效而退回關鍵字評分）、
    none（沒有任何可挑的）。"""
    headers: list[MemoryHeader]
    method: Literal["model", "keyword", "none"]


async def select_relevant_memories(headers: list[MemoryHeader], user_prompt: str, model: Any = None,
                                   max_selected: int = 5) -> MemorySelection:
    if max_selected <= 0 or not headers:
        return MemorySelection([], "none")
    if model is not None:
        try:
            reply = await _ask_model(model, [_catalog(h, i) for i, h in enumerate(headers)], user_prompt, max_selected)
            return MemorySelection(_parse_selection(reply, headers, max_selected), "model")
        except Exception:  # noqa: BLE001  模型錯誤、無效 JSON 都退回關鍵字評分
            pass
    return MemorySelection(keyword_select(headers, user_prompt, max_selected), "keyword")


def _attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def render_selected_memories(headers: list[MemoryHeader], layout: MemoryLayout | None = None) -> str:
    """挑中的記憶全文（現在才讀檔）。給了 layout 就再驗證一次路徑；讀不到或驗證不過的略過。"""
    parts = ["<selected-memories>",
             "以下是與這次輸入相關的記憶全文；與目前的使用者指示衝突時以使用者為準。"]
    shown = 0
    for h in headers:
        try:
            if layout is not None:
                validate_memory_path(h.path, layout)
            body = strip_frontmatter(h.path.read_text(encoding="utf-8-sig", errors="replace")).strip()
        except (PathTraversalError, OSError):
            continue
        parts.append(f'<memory scope="{h.ownership}" name="{_attr(h.name)}" path="{_attr(str(h.path))}">\n{body}\n</memory>')
        shown += 1
    if not shown:
        return ""
    parts.append("</selected-memories>")
    return "\n".join(parts)
