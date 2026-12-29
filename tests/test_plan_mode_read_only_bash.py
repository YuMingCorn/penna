"""Tests for P2.3: fail-closed read-only Bash classification, plan-mode prompts, and denial UX."""

from __future__ import annotations

import io
import tempfile
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.render.renderer import Renderer
from penna.context.prompt import mode_blocks, shell_guidance, system_reminder
from penna.permission import bash_policy
from penna.permission.bash_policy import bash_outside_paths, bash_segments, is_read_only_bash
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.agent.defs import EXPLORE_PROMPT, PLAN_PROMPT
from penna.tools import default_tools
from penna.utils import events as ev
from penna.utils.shell import Shell

from .agent_factory import make_agent
from .fake import FakeModel

BASH = default_tools().get("Bash")
EDIT = default_tools().get("Edit")
WORKDIR = Path(tempfile.mkdtemp()).resolve()


@pytest.mark.parametrize(
    "cmd",
    [
        'rg "foo{2,3}" src',
        "rg 'foo{2,3}' src",
        "rg 'foo|bar' src",
        'rg "foo|bar" src',
        'echo "a;b"',
        "echo 'a && b'",
        'git show "HEAD@{1}"',
        'git stash show "stash@{0}"',
        'git log --format="%h %s" -n 5',
        'git log --grep="fix|bug" --oneline',
        'echo "trailing\\\\"',
        "git --no-pager status",
        "git -C sub status",
        "git -C sub --no-pager log -n 5",
        "git --no-pager -C sub diff",
        "git merge-base HEAD main",
        "git check-ignore -v foo.txt",
        "git worktree list",
        "git worktree list --porcelain",
        "git worktree list -v -z",
        "git branch",
        "git branch -a",
        "git branch --show-current",
        "git branch --list",
        'git branch -a --list "feat/*"',
        "git branch --merged",
        "git tag",
        "git tag -l",
        'git tag --list "v1.*"',
        "git tag -l -n 5",
        "git remote",
        "git remote -v",
        "git remote --verbose",
        "git remote show -n origin",
        "git remote get-url origin",
        "git remote get-url --push origin",
        "git remote get-url --all origin",
        "git remote get-url --push --all origin",
        "git stash list",
        "git stash list -n 5",
        "git stash show",
        "git stash show -p",
        "Get-ChildItem | select -First 5",
        "Get-ChildItem | Group-Object Extension",
        "Get-Item foo | Get-Member",
        "Get-Content a.txt | Get-Unique",
        "Get-ChildItem | Where-Object Name -eq 'a.py'",
    ],
)
def test_read_only_bash_allows_safe_real_world_commands(cmd: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("powershell", "Windows PowerShell 5.1"))
    assert is_read_only_bash(cmd, is_windows=False)
    assert is_read_only_bash(cmd, is_windows=True)


@pytest.mark.parametrize(
    "cmd",
    [
        "git -c core.fsmonitor=evil status",
        "git -c diff.external=evil diff",
        "git --exec-path=/evil status",
        "git --git-dir=/evil status",
        "git --work-tree=/evil status",
        "git --config-env=core.pager=CMD status",
        "git -C../outside status",
        'git -C "" status',
        "git -C",
        "git -C sub grep -O pattern",
        "git --no-pager grep --open-files-in-pager=rm pattern",
        "git --no-pager log --output=pwn.txt",
        "git --no-pager diff --ext-diff",
        "git diff --textconv",
        "git stash show --textconv",
        "git remote show",
        "git remote show origin",
        "git symbolic-ref HEAD refs/heads/evil",
        "git config --list",
        "git config core.editor evil",
        "git worktree",
        "git worktree add ../wt main",
        "git worktree remove ../wt",
        "git worktree prune",
        "git worktree list --unknown",
        "git branch new-branch",
        "git branch -D main",
        "git branch -d main",
        "git branch -m old new",
        "git branch -l",
        "git branch --list -l",
        "git branch --list -d main",
        "git branch --list --delete main",
        "git branch --merged main",
        "git branch --list -- -d",
        "git tag v1",
        "git tag -d v1",
        "git tag -a v1 -m msg",
        "git tag -s v1 -m msg",
        "git tag -f v1",
        "git tag -l -d v1",
        "git tag -l -a v1",
        "git tag -n",
        "git remote add origin https://example.com/repo.git",
        "git remote remove origin",
        "git remote set-url origin https://example.com/repo.git",
        "git remote -v add origin url",
        "git remote show origin extra",
        "git remote show --bad origin",
        "git remote get-url",
        "git remote get-url origin extra",
        "git remote get-url --bad origin",
        "git stash",
        "git stash pop",
        "git stash apply",
        "git stash drop",
        "git stash push",
        "git stash clear",
        "git stash show --output=pwn",
        "git stash show --ext-diff",
        "git stash list --output=pwn",
        'echo "${IFS}"',
        'echo "${x:=y}"',
        'echo "${!x}"',
        'echo "foo${BAR}baz"',
        'rg "a$(rm x)"',
        "{ rm a; }",
        "ls {a,b}",
        "Where-Object { rm x }",
        "Select-Object @{n='a';e={rm x}}",
        'echo "unclosed',
        "rg 'unclosed",
        'echo "a" \'b',
        "ls\rrm x",
        'echo "a\rrm x"',
        'echo "a\nrm x"',
        'echo "a\\"; rm x"',
        'echo "hello \\"world\\""',
    ],
)
def test_read_only_bash_fails_closed_on_adversarial_commands(cmd: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("powershell", "Windows PowerShell 5.1"))
    assert not is_read_only_bash(cmd, is_windows=False)
    assert not is_read_only_bash(cmd, is_windows=True)


def test_read_only_bash_rejects_unquoted_escaped_quotes_on_posix_and_git_bash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = 'echo \\" && rm x "'
    assert not is_read_only_bash(cmd, is_windows=False)
    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("bash", "Git Bash"))
    assert not is_read_only_bash(cmd, is_windows=True)


def test_cmd_exe_does_not_treat_single_quotes_as_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("cmd", "cmd.exe"))
    assert not is_read_only_bash("rg 'a|rm x'", is_windows=True)
    assert not is_read_only_bash("echo 'a&rm x'", is_windows=True)
    assert not is_read_only_bash("echo 'a>pwn'", is_windows=True)
    assert not is_read_only_bash("echo '{a}'", is_windows=True)
    assert not is_read_only_bash('echo ^"a & rm x^"', is_windows=True)
    assert not is_read_only_bash('echo ^"a && rm x^"', is_windows=True)
    assert not is_read_only_bash('echo ^"a | rm x^"', is_windows=True)
    assert not is_read_only_bash('echo ^"a > pwn^"', is_windows=True)
    assert not is_read_only_bash('echo ^"a ; rm x^"', is_windows=True)
    assert is_read_only_bash('rg "a|b" src', is_windows=True)

    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("powershell", "Windows PowerShell 5.1"))
    assert is_read_only_bash("rg 'a|b' src", is_windows=True)
    assert is_read_only_bash("rg 'a|rm x'", is_windows=True)


def test_bash_segments_remains_unchanged_for_deny_safety() -> None:
    assert bash_segments('echo "a;b"') == ('echo "a', 'b"')
    assert bash_segments("ls\rrm a.txt") == ("ls", "rm a.txt")


def test_bash_outside_paths_checks_git_dash_c_target() -> None:
    assert bash_outside_paths("git -C sub status", WORKDIR) == []
    assert bash_outside_paths("git --no-pager -C sub log -n 5", WORKDIR) == []
    assert bash_outside_paths("git -C ../outside status", WORKDIR)
    assert bash_outside_paths("git -C .. status", WORKDIR)
    assert bash_outside_paths("git -C /etc status", WORKDIR)
    assert bash_outside_paths('git -C "$HOME" status', WORKDIR)


def test_plan_mode_denial_messages_distinguish_lead_subagent_and_bash() -> None:
    engine = PermissionEngine()
    lead_at = CheckScope("plan", WORKDIR, is_lead=True)
    sub_at = CheckScope("plan", WORKDIR, is_lead=False)

    lead_bash = engine.check(lead_at, BASH, {"command": "python -c 'print(1)'"})
    assert lead_bash.verdict == "deny"
    assert "plan 模式只允許唯讀操作" in lead_bash.reason
    assert "Read / Glob / Grep" in lead_bash.reason
    assert "等使用者切換模式" in lead_bash.reason

    sub_bash = engine.check(sub_at, BASH, {"command": "python -c 'print(1)'"})
    assert sub_bash.verdict == "deny"
    assert "唯讀子代理（plan 模式）只允許唯讀操作" in sub_bash.reason
    assert "Read / Glob / Grep" in sub_bash.reason
    assert "切換模式" not in sub_bash.reason

    lead_edit = engine.check(lead_at, EDIT, {"file_path": "a.py", "old_string": "a", "new_string": "b"})
    assert lead_edit.verdict == "deny"
    assert lead_edit.reason == "plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式"

    sub_edit = engine.check(sub_at, EDIT, {"file_path": "a.py", "old_string": "a", "new_string": "b"})
    assert sub_edit.verdict == "deny"
    assert sub_edit.reason == "唯讀子代理（plan 模式）只允許唯讀操作"

    outside_git = engine.check(lead_at, BASH, {"command": "git -C ../outside status"})
    assert outside_git.verdict == "ask"
    assert "工作區之外" in outside_git.reason


def test_plan_mode_prompts_and_shell_guidance(tmp_path: Path) -> None:
    lead_text = "\n".join(text for _, text in mode_blocks("plan", today="2026-12-23", is_lead=True))
    sub_text = "\n".join(text for _, text in mode_blocks("plan", today="2026-12-23", is_lead=False))
    assert "Read, Glob, Grep" in lead_text
    assert "wait for the user to switch modes" in lead_text
    assert "READ-ONLY mode (plan)" in sub_text
    assert "wait for the user to switch modes" not in sub_text
    assert "READ-ONLY mode (plan)" in system_reminder("plan", today="2026-12-23", is_lead=False)

    ps51_guide = shell_guidance(Shell("powershell", "Windows PowerShell 5.1"))
    assert "if ($?)" not in ps51_guide
    assert "Chain independent commands with ;" in ps51_guide

    assert "Glob, Grep, Read" in EXPLORE_PROMPT
    assert "ToolSearch" not in EXPLORE_PROMPT
    assert "python/jq/sed/awk" in EXPLORE_PROMPT
    assert "Glob, Grep, Read, SymbolOutline, and RepoMap" in PLAN_PROMPT
    assert "ToolSearch" not in PLAN_PROMPT

    lead = make_agent(tmp_path, FakeModel(), mode="plan")
    child = lead.spawn_child("explore-1", mode="plan")
    assert "wait for the user to switch modes" in lead.take_system_reminder(today="2026-12-23")
    child_reminder = child.take_system_reminder(today="2026-12-23")
    assert "READ-ONLY mode (plan)" in child_reminder
    assert "wait for the user to switch modes" not in child_reminder


def test_renderer_permission_decision_includes_subagent_prefix() -> None:
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, force_terminal=False, width=120))
    renderer._on_permission_decision(
        ev.PermissionDecision(
            agent="Explore-1",
            tool="Bash",
            verdict="deny",
            reason="唯讀子代理（plan 模式）只允許唯讀操作",
            source="mode",
            tool_call_id="call_1",
        )
    )
    output = buf.getvalue()
    assert "已拒絕" in output
    assert "Explore-1" in output
    assert "Bash" in output
