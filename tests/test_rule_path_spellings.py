from __future__ import annotations

import os
import socket
import sys

import pytest

from penna.permission.engine import PROTECTED_REASON, CheckScope, PermissionEngine
from penna.tools import default_tools

TOOLS = default_tools()
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows path spellings")
case_insensitive_filesystem = pytest.mark.skipif(sys.platform not in ("win32", "darwin"), reason="case-insensitive file system")


def check(workdir, mode: str, tool: str, deny=(), allow=(), **args):
    engine = PermissionEngine.from_strings(allow=allow, deny=deny)
    return engine.check(CheckScope(mode, workdir.resolve()), TOOLS.get(tool), args)


def spellings_of_the_same_file(workdir, name: str) -> dict[str, str]:
    root = str(workdir.resolve())
    drive, rest = root[0], root[2:]
    return {
        "extended prefix": "\\\\?\\" + root + "\\" + name,
        "extended UNC prefix": "\\\\?\\UNC\\localhost\\" + drive + "$" + rest + "\\" + name,
        "loopback admin share": "\\\\localhost\\" + drive + "$" + rest + "\\" + name,
        "ip loopback admin share": "\\\\127.0.0.1\\" + drive + "$" + rest + "\\" + name,
        "computer name admin share": "\\\\" + socket.gethostname() + "\\" + drive + "$" + rest + "\\" + name,
        "alternate data stream": name + ":hidden",
        "default data stream": name + "::$DATA",
        "trailing dot": name + ".",
        "trailing space": name + " ",
        "forward slashes": root.replace("\\", "/") + "/" + name,
        "dot segments": "sub/../" + name,
    }


SPELLING_NAMES = [
    "extended prefix", "extended UNC prefix", "loopback admin share", "ip loopback admin share",
    "computer name admin share", "alternate data stream", "default data stream", "trailing dot", "trailing space",
    "forward slashes", "dot segments",
]


@windows_only
@pytest.mark.parametrize("spelling", SPELLING_NAMES)
@pytest.mark.parametrize("mode", ["default", "bypassPermissions", "dontAsk"])
def test_a_deny_rule_for_a_file_applies_to_every_spelling_of_it(tmp_path, spelling, mode):
    path = spellings_of_the_same_file(tmp_path, "key.pem")[spelling]

    decision = check(tmp_path, mode, "Read", deny=["Read(key.pem)"], file_path=path)

    assert decision.verdict == "deny", path


@windows_only
@pytest.mark.parametrize("spelling", ["extended prefix", "loopback admin share", "alternate data stream"])
def test_a_deny_rule_for_a_folder_applies_to_every_spelling_of_a_file_inside(tmp_path, spelling):
    path = spellings_of_the_same_file(tmp_path, "private\\key.pem")[spelling]

    decision = check(tmp_path, "bypassPermissions", "Read", deny=["Read(private/**)"], file_path=path)

    assert decision.verdict == "deny", path


@windows_only
def test_a_file_on_another_computer_is_not_treated_as_this_one(tmp_path):
    root = str(tmp_path.resolve())
    other = "\\\\some-other-computer\\" + root[0] + "$" + root[2:] + "\\key.pem"

    decision = check(tmp_path, "bypassPermissions", "Read", deny=["Read(key.pem)"], file_path=other)

    assert decision.verdict == "allow"


@windows_only
def test_an_extended_prefix_path_inside_the_workspace_is_inside(tmp_path):
    path = spellings_of_the_same_file(tmp_path, "notes.txt")["extended prefix"]

    decision = check(tmp_path, "default", "Read", file_path=path)

    assert decision.verdict == "allow"


@windows_only
def test_an_allow_rule_for_the_workspace_covers_the_extended_prefix_spelling(tmp_path):
    path = spellings_of_the_same_file(tmp_path, "notes.txt")["extended prefix"]

    decision = check(tmp_path, "default", "Write", allow=["Edit(./**)"], file_path=path, content="x")

    assert decision.verdict == "allow"


@windows_only
@pytest.mark.parametrize("spelling", ["extended prefix", "loopback admin share", "alternate data stream", "trailing dot"])
def test_penna_settings_stay_protected_under_every_spelling(tmp_path, spelling):
    path = spellings_of_the_same_file(tmp_path, ".agent\\settings.json")[spelling]

    decision = check(tmp_path, "acceptEdits", "Write", file_path=path, content="{}")

    assert decision.verdict == "ask" and decision.reason == PROTECTED_REASON, path


@case_insensitive_filesystem
@pytest.mark.parametrize("rule_dir, path_dir", [("secrets", "Secrets"), ("Secrets", "secrets"), ("SECRETS", "secrets")])
def test_a_deny_rule_ignores_letter_case_where_the_file_system_does(tmp_path, rule_dir, path_dir):
    decision = check(tmp_path, "bypassPermissions", "Read", deny=[f"Read({rule_dir}/**)"], file_path=f"{path_dir}/a.txt")

    assert decision.verdict == "deny"


@case_insensitive_filesystem
def test_an_allow_rule_ignores_letter_case_where_the_file_system_does(tmp_path):
    decision = check(tmp_path, "default", "Write", allow=["Edit(Docs/**)"], file_path="docs/a.md", content="x")

    assert decision.verdict == "allow"


def test_a_deny_rule_does_not_reach_a_different_name(tmp_path):
    decision = check(tmp_path, "bypassPermissions", "Read", deny=["Read(key.pem)"], file_path="other.pem")

    assert decision.verdict == "allow"


@windows_only
@pytest.mark.parametrize("device_path", [r"\\.\PhysicalDrive0", r"\\.\pipe\anything", r"\\?\Volume{1234}\x", r"\\.\COM1"])
def test_a_device_path_is_never_taken_for_a_file_in_the_workspace(tmp_path, monkeypatch, device_path):
    monkeypatch.chdir(tmp_path)

    decision = check(tmp_path, "default", "Read", file_path=device_path)

    assert decision.verdict == "ask"
