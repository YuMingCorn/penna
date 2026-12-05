"""記憶測試共用的小工具：建立 layout、寫記憶檔、建立目錄連結（symlink；沒有權限的 Windows 改用 junction）。"""

from __future__ import annotations

import os
from pathlib import Path

from penna.context.memory import MemoryLayout
from penna.model.pool import ModelPool
from penna.runtime import events as ev


class _NoPick:
    name = "no-pick"

    async def stream(self, messages, tools):
        yield ev.TextDelta(text="no idea")   # 不是合法的挑選：記憶挑選退回關鍵字評分


def keyword_pool() -> ModelPool:
    """記憶挑選只能用關鍵字評分的模型池：classifier 角色的模型永遠回無效的答案，主模型的腳本不會被挑選吃掉。"""
    return ModelPool.single(_NoPick())


def layout_at(directory: Path, *, enabled: bool = True, team: bool = False, daily_log: bool = False) -> MemoryLayout:
    """直接指定記憶資料夾的 layout（不經過 resolve_layout 的優先序）。"""
    d = Path(os.path.abspath(directory))
    return MemoryLayout(enabled=enabled, dir=d, team_dir=d / "team" if team else None, daily_log=daily_log,
                        source="default")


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
