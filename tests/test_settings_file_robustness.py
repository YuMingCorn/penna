"""A settings file that is damaged, odd or written by PowerShell never crashes loading, and never half-applies."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from penna.context.settings import load_settings, settings_files

DOC = {"permissions": {"allow": ["Bash(ls:*)"], "deny": ["Read(a.txt)"], "defaultMode": "plan"}, "model": {"name": "m1"}}
ENCODINGS = {"utf-8": "utf-8", "utf-8-sig": "utf-8-sig", "utf-16": "utf-16", "utf-16-be": "utf-16-be"}


def write_user_file(root: Path, raw: bytes) -> tuple[Path, Path]:
    home, work = root / "home", root / "work"
    path = settings_files(work, home)[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    work.mkdir(parents=True, exist_ok=True)
    return home, work


@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_a_valid_user_file_means_the_same_in_every_encoding_powershell_can_write(tmp_path, encoding, ensure_ascii):
    doc = {**DOC, "model": {"name": "模型一"}}
    raw = json.dumps(doc, ensure_ascii=ensure_ascii).encode(ENCODINGS[encoding])
    if encoding == "utf-16-be":
        raw = b"\xfe\xff" + raw
    home, work = write_user_file(tmp_path, raw)
    s = load_settings(work, home=home)
    assert s.errors == [] and s.allow == ["Bash(ls:*)"] and s.deny == ["Read(a.txt)"]
    assert s.default_mode == "plan" and s.model.model == "模型一"


@pytest.mark.parametrize("value", [None, True, 3, "text", [1, 2], []])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_a_user_file_that_is_not_a_json_object_is_reported_and_contributes_nothing(tmp_path, value, encoding):
    home, work = write_user_file(tmp_path, json.dumps(value).encode(encoding))
    s = load_settings(work, home=home)
    assert any("設定檔必須是 JSON 物件" in e for e in s.errors)
    assert s.allow == [] and s.ask == [] and s.deny == [] and s.default_mode is None


@settings(max_examples=40, deadline=None, derandomize=True, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.binary(max_size=120))
def test_arbitrary_bytes_in_a_user_file_never_crash_loading(tmp_path_factory, raw):
    home, work = write_user_file(tmp_path_factory.mktemp("s"), raw)
    s = load_settings(work, home=home)
    assert isinstance(s.errors, list)
