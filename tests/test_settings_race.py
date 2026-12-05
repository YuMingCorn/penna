from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from penna.context.settings import add_local_allow, save_local_model_settings
from penna.permission.trust import TrustStore, normalize_dir

CHILD = Path(__file__).with_name("settings_race_child.py")
OTHER_WRITER_HEAD_START = 1.0


def wait_for_file(path: Path, timeout: float = 15.0, procs=()) -> bool:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline or any(p.poll() is not None for p in procs):
            return path.exists()
        time.sleep(0.005)
    return True


class Children:
    def __init__(self) -> None:
        self.procs: list[subprocess.Popen] = []

    def start(self, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, str(CHILD), *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def finish(self) -> list[str]:
        outputs = []
        for p in self.procs:
            try:
                outputs.append(p.communicate(timeout=20)[0])
            except subprocess.TimeoutExpired:
                p.kill()
                outputs.append(p.communicate()[0])
        return outputs

    def kill_all(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for p in self.procs:
            p.communicate()


@pytest.fixture
def children():
    kids = Children()
    yield kids
    kids.kill_all()


def race_second_writer_during_first(children: Children, tmp_path: Path, first_mode: str, second_mode: str,
                                    target: Path, first_value: str, second_value: str) -> None:
    gate = tmp_path / "gate"
    gate.mkdir()
    first = children.start(first_mode, str(target), "--value", first_value, "--signal", str(gate / "first.paused"),
                           "--release", str(gate / "first.release"), "--done", str(gate / "first.done"))
    assert wait_for_file(gate / "first.paused", procs=[first])
    second = children.start(second_mode, str(target), "--value", second_value, "--started", str(gate / "second.started"),
                            "--done", str(gate / "second.done"))
    assert wait_for_file(gate / "second.started", procs=[second])
    wait_for_file(gate / "second.done", timeout=OTHER_WRITER_HEAD_START, procs=[second])
    (gate / "first.release").write_text("go", encoding="utf-8")
    outputs = children.finish()
    assert [p.returncode for p in children.procs] == [0, 0], outputs


def test_a_rule_remembered_by_another_process_is_not_lost(children, tmp_path):
    settings = tmp_path / ".agent" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(seed:*)"]}}), encoding="utf-8")

    race_second_writer_during_first(children, tmp_path, "save-node-paused", "allow", settings, "node-a", "Bash(second:*)")

    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["permissions"]["allow"] == ["Bash(seed:*)", "Bash(second:*)"]
    assert "node-a" in saved["models"]["nodes"]


def test_a_folder_trusted_by_another_process_is_not_lost(children, tmp_path):
    store_path = tmp_path / "trust.json"
    first, second = tmp_path / "first-project", tmp_path / "second-project"

    race_second_writer_during_first(children, tmp_path, "trust-paused", "trust", store_path, str(first), str(second))

    assert json.loads(store_path.read_text(encoding="utf-8"))["trusted"] == [normalize_dir(first), normalize_dir(second)]


def test_a_failed_replace_returns_false_and_leaves_no_temp_file(tmp_path, monkeypatch):
    settings = tmp_path / ".agent" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(seed:*)"]}}), encoding="utf-8")
    before = settings.read_text(encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise PermissionError("locked by another program")

    monkeypatch.setattr(os, "replace", refuse)
    assert add_local_allow(settings, ["Bash(new:*)"]) is False

    assert settings.read_text(encoding="utf-8") == before
    assert sorted(p.name for p in settings.parent.iterdir() if p.name.endswith(".tmp")) == []


def test_concurrent_writers_all_leave_a_valid_file_with_every_key(children, tmp_path):
    settings = tmp_path / ".agent" / "settings.local.json"
    settings.parent.mkdir()
    for i in range(6):
        children.start("allow", str(settings), "--value", f"Bash(rule{i}:*)")
    children.finish()

    allow = json.loads(settings.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert sorted(allow) == [f"Bash(rule{i}:*)" for i in range(6)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_saved_endpoint_key_is_readable_only_by_its_owner(tmp_path):
    settings = tmp_path / ".agent" / "settings.local.json"

    assert save_local_model_settings(settings, api_key="sk-secret")

    assert stat.S_IMODE(settings.stat().st_mode) == 0o600


def test_trust_update_refuses_to_overwrite_a_list_it_cannot_read(tmp_path, monkeypatch):
    store_path = tmp_path / "trust.json"
    kept = tmp_path / "kept-project"
    assert TrustStore(store_path).trust(kept)
    before = store_path.read_text(encoding="utf-8")
    real_read_text = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self == store_path:
            raise PermissionError("sharing violation")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert TrustStore(store_path).trust(tmp_path / "other-project") is False
    monkeypatch.undo()

    assert store_path.read_text(encoding="utf-8") == before
    assert TrustStore.load(store_path).is_trusted(kept)
