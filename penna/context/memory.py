"""三層記憶：啟動時掃描、frontmatter 解析、依使用者輸入挑選相關記憶。

層級（memory_dirs 的順序）：
  user     ~/.agent/memory/
  project  <repo 根>/.agent/memory/（repo 根見 project.git_repo_root；不在 repo 裡就是工作目錄）
  team     明確指定的目錄、環境變數 AGENT_TEAM_MEMORY_DIR，或 <repo 根>/.agent/team-memory/
           （通常是指向共用目錄的 symlink 或 Windows junction；壞掉或循環的連結會被略過，不會讓掃描失敗）

每個主題一個 .md（索引 MEMORY.md 本身不算），frontmatter 可有：
  name、description、tags（[a, b]、a, b 或 YAML 清單）、always_load（true / yes / 1 / on）

挑選：always_load 的一律帶上；其餘有模型時請模型從精簡目錄挑，模型失敗或回傳無效 JSON
時退回關鍵字重疊評分（結果可重現）。
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from ..runtime import events as ev
from .project import memory_dirs, parse_frontmatter, strip_frontmatter, team_memory_dir

Scope = Literal["project", "user", "team"]
SCOPES = ("project", "user", "team")
INDEX_NAME = "MEMORY.md"
TRUE_WORDS = ("true", "yes", "1", "on")
# IO_REPARSE_TAG_SYMLINK、IO_REPARSE_TAG_MOUNT_POINT（junction）；stat 模組只在 Windows 上提供這兩個常數
LINK_REPARSE_TAGS = (0xA000000C, 0xA0000003)

__all__ = ["MemoryEntry", "MemorySelection", "memory_dirs", "team_memory_dir", "parse_tags", "scan_memories",
           "scan_memory_dirs", "select_relevant_memories", "keyword_select", "render_selected_memories"]


@dataclass(frozen=True)
class MemoryEntry:
    scope: Scope
    slug: str
    path: Path
    name: str
    description: str
    tags: tuple[str, ...]
    always_load: bool
    body: str
    is_symlink: bool

    def catalog(self, index: int) -> dict[str, Any]:
        return {"index": index, "scope": self.scope, "slug": self.slug, "name": self.name,
                "description": self.description, "tags": list(self.tags)}


def parse_tags(raw: str) -> tuple[str, ...]:
    """frontmatter 的 tags 值：`[a, b]`、`a, b` 或 YAML 清單（parse_frontmatter 會併成 `- a - b`）。"""
    val = raw.strip()
    if val.startswith("[") and val.endswith("]"):
        val = val[1:-1]
    parts = re.split(r"(?:^|\s)-\s+", val) if val.startswith("-") else val.split(",")
    out: list[str] = []
    for p in parts:
        tag = p.strip().strip("\"'").strip()
        if tag and tag not in out:
            out.append(tag)
    return tuple(out)


def _safe_resolve(p: Path) -> Path | None:
    """解析 symlink；不存在、壞掉或循環時回傳 None。"""
    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_dir() else None


def _is_link(p: Path) -> bool:
    """symlink 或 Windows junction（Python 3.11 沒有 Path.is_junction，所以看 reparse tag）。"""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in LINK_REPARSE_TAGS


def _iter_md(root: Path) -> list[Path]:
    """root 底下的 .md（遞迴，但不進入 symlink / junction 子目錄，避免循環）；依相對路徑排序。"""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not _is_link(Path(dirpath) / d))
        for fn in filenames:
            if fn.lower().endswith(".md") and fn != INDEX_NAME:
                found.append(Path(dirpath) / fn)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def _read_entry(scope: str, root: Path, md: Path, dir_is_link: bool) -> MemoryEntry:
    text = md.read_text(encoding="utf-8-sig", errors="replace")
    meta = parse_frontmatter(text)
    slug = md.relative_to(root).with_suffix("").as_posix()
    return MemoryEntry(
        scope=cast(Scope, scope),
        slug=slug,
        path=md,
        name=meta.get("name") or md.stem,
        description=" ".join(meta.get("description", "").split()),
        tags=parse_tags(meta.get("tags", "")),
        always_load=meta.get("always_load", meta.get("always-load", "")).strip().lower() in TRUE_WORDS,
        body=strip_frontmatter(text).strip(),
        is_symlink=dir_is_link or _is_link(md),
    )


def scan_memory_dirs(dirs: dict[str, Path], errors: list[str] | None = None) -> list[MemoryEntry]:
    """掃描 {scope: 目錄}；同一個實體檔案（例如 team symlink 指回專案目錄）只收一次。"""
    entries: list[MemoryEntry] = []
    seen: set[Path] = set()
    for scope, d in dirs.items():
        if scope not in SCOPES:
            continue
        root = _safe_resolve(Path(d))
        if root is None:
            if _is_link(Path(d)) and errors is not None:
                errors.append(f"{d}: {scope} 記憶目錄的 symlink 無法解析（壞掉或循環），已略過")
            continue
        dir_is_link = _is_link(Path(d))
        for md in _iter_md(root):
            try:
                key = md.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if key in seen:
                continue
            seen.add(key)
            try:
                entries.append(_read_entry(scope, root, md, dir_is_link))
            except OSError as e:
                if errors is not None:
                    errors.append(f"{md}: {e}")
    return entries


def scan_memories(workdir: Path, home: Path | None = None, team_dir: Path | str | None = None) -> list[MemoryEntry]:
    return scan_memory_dirs(memory_dirs(Path(workdir), home, team_dir))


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


def keyword_select(entries: list[MemoryEntry], user_prompt: str, limit: int) -> list[MemoryEntry]:
    """關鍵字重疊評分：tags 與 name 權重 2，description / slug 權重 1；同分維持原順序。"""
    if limit <= 0:
        return []
    want = _tokens(user_prompt)
    if not want:
        return []
    scored: list[tuple[int, int, MemoryEntry]] = []
    for i, e in enumerate(entries):
        strong = _tokens(" ".join(e.tags) + " " + e.name)
        weak = _tokens(e.description + " " + e.slug.replace("-", " ").replace("/", " "))
        score = 2 * len(want & strong) + len(want & (weak - strong))
        if score > 0:
            scored.append((-score, i, e))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [e for _, _, e in scored[:limit]]


SELECT_SYSTEM = ("You pick which saved memories are relevant to the user's next message. "
                 "Reply with JSON only: a list of the chosen entries' index numbers, e.g. [0, 3]. "
                 "Reply [] when none is relevant.")


async def _ask_model(model: Any, catalog: list[dict[str, Any]], user_prompt: str, limit: int) -> str:
    messages = [{"role": "system", "content": SELECT_SYSTEM},
                {"role": "user", "content": f"Pick at most {limit}.\n<memories>\n"
                 + "\n".join(json.dumps(c, ensure_ascii=False) for c in catalog)
                 + f"\n</memories>\n<user-message>\n{user_prompt}\n</user-message>"}]
    parts: list[str] = []
    async for e in model.stream(messages, []):
        if isinstance(e, ev.TextDelta):
            parts.append(e.text)
    return "".join(parts)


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


def _parse_selection(reply: str, candidates: list[MemoryEntry], limit: int) -> list[MemoryEntry]:
    data = _extract_json(reply)
    if isinstance(data, dict):
        data = next((data[k] for k in ("selected", "indices", "memories", "slugs") if k in data), None)
    if not isinstance(data, list):
        raise ValueError("selection must be a JSON list")
    by_key: dict[str, MemoryEntry] = {}
    for e in candidates:
        by_key.setdefault(e.slug, e)
        by_key.setdefault(f"{e.scope}:{e.slug}", e)
        by_key.setdefault(e.name, e)
    out: list[MemoryEntry] = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("index", item.get("slug"))
        hit: MemoryEntry | None = None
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
    """挑選結果。method 是 entries 裡非 always_load 的部分怎麼挑的：model（模型挑，含明確回空清單）、
    keyword（沒有模型，或模型出錯、回覆無效而退回關鍵字評分）、always_load（名額被 always_load 佔滿或沒有其他候選，
    沒有評分這一步）、none（沒有任何可挑的）。"""
    entries: list[MemoryEntry]
    method: Literal["model", "keyword", "always_load", "none"]


async def select_relevant_memories(entries: list[MemoryEntry], user_prompt: str, model: Any = None,
                                   max_selected: int = 5) -> MemorySelection:
    """always_load 的先放（最多 max_selected 個），剩下的名額由模型或關鍵字評分挑。"""
    if max_selected <= 0 or not entries:
        return MemorySelection([], "none")
    chosen = [e for e in entries if e.always_load][:max_selected]
    rest = [e for e in entries if not e.always_load]
    room = max_selected - len(chosen)
    if room <= 0 or not rest:
        return MemorySelection(chosen, "always_load")
    picked: list[MemoryEntry] | None = None
    if model is not None:
        try:
            reply = await _ask_model(model, [e.catalog(i) for i, e in enumerate(rest)], user_prompt, room)
            picked = _parse_selection(reply, rest, room)
        except Exception:  # noqa: BLE001  模型錯誤、無效 JSON 都退回關鍵字評分
            picked = None
    if picked is not None:
        return MemorySelection(chosen + picked, "model")
    return MemorySelection(chosen + keyword_select(rest, user_prompt, room), "keyword")


def _attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def render_selected_memories(entries: list[MemoryEntry]) -> str:
    if not entries:
        return ""
    parts = ["<selected-memories>",
             "以下是與這次輸入相關的記憶全文；與目前的使用者指示衝突時以使用者為準。"]
    for e in entries:
        parts.append(f'<memory scope="{e.scope}" name="{_attr(e.name)}" path="{_attr(str(e.path))}">\n'
                     f"{e.body}\n</memory>")
    parts.append("</selected-memories>")
    return "\n".join(parts)
