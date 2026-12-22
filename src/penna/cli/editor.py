"""External $VISUAL / $EDITOR helper for composer Ctrl+G draft editing."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from penna.config.primitives import env_raw


def resolve_editor_command(editor: str | Sequence[str] | None = None) -> list[str]:
    """Resolve the external editor command vector ($VISUAL -> $EDITOR -> OS fallback)."""
    if editor is not None and not isinstance(editor, str):
        parts = [str(p) for p in editor if str(p).strip()]
        if parts:
            return parts
    raw = (
        (editor if isinstance(editor, str) else "")
        or env_raw("VISUAL")
        or env_raw("EDITOR")
    ).strip()
    if not raw:
        return ["notepad"] if os.name == "nt" else ["vi"]
    if os.name == "nt":
        parts = [p.strip('"') for p in shlex.split(raw, posix=False) if p.strip('"')]
    else:
        parts = [p for p in shlex.split(raw, posix=True) if p]
    return parts or (["notepad"] if os.name == "nt" else ["vi"])


def edit_text_in_temp_file(
    text: str,
    *,
    editor: str | Sequence[str] | None = None,
    runner: Callable[[list[str]], Any] | None = None,
) -> str:
    """Populate a temporary .md file with `text`, invoke the external editor, read the result, and clean up."""
    cmd = resolve_editor_command(editor)
    run = runner or (lambda argv: subprocess.run(argv, check=False))
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".md",
        prefix="penna-draft-",
        encoding="utf-8",
        delete=False,
    )
    tmp_path = Path(handle.name)
    try:
        handle.write(text)
        handle.close()
        run([*cmd, str(tmp_path)])
        updated = tmp_path.read_text(encoding="utf-8")
        return updated.replace("\r\n", "\n")
    finally:
        if not handle.closed:
            handle.close()
        tmp_path.unlink(missing_ok=True)
