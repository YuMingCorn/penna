"""Small helpers shared by the tests/e2e/test_agent_*.py scenarios.

Everything here only sets up what a user would have on disk (files, settings, a task list) or reads what the model
was sent. Nothing imports penna internals.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

from .harness import (
    RecordedRequest,
    Result,
    ScriptedModelServer,
    Turn,
    message_text,
    run_penna,
)


def write_files(work: Path, files: dict[str, str]) -> Path:
    """Create `files` (relative path -> text) under `work`. Returns `work`."""
    work.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return work


def project_settings(work: Path, data: dict[str, Any]) -> Path:
    """Write the project settings file `<work>/.penna/settings.json` (read because the run uses --trust)."""
    path = work / ".penna" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def py_command(script: str, *args: str) -> str:
    """A shell command that runs `script` with the Python that runs the tests (for the bash or cmd shell penna picks)."""
    return " ".join([f'"{Path(sys.executable).as_posix()}"', script, *args])


def task_dir(work: Path, *, home: Path | None = None, list_name: str = "default") -> Path:
    from penna.utils.project_paths import user_project_dir

    from .harness import _default_home

    resolved_home = home if home is not None else _default_home(work)
    return user_project_dir(work, home=resolved_home) / "tasks" / list_name


def seed_live_task(work: Path, subject: str, *, task_id: str = "1", status: str = "in_progress",
                   owner: str = "lead", home: Path | None = None) -> Path:
    """Put a task on disk as an earlier request of a still-running session would have left it.

    The claim names this test process (alive), so penna does not treat it as left over from a dead session
    and does not put it back to pending at start."""
    path = task_dir(work, home=home) / f"{task_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": task_id, "subject": subject, "status": status, "owner": owner,
                                "ownerPid": os.getpid(), "ownerHost": socket.gethostname()}), encoding="utf-8")
    return path


def read_task(work: Path, task_id: str = "1", *, home: Path | None = None) -> dict[str, Any]:
    data = json.loads((task_dir(work, home=home) / f"{task_id}.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def run_script(work: Path, script: list[Turn], prompt: str, *args: str, strict: bool = True,
               context_window: int | None = None, **kwargs: Any) -> tuple[Result, ScriptedModelServer]:
    """Run penna once against `script`. With `strict`, leaving the run fails when penna asked for more or fewer
    model replies than scripted (so an unexpected extra model call, such as a retry or a held-back answer, is a failure).
    `context_window` is the context size the server tells penna in its model list (like vLLM's `max_model_len`)."""
    with ScriptedModelServer(script, strict=strict, context_window=context_window) as server:
        result = run_penna(work, server, prompt, *args, **kwargs)
    return result, server


def tool_texts(request: RecordedRequest) -> list[str]:
    """The text of every tool-result message in `request`, in order."""
    return [message_text(m) for m in request.messages_of("tool")]


def all_text(request: RecordedRequest) -> str:
    """Everything the model was sent in `request`, as one string (system prompt, user, assistant and tool messages)."""
    return "\n".join(message_text(m) for m in request.messages)
