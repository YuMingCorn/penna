"""Comprehensive unit and adversarial tests for recursive Shell AST read-only analysis (Issue #70)."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.permission import bash_policy
from penna.permission.bash_policy import (
    bash_outside_paths,
    bash_outside_posix_paths,
    is_read_only_bash,
)
from penna.utils.shell import Shell


@pytest.fixture(autouse=True)
def _posix_shell_for_windows_param(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use PowerShell as the default Windows shell so tests behave identically on all hosts."""
    monkeypatch.setattr(bash_policy, "current_shell", lambda: Shell("powershell", "Windows PowerShell 5.1"))


def _ro(cmd: str) -> bool:
    return is_read_only_bash(cmd, is_windows=False)


# ---------------------------------------------------------------------------
# 1. Compound commands: pipelines, logical ops, lists, subshells, brace groups
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "(cd src && git status && ls -la)",
        "git diff --stat | head -n 50",
        "git status |& head -n 20",
        "{ git status; git log -n 5; }",
        "{\n  git status\n  git log -n 5\n}",
        "LANG=C git status && ls -la",
        "echo $(git rev-parse --short HEAD)",
        "find src -name '*.py' | xargs grep -n 'def '",
        "ls -la || pwd",
        "pwd; ls; whoami",
        "git status\nls -la\npwd",
        "git status # trailing comment\nls -la",
        "(ls && (pwd || echo fallback)) | wc -l",
        "{ (cd src && git status); git log -n 2; } | head -n 10",
        "echo a \\\n&& ls -la",
    ],
)
def test_ast_allows_valid_read_only_compound_commands(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "(cd src && git status && rm -rf .)",
        "{ git status; touch pwn; }",
        "git status |& tee out.log",
        "ls && git push",
        "ls || mv a b",
        "ls; chmod 777 a",
        "git status\nrm -rf /",
        "(cd src && (ls && touch bad))",
        "{ ls && { pwd; rm x; }; }",
    ],
)
def test_ast_rejects_compound_commands_with_any_mutating_leaf(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 2. Nesting depth limit (<= 4 allowed, > 4 fails closed)
# ---------------------------------------------------------------------------


def test_ast_nesting_depth_boundary() -> None:
    assert _ro("( ( ( (ls) ) ) )") is True
    assert _ro("( ( ( ( (ls) ) ) ) )") is False
    # Adjacent (( without whitespace is arithmetic syntax in bash and fails closed.
    assert _ro("((((ls))))") is False

    assert _ro("{ { { { ls; }; }; }; }") is True
    assert _ro("{ { { { { ls; }; }; }; }; }") is False

    assert _ro("echo $(echo $(echo $(echo $(ls))))") is True
    assert _ro("echo $(echo $(echo $(echo $(echo $(ls)))))") is False

    assert _ro("( { echo $( (ls) ); } )") is True
    assert _ro("( { echo $( ( { ls; } ) ); } )") is False


# ---------------------------------------------------------------------------
# 3. Redirections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "ls > /dev/null",
        "ls 1>/dev/null",
        "ls 2>/dev/null",
        "ls &>/dev/null",
        "ls &>>/dev/null",
        "ls >> /dev/null",
        "ls >| /dev/null",
        "ls 2>&1",
        "ls 1>&2",
        "ls 2>& 1",
        "ls >/dev/null 2>&1",
        "2>/dev/null git status",
        "cat < a.txt",
        "cat 0< a.txt",
        'cat < "src/app.py"',
        "wc -l < README.md",
        "(git status) >/dev/null 2>&1",
        "{ ls; pwd; } 2>&1",
    ],
)
def test_ast_allows_safe_redirections(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "echo hi > out.txt",
        "echo hi >> out.txt",
        "echo hi >| out.txt",
        "cat <> out.txt",
        "echo hi &> out.txt",
        "echo hi &>> out.txt",
        "echo hi 1> out.txt",
        "echo hi 2> err.txt",
        "echo hi 2>> err.txt",
        "echo hi > /dev/sda",
        "echo hi > /dev/null/evil",
        "echo hi &>1",
        "echo hi >&out.txt",
        "echo hi 2>&1foo",
        "> /dev/null",
        "< a.txt",
        "2>&1",
        "(ls) > out.txt",
        "{ ls; } >> out.txt",
        "cat <<EOF\nhi\nEOF",
        "cat <<-EOF\n\thi\nEOF",
        "cat <<< 'hi'",
        "diff <(ls) <(pwd)",
        "echo hi >(cat)",
        "echo hi > nul",
    ],
)
def test_ast_rejects_unsafe_redirections_and_heredocs(cmd: str) -> None:
    assert _ro(cmd) is False


def test_ast_allows_nul_only_on_windows() -> None:
    assert is_read_only_bash("echo hi > nul", is_windows=False) is False
    assert is_read_only_bash("echo hi > nul", is_windows=True) is True
    assert is_read_only_bash("echo hi > $null", is_windows=False) is False
    assert is_read_only_bash("echo hi > $null", is_windows=True) is True


# ---------------------------------------------------------------------------
# 4. Command substitutions & dangerous constructs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "echo $(git rev-parse --short HEAD)",
        'echo "$(git rev-parse HEAD)"',
        'echo "prefix-$(git rev-parse --short HEAD)-suffix"',
        "echo $( (cd src && git status) )",
        'echo "$(git log -n 1 --format=\'%h (%s)\')"',
        "git show $(git rev-parse HEAD)",
        "echo '$(rm -rf /)'",
        "echo '`rm -rf /`'",
        "echo '$(touch pwned)'",
    ],
)
def test_ast_command_substitution_and_single_quote_literals(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "echo `ls`",
        "echo `git status`",
        'echo "`ls`"',
        "echo $(rm -rf /)",
        'echo "$(touch pwned)"',
        "echo $(ls && rm x)",
        "echo $(ls",
        'echo "$(ls',
        "$(echo rm) a.txt",
        "$(echo ls)",
        "git $(echo push)",
        "echo $((1 + 1))",
        "((1 + 1))",
        'echo "${IFS}"',
        "echo $'\\x2eenv'",
        "ls &",
        "ls & pwd",
        "eval 'ls'",
        "exec ls",
        "source script.sh",
        ". script.sh",
        "ls | tee out.txt",
        "dd if=/dev/zero of=/dev/null",
        "sudo ls",
        "sh -c 'ls'",
        "bash -c 'ls'",
        "zsh -c 'ls'",
        "python -c 'print(1)'",
        "node -e 'console.log(1)'",
        "perl -e 'print 1'",
        "ruby -e 'puts 1'",
        "eval --version",
        "exec --version",
        "source --version",
        ". --version",
        "sudo --version",
        "tee --version",
        "dd --version",
        "xargs --version",
    ],
)
def test_ast_rejects_backticks_unsafe_substitutions_and_dangerous_constructs(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 5. xargs handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "find src -name '*.py' | xargs grep -n 'def '",
        "find . -print0 | xargs -0 wc -l",
        "find . | xargs --null -r -n 10 head -n 5",
        "find . | xargs -P 4 -L 5 --no-run-if-empty cat",
        "find . | xargs -I{} cat {}",
        "find . | xargs -I {} head -n 1 {}",
        "find . | xargs -i{} grep foo {}",
        "find . | xargs -i grep foo",
        "find . | xargs -d '\\n' -t -x -s 4096 -E EOF ls -la",
        "find . | xargs --max-args=5 --max-lines=2 --max-procs=2 --delimiter='\\n' --max-chars=1024 --verbose --exit stat",
        "find . | xargs -- grep -n foo",
        "find . | xargs -0r grep foo",
        "find . | xargs -0n5 head -n 1",
    ],
)
def test_ast_allows_safe_xargs_with_read_only_target(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "xargs",
        "echo a | xargs",
        "echo a | xargs -0",
        "echo a | xargs --",
        "echo a | xargs rm",
        "echo a | xargs mv",
        "echo a | xargs sh -c 'ls'",
        "echo a | xargs -I{} touch {}",
        "echo a | xargs -p cat",
        "echo a | xargs --arg-file=f cat",
        "echo a | xargs -n",
        "echo a | xargs --max-args",
        "echo a | xargs --null=1 cat",
        "echo a | xargs -I{} sort -o {} {}",
        "echo a | xargs $(echo rm)",
        "echo a | xargs xargs rm",
        "echo a | xargs xargs",
        "echo a | xargs LANG=C grep foo",
    ],
)
def test_ast_rejects_unsafe_bare_or_unknown_flag_xargs(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 6. Env-var prefixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_name",
    [
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "NO_COLOR",
        "CLICOLOR",
        "FORCE_COLOR",
        "TZ",
        "COLUMNS",
        "LINES",
        "TERM",
        "GIT_NO_REPLACE_OBJECTS",
    ],
)
def test_ast_allows_benign_env_var_prefixes(env_name: str) -> None:
    assert _ro(f"{env_name}=C git status") is True


def test_ast_allows_multiple_safe_env_vars_and_safe_subst_value() -> None:
    assert _ro("LANG=C LC_ALL=C NO_COLOR=1 TERM=dumb git status") is True
    assert _ro("LANG=$(echo C) git status") is True


@pytest.mark.parametrize(
    "cmd",
    [
        "PATH=/tmp/evil ls",
        "LD_PRELOAD=/tmp/evil.so ls",
        "LD_LIBRARY_PATH=/tmp ls",
        "IFS=/ ls",
        "BASH_ENV=/tmp/evil.sh ls",
        "ENV=/tmp/evil.sh ls",
        "PYTHONPATH=/tmp/evil ls",
        "NODE_OPTIONS=--require=/tmp/evil.js ls",
        "GIT_SSH_COMMAND='evil' git status",
        "GIT_CONFIG_PARAMETERS='evil' git status",
        "GIT_EXTERNAL_DIFF=evil git diff",
        "PAGER=evil git log",
        "EDITOR=evil git status",
        "FOO=bar ls",
        "LANG=$(rm -rf /) git status",
        "LANG=`id` git status",
        "LANG=${IFS} git status",
        "LANG=C",
        '"LANG"=C git status',
    ],
)
def test_ast_rejects_unsafe_or_standalone_env_assignments(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 7. Extended git read-only subcommands & flag checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "git -P status",
        "git --bare log -n 5",
        "git --no-optional-locks status",
        "git --literal-pathspecs diff",
        "git --glob-pathspecs ls-files",
        "git --noglob-pathspecs status",
        "git --icase-pathspecs grep foo",
        "git -C sub --no-optional-locks -P status",
        "git annotate src/app.py",
        "git diff-tree --no-commit-id --name-only -r HEAD",
        "git diff-index --quiet HEAD",
        "git diff-files",
        "git for-each-ref --format='%(refname:short)' refs/heads/",
        "git check-attr -a README.md",
        "git count-objects -vH",
        "git var GIT_AUTHOR_IDENT",
        "git version",
        "git --version",
        "git help status",
        "git help -a",
        "git name-rev HEAD",
        "git tag -v v1.0",
        "git tag --verify v1.0",
        "git symbolic-ref HEAD",
        "git symbolic-ref --short HEAD",
        "git symbolic-ref -q HEAD",
        "git config --get user.name",
        "git config --get-all user.name",
        "git config --get-regexp '^user\\.'",
        "git status -uno",
        "git log --oneline -n 5",
        "git diff --no-ext-diff",
    ],
)
def test_ast_allows_extended_git_read_only_commands(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "git -c core.pager=evil log",
        "git --config-env=core.pager=CMD status",
        "git --exec-path=/evil status",
        "git --upload-pack=evil status",
        "git --git-dir=/evil status",
        "git log -o out.txt",
        "git diff -opwn.txt",
        "git status -o pwn.txt",
        "git diff --output=pwn.txt",
        "git log --output pwn.txt",
        "git diff --ext-diff",
        "git branch -D main",
        "git branch -m old new",
        "git branch -c a b",
        "git branch --set-upstream-to=origin/main",
        "git branch --unset-upstream",
        "git branch new-branch",
        "git tag -a v1 -m msg",
        "git tag -s v1 -m msg",
        "git tag -d v1",
        "git tag -f v1",
        "git tag -v -d v1",
        "git symbolic-ref HEAD refs/heads/evil",
        "git symbolic-ref -d HEAD",
        "git symbolic-ref --delete HEAD",
        "git symbolic-ref",
        "git config --list",
        "git config -l",
        "git config user.name evil",
        "git config --get --unset user.name",
        "git help --web status",
        "git help -m status",
        "git help --info status",
        "git remote add origin https://example.com/r.git",
        "git stash pop",
    ],
)
def test_ast_rejects_git_write_exec_and_unsafe_flags(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 8. Malformed syntax always fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "",
        "   ",
        "\n\t",
        "# comment only",
        ";",
        ";;",
        "ls ;; pwd",
        "ls; ; pwd",
        "&& ls",
        "ls &&",
        "ls ||",
        "| ls",
        "ls |",
        "ls |&",
        "(ls",
        "ls)",
        "()",
        "{ ls",
        "{ ls }",
        "{ }",
        "}",
        "echo 'unclosed",
        'echo "unclosed',
        'echo "a\nb"',
        "echo 'a\nb'",
        "ls \\",
        "echo $(ls",
        "echo $( (ls)",
        "ls {a,b}",
        "(ls) extra",
    ],
)
def test_ast_malformed_syntax_fails_closed(cmd: str) -> None:
    assert _ro(cmd) is False


# ---------------------------------------------------------------------------
# 9. Audit regressions: strict fd duplication & outside-workspace unwrapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "echo hi >&3",
        "echo hi 3>&1",
        "echo hi 3>&2",
        "cat <&3",
        "cat 3<&0",
    ],
)
def test_ast_rejects_arbitrary_fd_duplication(cmd: str) -> None:
    assert _ro(cmd) is False


@pytest.mark.parametrize(
    "cmd",
    [
        "echo hi 2>&1",
        "echo hi 1>&2",
        "echo hi >&2",
        "cat <&0",
    ],
)
def test_ast_allows_standard_fd_duplication(cmd: str) -> None:
    assert _ro(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "(cd && ls)",
        "{ cd; ls; }",
        "(cd /etc && cat passwd)",
        "{ cat /etc/passwd; }",
        "cd -",
        "(cat ..)",
        "LANG=C cd",
        "(cd src) && cat ../outside.txt",
    ],
)
def test_outside_paths_flags_subshell_brace_and_cd_escapes(cmd: str, tmp_path: Path) -> None:
    assert bash_outside_paths(cmd, tmp_path)


def test_outside_paths_preserves_subshell_cwd_isolation_and_quoted_parens(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    assert bash_outside_paths("(cd src && cat ../README.md)", tmp_path) == []
    assert bash_outside_paths('echo "(cd)"', tmp_path) == []


@pytest.mark.parametrize(
    "cmd",
    [
        "(cd && ls)",
        "{ cd; ls; }",
        "(cd /etc && cat passwd)",
        "{ cat /etc/passwd; }",
        "cd -",
        "LANG=C cd",
        "(cd src) && cat ../outside.txt",
    ],
)
def test_outside_posix_paths_flags_subshell_brace_and_cd_escapes(cmd: str) -> None:
    assert bash_outside_posix_paths(cmd, "/work", home="/home/alice")


def test_outside_posix_paths_allows_subshell_relative_inside() -> None:
    assert bash_outside_posix_paths("(cd src && cat ../README.md)", "/work", home="/home/alice") == []
