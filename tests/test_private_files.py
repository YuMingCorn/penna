import os
import stat
import sys
from pathlib import Path

import pytest

from penna.context.config import init_user_env
from penna.context.session import Session
from penna.context.settings import save_local_model_settings
from penna.trace.recorder import Trace
from penna.utils.private_files import (
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    create_private_text,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="permission bits are POSIX")


def group_and_other_bits(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode) & 0o077


@pytest.fixture
def permissive_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.fixture
def requested_file_modes(monkeypatch) -> list[tuple[str, int]]:
    requested: list[tuple[str, int]] = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, **kwargs):
        requested.append((str(path), mode))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    return requested


@pytest.fixture
def requested_dir_modes(monkeypatch) -> list[tuple[str, int | None]]:
    requested: list[tuple[str, int | None]] = []
    real_mkdir = Path.mkdir

    def recording_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        requested.append((str(self), mode))
        return real_mkdir(self, mode, parents, exist_ok)

    monkeypatch.setattr(Path, "mkdir", recording_mkdir)
    return requested


def test_create_private_text_asks_for_an_owner_only_file_and_never_overwrites(tmp_path, requested_file_modes):
    target = tmp_path / "secret.env"
    create_private_text(target, "KEY=value\n")
    assert target.read_text(encoding="utf-8").strip() == "KEY=value"
    assert (str(target), PRIVATE_FILE_MODE) in requested_file_modes
    with pytest.raises(FileExistsError):
        create_private_text(target, "other")


def test_init_user_env_creates_the_key_file_owner_only(tmp_path, monkeypatch, requested_file_modes,
                                                       requested_dir_modes):
    config_dir = tmp_path / "cfg"
    monkeypatch.setenv("PENNA_HOME", str(config_dir))
    path, created = init_user_env()
    assert created and path.is_file()
    assert (str(path), PRIVATE_FILE_MODE) in requested_file_modes
    assert (str(config_dir), PRIVATE_DIR_MODE) in requested_dir_modes


@posix_only
def test_init_user_env_leaves_no_group_or_other_access(tmp_path, monkeypatch, permissive_umask):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "cfg"))
    path, _ = init_user_env()
    assert group_and_other_bits(path) == 0 and group_and_other_bits(path.parent) == 0


def test_a_new_trace_directory_is_created_private(tmp_path, requested_dir_modes):
    session = Session.create(tmp_path)
    trace = Trace.for_session(session)
    assert (str(trace.root), PRIVATE_DIR_MODE) in requested_dir_modes


@posix_only
def test_trace_files_are_unreadable_by_other_users(tmp_path, permissive_umask):
    session = Session.create(tmp_path)
    trace = Trace.for_session(session)
    trace.tool_output("call-1", "Bash", "full output")
    assert group_and_other_bits(trace.root) == 0


@posix_only
def test_the_saved_api_key_file_is_owner_only(tmp_path, permissive_umask):
    from penna.context.config import set_user_env_var

    path = set_user_env_var("PENNA_KEY_DEFAULT", "sk-abcdefghijklmnop", home=tmp_path)      # 金鑰只存進 ~/.penna/.env
    assert group_and_other_bits(path) == 0


@posix_only
def test_the_session_transcript_is_owner_only(tmp_path, permissive_umask):
    session = Session.create(tmp_path)
    session.append({"role": "user", "content": "paste of a private file"})
    assert group_and_other_bits(session.path) == 0


def test_the_session_transcript_is_created_with_an_owner_only_mode(tmp_path, requested_file_modes):
    session = Session.create(tmp_path)
    session.append({"role": "user", "content": "paste of a private file"})
    transcript_modes = [mode for name, mode in requested_file_modes if Path(name) == session.path]
    assert transcript_modes == [PRIVATE_FILE_MODE]


def test_settings_local_json_is_written_through_an_owner_only_temp_file(tmp_path, requested_file_modes):
    path = tmp_path / ".penna" / "settings.local.json"
    assert save_local_model_settings(path, model="qwen3")
    temp_modes = [mode for name, mode in requested_file_modes if Path(name).parent == path.parent and name.endswith(".tmp")]
    assert temp_modes == [PRIVATE_FILE_MODE]


@posix_only
def test_an_existing_world_readable_settings_file_becomes_owner_only(tmp_path, permissive_umask):
    path = tmp_path / ".penna" / "settings.local.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)
    assert save_local_model_settings(path, model="qwen3")
    assert group_and_other_bits(path) == 0
