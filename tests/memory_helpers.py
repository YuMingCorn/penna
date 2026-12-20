"""記憶測試共用的小工具：建立 store、寫記憶檔、建立目錄連結（symlink；沒有權限的 Windows 改用 junction）。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from penna.config.defaults import int_constant
from penna.context.frontmatter import parse_simple_frontmatter
from penna.context.memory.store import (
    MEMORY_TYPES,
    FileMemoryStore,
    LayoutSource,
    MemoryHeader,
    Scope,
)
from penna.model.pool import ModelPool
from penna.runtime import events as ev


class _NoPick:
    name = "no-pick"

    async def stream(self, messages, tools):
        yield ev.TextDelta(text="no idea")   # 不是合法的挑選：記憶挑選退回關鍵字評分


def keyword_pool() -> ModelPool:
    """記憶挑選只能用關鍵字評分的模型池：classifier 角色的模型永遠回無效的答案，主模型的腳本不會被挑選吃掉。"""
    return ModelPool.single(_NoPick())


def store_at(directory: Path, *, scope: Scope = "project", source: LayoutSource = "default") -> FileMemoryStore:
    """直接指定記憶資料夾的 store（不經過 resolve_stores 的優先序）。"""
    return FileMemoryStore(Path(os.path.abspath(directory)), scope, source)


class InMemoryStore:
    """MemoryStore 的測試替身：不是檔案的後端，主題與索引都放在記憶體裡。topics 是 rel → (全文, mtime)。"""

    def __init__(self, scope: Scope = "project", topics: Mapping[str, tuple[str, float]] | None = None,
                 index: str = "") -> None:
        self.scope = scope
        self.topics = dict(topics or {})
        self.index = index

    def headers(self) -> list[MemoryHeader]:
        found = []
        for rel, (text, mtime) in self.topics.items():
            meta = parse_simple_frontmatter(text)
            kind = meta.get("type", "").strip().lower()
            found.append(MemoryHeader(
                rel=rel, name=meta.get("name", "").strip() or PurePosixPath(rel).stem,
                description=" ".join(meta.get("description", "").split()),
                type=kind if kind in MEMORY_TYPES else None, mtime=mtime, scope=self.scope))  # type: ignore[arg-type]
        found.sort(key=lambda h: (-h.mtime, h.rel))
        return found[:int_constant("MEMORY_MAX_HEADERS")]

    def read(self, rel: str) -> str | None:
        entry = self.topics.get(rel)
        return None if entry is None else entry[0]

    def index_text(self) -> str:
        return self.index


def make_dir_link(target: Path, link: Path) -> bool:
    """目錄 symlink；Windows 沒有建立 symlink 的權限時改用 junction。成功回 True；這個系統都建不出來回 False。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        if os.name != "nt":
            return False
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return True
    except OSError:
        return False


def write_md(path: Path, body: str = "body", **meta: str) -> Path:
    """寫一個記憶檔：有 meta 時加 frontmatter。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = "".join(f"{k}: {v}\n" for k, v in meta.items())
    path.write_text(f"---\n{head}---\n\n{body}\n" if meta else f"{body}\n", encoding="utf-8")
    return path
