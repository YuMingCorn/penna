"""測試用：把系統提示的區塊用空行串成一個字串（Agent 組系統訊息時也是這樣串）。"""

from __future__ import annotations

from pathlib import Path

from penna.context.prompt import system_blocks
from penna.tools.shell import Shell


def build_system_prompt(workdir: Path, mode: str, extra: str = "", shell: Shell | None = None,
                        language: str | None = None, profile: str = "coding") -> str:
    return "\n\n".join(text for _, text in
                       system_blocks(workdir, mode, extra, shell=shell, language=language, profile=profile))
