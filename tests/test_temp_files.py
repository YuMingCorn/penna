from __future__ import annotations

import os

import pytest

from penna.context import settings as settings_module
from penna.permission.trust import TrustStore
from penna.utils.temp_files import PRIVATE_TEMP_MODE, sibling_temp


class RetryStorm(Exception):
    pass


@pytest.fixture
def denied_creates(monkeypatch) -> list[str]:
    calls: list[str] = []
    real_open = os.open

    def denied(path, flags, *args, **kwargs):
        if not (flags & os.O_CREAT and str(path).endswith(".tmp")):
            return real_open(path, flags, *args, **kwargs)
        calls.append(str(path))
        if len(calls) > 25:
            raise RetryStorm("file creation was retried without end")
        raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(os, "open", denied)
    return calls


def test_sibling_temp_creates_an_empty_owner_only_file_next_to_the_target(tmp_path):
    tmp = sibling_temp(tmp_path, ".json")
    assert tmp.parent == tmp_path and tmp.suffix == ".json" and tmp.read_bytes() == b""
    if os.name != "nt":
        assert tmp.stat().st_mode & 0o777 == PRIVATE_TEMP_MODE


def test_sibling_temp_fails_fast_when_the_folder_refuses_new_files(tmp_path, denied_creates):
    with pytest.raises(PermissionError):
        sibling_temp(tmp_path)
    assert len(denied_creates) == 1


def test_a_settings_write_in_a_folder_that_refuses_new_files_returns_false_at_once(tmp_path, denied_creates):
    path = tmp_path / ".agent" / "settings.local.json"
    assert settings_module.add_local_allow(path, ["Bash(ls)"]) is False
    assert len(denied_creates) == 1


def test_saving_the_trust_list_in_a_folder_that_refuses_new_files_returns_false_at_once(tmp_path, denied_creates):
    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(tmp_path) is False
    assert len(denied_creates) == 1


def test_the_trust_list_is_written_through_an_owner_only_temp_file(tmp_path, monkeypatch):
    modes: list[int] = []
    real_open = os.open

    def recording(path, flags, mode=0o777, **kwargs):
        if str(path).endswith(".tmp"):
            modes.append(mode)
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", recording)
    store = TrustStore(tmp_path / "trust.json")
    assert store.trust(tmp_path / "project") is True
    assert modes == [PRIVATE_TEMP_MODE]
