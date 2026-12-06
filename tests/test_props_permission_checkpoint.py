from __future__ import annotations

import atexit
import itertools
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.permission.checkpoint import CheckpointManager

ROOT = Path(tempfile.mkdtemp()).resolve()
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
_RUNS = itertools.count()

USER_FILES = ["a.txt", "src/b.py", "docs/c.md", ".penna/settings.json", "sub/.penna/skills/s.md", "d.txt", "sub/e.txt"]
RECORD_FILES = [".penna/traces/run2/events.jsonl", ".penna/traces/run1/events.jsonl", "sub/.penna/traces/run3/outputs/1-Bash.txt",
                "sub/.penna/traces/t.json"]
contents = st.text(alphabet="abc xyz019-", min_size=1, max_size=12)


def tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts}


def is_record(name: str) -> bool:
    parts = name.split("/")
    return any(parts[i] == ".penna" and i + 1 < len(parts) and parts[i + 1] in ("sessions", "traces") for i in range(len(parts)))


def put(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
@settings(max_examples=6, deadline=None, derandomize=True, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(st.dictionaries(st.sampled_from(USER_FILES), contents, min_size=1), st.dictionaries(st.sampled_from(RECORD_FILES), contents),
       st.dictionaries(st.sampled_from(USER_FILES + ["new1.txt", "new/n2.txt"]), st.one_of(contents, st.none())),
       st.dictionaries(st.sampled_from(RECORD_FILES + [".penna/traces/run4/events.jsonl", "sub/.penna/traces/t2.json"]), contents))
def test_rewind_restores_every_user_file_and_never_touches_the_run_records(user, records, user_changes, record_changes):
    root = ROOT / f"repo{next(_RUNS)}"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    put(root, {**user, **records})
    manager = CheckpointManager(root)
    checkpoint = manager.snapshot("t")
    assert checkpoint is not None
    for name, text in user_changes.items():
        if text is None:
            (root / name).unlink(missing_ok=True)
        else:
            put(root, {name: text})
    put(root, record_changes)
    records_before_rewind = {k: v for k, v in tree(root).items() if is_record(k)}
    assert manager.rewind(checkpoint.id) is not None
    after = tree(root)
    assert {k: v for k, v in after.items() if not is_record(k)} == user
    assert {k: v for k, v in after.items() if is_record(k)} == records_before_rewind
