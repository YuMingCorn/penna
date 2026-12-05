from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from penna.tools import default_tools

from .agent_factory import scoped_engine

BASH = default_tools().get("Bash")
WORKDIR = Path(tempfile.mkdtemp()).resolve()


def verdict(command: str, mode: str = "default", **rules) -> str:
    return scoped_engine(WORKDIR, mode, **rules).check(BASH, {"command": command}).verdict


@pytest.mark.parametrize("command", [
    "bash -c 'echo hi'",
    "sh -c ls",
    "eval ls",
    "echo a | xargs echo",
    "echo 'unterminated",
])
@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
def test_command_that_hides_its_content_is_never_allowed_without_asking(command, mode):
    assert verdict(command, mode) == "ask"


def test_a_prefix_allow_rule_does_not_cover_a_shell_dash_c_string():
    assert verdict("bash -c 'echo hi'", allow=["Bash(bash:*)"]) == "ask"


@pytest.mark.parametrize("command", [
    "env FOO=1 rm a.txt",
    "bash -c 'ls; rm a.txt'",
    "echo a | xargs -n 1 rm",
    "ls\n/usr/bin/rm.exe a.txt",
    "ls && (time nohup rm a.txt)",
])
def test_deny_rule_sees_the_command_inside_wrappers(command):
    assert verdict(command, "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"


@pytest.mark.parametrize("command", ["ls", "cat a.txt", "git status", "echo hi | cat", "echo \"a b\""])
def test_plain_read_only_commands_still_pass_without_asking(command):
    assert verdict(command) == "allow"
