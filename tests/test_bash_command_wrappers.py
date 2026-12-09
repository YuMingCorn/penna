from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from penna.tools import default_tools

from .agent_factory import scoped_engine

BASH = default_tools().get("Bash")
WORKDIR = Path(tempfile.mkdtemp()).resolve()
DENY_RM = (["Bash(rm:*)"], ["Bash(rm *)"], ["Bash(rm -rf *)"])


def verdict(command: str, mode: str = "bypassPermissions", **rules) -> str:
    return scoped_engine(WORKDIR, mode, **rules).check(BASH, {"command": command}).verdict


FIND_DELETE = [
    "find . -delete",
    "find . -name '*.tmp' -delete",
    "find . \\( -name '*.tmp' -o -name '*.bak' \\) -delete",
    "/usr/bin/find . -delete",
    "env find . -delete",
    "timeout 5 find . -delete",
    "bash -c 'find . -delete'",
    "ls && find . -delete",
    "f'i'nd . -delete",
    "\"find\" . -delete",
    "fi\"n\"d . \\( -name x \\) -delete",
]
FIND_EXEC_RM = [
    "find . -exec rm {} +",
    "find . -exec rm -rf {} \\;",
    "find . -execdir rm {} \\;",
    "find . -ok rm {} \\;",
    "find . -okdir rm {} \\;",
    "find . -regex '.*\\.(tmp|bak)' -exec rm {} +",
    "find . -exec echo {} \\; -exec rm {} \\;",
    "find . -exec echo {} + -exec rm {} +",
    "find . -exec /bin/rm {} +",
    "find . -exec env rm {} +",
    "find . -exec busybox rm {} +",
    "find . -exec nice -n 5 rm {} +",
    "find . -exec unbuffer rm {} +",
    "/usr/bin/find . -exec rm {} +",
    "timeout 5 find . -exec rm {} +",
    "fi'n'd . -exec rm {} \\;",
    "f\"i\"nd . -regex '(a|b)c' -exec rm {} +",
]
FIND_THAT_REMOVES = [*FIND_DELETE, *FIND_EXEC_RM]


@pytest.mark.parametrize("command", FIND_THAT_REMOVES)
@pytest.mark.parametrize("deny", DENY_RM[:2])
def test_deny_rule_for_rm_sees_the_removal_find_performs(command, deny):
    assert verdict(command, deny=deny) == "deny"


@pytest.mark.parametrize("command", FIND_DELETE)
def test_deny_rule_for_recursive_rm_sees_find_delete(command):
    assert verdict(command, deny=["Bash(rm -rf *)"]) == "deny"


@pytest.mark.parametrize("command", FIND_THAT_REMOVES)
def test_ask_rule_for_rm_sees_the_removal_find_performs(command):
    assert verdict(command, ask=["Bash(rm:*)"]) == "ask"


RUN_ANOTHER_COMMAND = [
    "unbuffer rm x",
    "script -c 'rm x' /dev/null",
    "script -qec 'rm x' /dev/null",
    "chrt 10 rm x",
    "taskset 1 rm x",
    "strace rm x",
    "ltrace rm x",
    "nsenter -t 1 rm x",
    "unshare -r rm x",
    "unbuffer env rm x",
    "unbuffer timeout 5 rm x",
    "script -c 'unbuffer rm x' /dev/null",
    "/usr/bin/unbuffer /bin/rm x",
]


@pytest.mark.parametrize("command", RUN_ANOTHER_COMMAND)
@pytest.mark.parametrize("deny", DENY_RM[:2])
def test_deny_rule_sees_the_command_a_wrapper_runs(command, deny):
    assert verdict(command, deny=deny) == "deny"


@pytest.mark.parametrize("command", RUN_ANOTHER_COMMAND)
def test_ask_rule_sees_the_command_a_wrapper_runs(command):
    assert verdict(command, ask=["Bash(rm:*)"]) == "ask"


@pytest.mark.parametrize("command", [
    "find . -name x",
    "find . -name x -print",
    "find . -name rm",
    "find . -name rm -exec ls {} +",
    "find . -type f -exec ls {} \\;",
    "find . -name 'delete'",
    "find . -exec echo {} \\; -exec ls {} \\;",
    "unbuffer ls",
    "script -c 'ls' /dev/null",
    "strace ls",
    "git commit -m 'find rm and -delete'",
])
def test_a_command_that_removes_nothing_still_passes_a_deny_rule_for_rm(command):
    assert verdict(command, deny=["Bash(rm:*)"]) == "allow"


@pytest.mark.parametrize("command", [
    "timeout 5 bash -c 'echo hi'",
    "unbuffer sh -c 'echo hi'",
    "nice -n 5 bash -c 'echo hi'",
    "timeout 5 eval ls",
    "timeout 5 xargs echo",
    "find . -exec sh -c 'echo hi' \\;",
    "find . -exec xargs echo {} \\;",
])
@pytest.mark.parametrize("mode, expected", [("bypassPermissions", "ask"), ("dontAsk", "deny")])   # dontAsk 把要問的改成拒絕
def test_a_shell_string_behind_a_wrapper_is_never_allowed_without_asking(command, mode, expected):
    assert verdict(command, mode) == expected


@pytest.mark.parametrize("command", ["find . -exec ls {} +", "find . -name x -exec echo {} \\;", "timeout 5 echo hi"])
def test_a_wrapper_around_a_visible_command_is_not_flagged_as_hiding_it(command):
    assert verdict(command) == "allow"


@pytest.mark.parametrize("command", [
    "bash -c 'echo hi'",
    "C:/Windows/System32/cmd.exe",
    "timeout 5 bash -c 'echo hi'",
    "unbuffer sh -c 'echo hi'",
    "echo a | xargs echo",
    "eval ls",
    "echo 'unterminated",
])
def test_no_always_allow_rule_is_offered_for_a_command_that_always_asks(command):
    assert scoped_engine(WORKDIR).suggest_rules(BASH, {"command": command}) == []
