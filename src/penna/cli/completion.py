from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..tools.files import ignored_dirs

AT_PATH_MAX_ENTRIES = 200


def at_path_candidates(workdir: Path, partial: str) -> list[tuple[str, bool]]:
    norm = partial.replace("\\", "/")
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
        found.append((shown_head + name + ("/" if is_dir else ""), is_dir))
    found.sort(key=lambda it: (not it[1], it[0].lower()))
    return found[:AT_PATH_MAX_ENTRIES]


def make_completer(commands: list[tuple[str, str]], workdir: Path) -> Any:
    from prompt_toolkit.completion import Completer, Completion

    class ReplCompleter(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            word = text.rsplit(None, 1)[-1] if text.strip() and not text[-1].isspace() else ""
            if word.startswith("@"):
                for rel, is_dir in at_path_candidates(workdir, word[1:]):
                    yield Completion("@" + rel, start_position=-len(word),
                                     display_meta="目錄" if is_dir else "")
                return
            if not text.startswith("/") or " " in text:
                return
            low = text.lower()
            for name, desc in commands:
                if name.lower().startswith(low):
                    yield Completion(name, start_position=-len(text), display_meta=desc)

    return ReplCompleter()
