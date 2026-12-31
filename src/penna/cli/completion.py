"""Prompt-toolkit autocomplete for slash commands, file mentions, and attachments."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from penna.tools.files import ignored_dirs, walk_files

if TYPE_CHECKING:
    from prompt_toolkit.completion import CompleteEvent, Completer, Completion
    from prompt_toolkit.document import Document

AT_PATH_MAX_ENTRIES = 200
AT_SCAN_MAX_FILES = 20_000      # 遞迴找檔案最多看這麼多個，大型專案也不會卡住輸入
AT_SCAN_TTL_S = 5.0             # 檔案清單快取幾秒：每打一個字不用重新走一次目錄
AT_SCAN_BUDGET_S = 0.5          # 一次掃描最多花這麼久；超過就用已經找到的
_scan_cache: dict[str, tuple[float, list[str]]] = {}
Denied = Callable[[Path], bool] | None
SlashCommands = Sequence[tuple[str, str]] | Callable[[], Sequence[tuple[str, str]]]
# 「/model 」後面的子指令。list 放第一個：選單開著直接按 Enter 時跑的是列出節點，和以前只打 /model 一樣。
MODEL_SUBCOMMANDS: tuple[tuple[str, str], ...] = (
    ("list", "列出模型節點與角色分流"),
    ("add", "新增模型節點（不帶參數會一步步問）"),
    ("use", "把主模型換成某個節點或模型"),
    ("route", "把某個角色分流到某個節點"),
    ("test", "探測節點的健康與上下文視窗"),
    ("remove", "移除本機設定裡的節點"),
)


def fuzzy_rank(query: str, text: str) -> float | None:
    """越小越前面；None 是不符合。檔名/冒號項目開頭 < 包含 < 全名開頭 < 全名包含 < 依序出現。"""
    q, t = query.lower(), text.lower()
    if not q:
        return 0.0
    base = t.rstrip("/").rsplit("/", 1)[-1]
    leaf = base.rsplit(":", 1)[-1] if ":" in base else base
    for rank, hit in enumerate((
        base.startswith(q) or leaf.startswith(q),
        q in base,
        t.startswith(q),
        q in t,
    )):
        if hit:
            return float(rank)
    pos, gaps = -1, 0
    for ch in q:
        nxt = t.find(ch, pos + 1)
        if nxt < 0:
            return None
        gaps += nxt - pos - 1
        pos = nxt
    return 4.0 + gaps / (len(t) + 1)


def project_files(workdir: Path) -> list[str]:
    """工作目錄底下的檔案（相對路徑，用 /）：略過 .gitignore 列的目錄、隱藏檔與 PRUNE_DIRS。
    讀取拒絕規則不在這裡套用：規則可能改變，快取不能存著舊的結果。"""
    key = str(workdir)
    now = time.perf_counter()
    hit = _scan_cache.get(key)
    if hit is not None and now - hit[0] < AT_SCAN_TTL_S:
        return hit[1]
    files: list[str] = []
    started = time.perf_counter()
    for entry in walk_files(workdir, ignored_dirs(workdir), hidden=False):
        files.append(Path(os.path.relpath(entry.path, workdir)).as_posix())
        if len(files) >= AT_SCAN_MAX_FILES or time.perf_counter() - started > AT_SCAN_BUDGET_S:
            break
    _scan_cache[key] = (now, files)
    return files


def scan_is_cached(workdir: Path) -> bool:
    hit = _scan_cache.get(str(workdir))
    return hit is not None and time.perf_counter() - hit[0] < AT_SCAN_TTL_S


def at_path_candidates(workdir: Path, partial: str, denied: Denied = None) -> list[tuple[str, bool]]:
    """空的或以 / 結尾就列那一層目錄；否則先列這一層開頭符合的，再接整個專案裡模糊符合的檔案。"""
    norm = partial.replace("\\", "/")
    listed = _one_level(workdir, norm, denied)
    if not norm or norm.endswith("/") or norm.startswith(("/", ".")):
        return listed                       # 瀏覽目錄、絕對路徑、隱藏檔與 ../ 都只看那一層
    seen = {rel for rel, _ in listed}
    scored = []
    for rel in project_files(workdir):
        rank = fuzzy_rank(norm, rel)
        if rank is not None and rel not in seen:
            scored.append((rank, len(rel), rel))
    scored.sort()
    found = listed[:]
    for _, _, rel in scored:
        if len(found) >= AT_PATH_MAX_ENTRIES:
            break
        if denied is None or not denied(Path(os.path.realpath(workdir / rel))):
            found.append((rel, False))
    return found[:AT_PATH_MAX_ENTRIES]


def _one_level(workdir: Path, norm: str, denied: Denied = None) -> list[tuple[str, bool]]:
    head, _, prefix = norm.rpartition("/")
    base = workdir / head if head else workdir
    if norm.startswith("/"):
        base = Path(head or "/")
    try:
        entries = list(os.scandir(base))
    except OSError:
        return []
    skip = ignored_dirs(workdir)
    low = prefix.lower()
    shown_head = head + "/" if head else ""
    found: list[tuple[str, bool]] = []
    for entry in entries:
        name = entry.name
        if name in skip or not name.lower().startswith(low):
            continue
        if name.startswith(".") and not prefix.startswith("."):
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        if not is_dir and denied is not None and denied(Path(os.path.realpath(entry.path))):
            continue
        found.append((shown_head + name + ("/" if is_dir else ""), is_dir))
    found.sort(key=lambda it: (not it[1], it[0].lower()))
    return found[:AT_PATH_MAX_ENTRIES]


def slash_matches(commands: Sequence[tuple[str, str]], text: str) -> list[tuple[str, str]]:
    """開頭符合的照原順序在前，其餘依模糊比對的分數排；比對時不看開頭的 /。"""
    query = text[1:]
    scored = [(rank, i) for i, (name, _) in enumerate(commands)
              if (rank := fuzzy_rank(query, name[1:])) is not None]
    scored.sort()
    return [commands[i] for _, i in scored]


def with_alias_matches(commands: Sequence[tuple[str, str]], aliases: Mapping[str, str],
                       text: str) -> list[tuple[str, str]]:
    """slash_matches 再加上別名（/q、/config）：只在查詢字非空、別名以它開頭、目標指令在清單裡時才列，
    排在開頭符合的指令之後、模糊結果之前；和輸入完全相同的別名排第一個。說明沿用目標指令的。"""
    matches = slash_matches(commands, text)
    low = text.lower()
    if len(low) < 2:
        return matches
    descs = {name.lower(): desc for name, desc in commands}
    hits = [(alias, f"{descs[target.lower()]}（同 {target}）") for alias, target in aliases.items()
            if alias.lower().startswith(low) and target.lower() in descs and alias.lower() not in descs]
    hits.sort(key=lambda hit: hit[0].lower() != low)
    cut = next((i for i, (name, _) in enumerate(matches) if not name.lower().startswith(low)), len(matches))
    return matches[:cut] + hits + matches[cut:]


def model_subcommand_matches(text: str) -> list[tuple[str, str]] | None:
    """輸入是「/model 」加上還沒打完的子指令時，回傳開頭符合的子指令；不是這種輸入時回 None。"""
    head, sep, rest = text.partition(" ")
    if head.lower() != "/model" or not sep or any(ch.isspace() for ch in rest):
        return None
    low = rest.lower()
    return [(name, desc) for name, desc in MODEL_SUBCOMMANDS if name.startswith(low)]


def attach_path_partial(text: str) -> str | None:
    """Return the first-argument path prefix for '/attach <path>', or None outside that position."""
    head, sep, rest = text.partition(" ")
    if head.lower() != "/attach" or not sep:
        return None
    stripped = rest.lstrip(" ")
    if stripped.startswith(('"', "'")):
        quote = stripped[0]
        inner = stripped[1:]
        if quote in inner:
            return None
        return inner
    if any(ch.isspace() for ch in stripped):
        return None
    return stripped


DEFAULT_ALIASES: dict[str, str] = {
    "/quit": "/exit",
    "/q": "/exit",
    "/tokens": "/usage",
    "/cost": "/usage",
    "/ls-sessions": "/sessions",
    "/perm": "/permissions",
    "/rules": "/permissions",
    "/config": "/settings",
}


def make_completer(commands: SlashCommands, workdir: Path,
                   read_denied: Callable[[], Denied] | None = None,
                   aliases: Mapping[str, str] | None = None,
                   *, is_remote: bool | Callable[[], bool] = False) -> Completer:
    """commands 可以是固定的清單，也可以是每次補全時才呼叫的函式（Skill 熱載入後，補全清單馬上跟著變）。
    read_denied 每次掃描前取一次讀取拒絕規則（規則可能在對話中改變）。
    aliases 是別名 → 指令名稱；沒給時用內建指令的別名表。"""
    from prompt_toolkit.completion import Completer, Completion

    def current_commands() -> Sequence[tuple[str, str]]:
        return commands() if callable(commands) else commands

    def current_aliases() -> Mapping[str, str]:
        return DEFAULT_ALIASES if aliases is None else aliases

    def last_word(text: str) -> str:
        return text.rsplit(None, 1)[-1] if text.strip() and not text[-1].isspace() else ""

    def at_disabled() -> bool:
        return bool(is_remote()) if callable(is_remote) else bool(is_remote)

    class ReplCompleter(Completer):
        async def get_completions_async(
            self,
            document: Document,
            complete_event: CompleteEvent,
        ) -> AsyncGenerator[Completion, None]:
            """要重新掃描專案的 @ 或 /attach 查詢才放到背景執行緒（大型專案第一次掃描不卡住打字）；
            其餘照常同步算完：背景執行時補全狀態會先空著，↑ 這類按鍵會被那個空狀態攔走。"""
            text = document.text_before_cursor
            if last_word(text).startswith("@") or attach_path_partial(text) is not None:
                if at_disabled():
                    return
                if not scan_is_cached(workdir):
                    from prompt_toolkit.completion import ThreadedCompleter
                    async for c in ThreadedCompleter(self).get_completions_async(document, complete_event):
                        yield c
                    return
            for c in self.get_completions(document, complete_event):
                yield c

        def get_completions(
            self,
            document: Document,
            complete_event: CompleteEvent,
        ) -> Iterator[Completion]:
            text = document.text_before_cursor
            word = last_word(text)
            if word.startswith("@"):
                if at_disabled():
                    return
                denied = read_denied() if read_denied is not None else None
                for rel, is_dir in at_path_candidates(workdir, word[1:], denied):
                    yield Completion("@" + rel, start_position=-len(word),
                                     display_meta="目錄" if is_dir else "")
                return
            attach_partial = attach_path_partial(text)
            if attach_partial is not None:
                if at_disabled():
                    return
                denied = read_denied() if read_denied is not None else None
                quoted = text.partition(" ")[2].lstrip(" ").startswith(('"', "'"))
                for rel, is_dir in at_path_candidates(workdir, attach_partial, denied):
                    inserted = f'"{rel}"' if (" " in rel and not quoted and not is_dir) else rel
                    yield Completion(
                        inserted,
                        start_position=-len(attach_partial),
                        display=rel,
                        display_meta="目錄" if is_dir else "",
                    )
                return
            subs = model_subcommand_matches(text)
            if subs is not None:
                partial = text.partition(" ")[2]
                for name, desc in subs:
                    yield Completion(name, start_position=-len(partial), display_meta=desc)
                return
            if word.startswith("/") and (" " in text or not text.startswith("/")):
                # Mid-prompt slash completion: surface Skill commands only so users can compose multiple skills.
                from penna.cli.commands.registry import HANDLERS
                skill_cmds = [(n, d) for n, d in current_commands() if n.lower() not in HANDLERS]
                for name, desc in slash_matches(skill_cmds, word):
                    yield Completion(name + " ", start_position=-len(word), display=name, display_meta=desc)
                return
            if not text.startswith("/") or " " in text:
                return
            for name, desc in with_alias_matches(current_commands(), current_aliases(), text):
                yield Completion(name, start_position=-len(text), display_meta=desc)

    return ReplCompleter()
