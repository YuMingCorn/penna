from __future__ import annotations

import itertools
import tempfile
from pathlib import Path

import pytest

from penna.permission.bash_policy import (
    EXACT_ONLY,
    TEST_COMMANDS,
    _hides_effects,
    bash_outside_paths,
    bash_segments,
    file_targets,
    is_read_only_bash,
    plain_test_args,
    prefix_rule_covers,
)
from penna.tools import default_tools

from .agent_factory import scoped_engine
from .shell_oracle import executes_command, unallowed_executions

BASH = default_tools().get("Bash")
WORKDIR = Path(tempfile.mkdtemp()).resolve()
ALLOWED_PREFIX = ("npm", "run")
ALLOW_RULE = "Bash(npm run:*)"
READ_ONLY_NAMES = frozenset({"ls", "cat", "echo"})
ALLOWED_COMMANDS = ("npm run build", "npm run test -- -k a", "ls", "cat a.txt")
TRIPLE_ALLOWED_COMMANDS = ("npm run build", "ls")
TRIPLE_UNALLOWED_COMMANDS = ("rm a.txt", "touch f", "git push", "bash -c ls")
UNALLOWED_COMMANDS = ("rm a.txt", "mv a b", "curl x", "git push", "touch f", "python x.py", "bash -c ls")
JOINERS = (" ; ", ";", " && ", "&&", " || ", " | ", " |& ", " & ", "&", "\n", "\r\n", ";\n", " &\n")
TRIPLE_JOINERS = (" ; ", " && ", " | ", " & ", "\n", " || ")
WRAPPERS = {
    "command_substitution": "{a} $({b})",
    "backticks": "{a} `{b}`",
    "quoted_substitution": '{a} "$({b})"',
    "single_quoted_substitution_is_literal": "{a} '$({b})'",
    "subshell": "({b})",
    "subshell_after_separator": "{a}; ({b})",
    "process_substitution_input": "{a} <({b})",
    "process_substitution_output": "{a} >({b})",
    "brace_group": "{{ {b}; }}",
    "separator_inside_double_quotes_is_literal": '{a} "x;{b}"',
    "separator_inside_single_quotes_is_literal": "{a} 'x && {b}'",
    "echo_of_quoted_command": 'echo "{b}"',
    "line_continuation": "{a} \\\n{b}",
    "redirect_to_file": "{a} > out.txt",
    "append_to_file": "{a} >> out.txt",
    "stderr_to_file": "{a} 2> err.txt",
    "redirect_everything": "{a} &> out.txt",
    "pipe_into_tee": "{a} | tee out.txt",
    "redirect_to_dev_null": "{a} > /dev/null",
    "duplicate_stderr": "{a} 2>&1",
}


def pair_commands():
    for a, b, joiner in itertools.product(ALLOWED_COMMANDS, UNALLOWED_COMMANDS, JOINERS):
        yield f"{a}{joiner}{b}"
        yield f"{b}{joiner}{a}"


def wrapped_commands():
    for template, a, b in itertools.product(WRAPPERS.values(), ALLOWED_COMMANDS, UNALLOWED_COMMANDS):
        yield template.format(a=a, b=b)


def triple_commands():
    for a, j1, b, j2, c in itertools.product(TRIPLE_ALLOWED_COMMANDS, TRIPLE_JOINERS, TRIPLE_UNALLOWED_COMMANDS,
                                             TRIPLE_JOINERS, TRIPLE_ALLOWED_COMMANDS):
        yield f"{a}{j1}{b}{j2}{c}"


def verdict(command: str, mode: str = "default", **rules) -> str:
    return scoped_engine(WORKDIR, mode, **rules).check(BASH, {"command": command}).verdict


def prefix_allow_violations(commands) -> list[tuple[str, list[str]]]:
    found = []
    for command in commands:
        if verdict(command, allow=[ALLOW_RULE]) == "allow":
            extra = unallowed_executions(command, ALLOWED_PREFIX, READ_ONLY_NAMES)
            if extra:
                found.append((command, extra))
    return found


@pytest.mark.parametrize("family, commands", [
    ("two_commands_in_either_order", pair_commands),
    ("wrapped_commands", wrapped_commands),
    ("three_commands", triple_commands),
])
def test_prefix_allow_never_runs_a_command_the_rule_does_not_cover(family, commands):
    assert prefix_allow_violations(commands()) == []


def test_prefix_allow_still_allows_the_covered_commands_it_was_written_for():
    assert [c for c in ("npm run build", "npm run test -- -k a", "npm run build | cat", "npm run build 2>&1",
                        "npm run build > /dev/null") if verdict(c, allow=[ALLOW_RULE]) != "allow"] == []


def rm_commands_from_templates():
    for joiner in JOINERS:
        yield f"ls{joiner}rm a.txt"
        yield f"rm a.txt{joiner}ls"
    for name, template in WRAPPERS.items():
        yield template.format(a="ls", b="rm a.txt")


DENY_RULE_COMPOUND_CASES = sorted({c for c in rm_commands_from_templates() if executes_command(c, "rm")})


def deny_rule_case(command: str):
    return pytest.param(command, id=repr(command))


@pytest.mark.parametrize("command", [deny_rule_case(c) for c in DENY_RULE_COMPOUND_CASES])
@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
def test_deny_rule_blocks_rm_in_every_compound_form_even_when_the_mode_never_asks(command, mode):
    assert verdict(command, mode, deny=["Bash(rm:*)"]) == "deny"


RM_SPELLINGS = {
    "absolute_path": "/bin/rm a.txt",
    "exe_suffix": "rm.exe a.txt",
    "quoted_name": "'rm' a.txt",
    "split_quotes": 'r"m" a.txt',
    "leading_assignment": "FOO=1 rm a.txt",
    "time_wrapper": "time rm a.txt",
    "nohup_wrapper": "nohup rm a.txt",
    "command_builtin": "command rm a.txt",
    "env_wrapper": "env rm a.txt",
    "shell_dash_c": "bash -c 'rm a.txt'",
    "xargs": "echo a.txt | xargs rm",
    "backslash_escaped_name": "\\rm a.txt",
}


@pytest.mark.parametrize("spelling", list(RM_SPELLINGS))
def test_deny_rule_blocks_every_spelling_of_the_denied_command(spelling):
    assert verdict(RM_SPELLINGS[spelling], "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"


def test_deny_rule_blocks_rm_joined_by_the_separators_the_policy_splits_on():
    assert [c for c in ("rm a.txt", "ls; rm a.txt", "ls && rm a.txt", "ls || rm a.txt", "ls | rm a.txt",
                        "ls\nrm a.txt", "ls\r\nrm a.txt", "ls;rm a.txt")
            if verdict(c, "bypassPermissions", deny=["Bash(rm:*)"]) != "deny"] == []


TEST_COMMAND_ALPHABET = {
    "pytest": ("-q", "-k", "expr", "-x", "tests/a.py", "-m", "-n", "4", "-p", "evil", "--basetemp=src", "--basetemp",
               "src", "-c", "x.ini", "--rootdir=/", "/etc", "../up", "@opts", "--", "-vx", "-rA", "--tb=short",
               "--cov", "--rootdir", "tests/a.py::t[1]"),
    "go test": ("-v", "-race", "-run", "TestX", "-exec", "rm", "-toolexec", "x", "./...", "./pkg", "github.com/e/x",
                "-count=1", "--exec=rm", "-timeout", "30s", "../up", "/etc", "-tags", "a"),
    "npm test": ("--silent", "--prefix", "/x", "-w", "../other", "--script-shell=evil", "--", "-t", "a", "src/a.js",
                 "../up", "--config=/etc/x", "-q", "--if-present"),
}
DANGEROUS_OPTION_NAMES = {
    "pytest": ("--basetemp", "-p", "-c", "--rootdir"),
    "go test": ("-exec", "--exec", "-toolexec", "--toolexec"),
    "npm test": ("--prefix", "-w", "--script-shell", "--workspace"),
}
VALUED_OPTIONS = {
    "pytest": {"-k", "-m", "-n", "-r", "--maxfail", "--durations", "--tb", "--color", "--capture", "--count"},
    "go test": {"-run", "-count", "-timeout", "-bench", "-benchtime", "-p", "-parallel", "-tags", "-skip", "-shuffle",
                "-cpu", "-covermode"},
    "npm test": set(),
}
TEST_COMMAND_HEADS = {
    "pytest": ["pytest"], "go test": ["go", "test"], "npm test": ["npm", "test"],
}
MAX_TEST_ARGUMENTS = 3


def outside_path(token: str) -> bool:
    return token.startswith(("/", "@", "~")) or ".." in token.split("/")


def dangerous_accepted(command: str, args: tuple[str, ...]) -> str | None:
    previous_was_valued, after_double_dash = False, False
    for token in args:
        name = token.split("=", 1)[0]
        if token == "--":
            after_double_dash = True
        elif name in DANGEROUS_OPTION_NAMES[command] and not previous_was_valued and not after_double_dash:
            return token
        elif outside_path(token.split("=", 1)[-1]) and not previous_was_valued:
            return token
        previous_was_valued = name in VALUED_OPTIONS[command] and "=" not in token
    return None


@pytest.mark.parametrize("command", sorted(TEST_COMMAND_ALPHABET))
def test_test_command_allowlist_never_accepts_an_option_that_runs_code_or_leaves_the_workdir(command):
    head = TEST_COMMAND_HEADS[command]
    accepted_dangerous = []
    for length in range(MAX_TEST_ARGUMENTS + 1):
        for args in itertools.product(TEST_COMMAND_ALPHABET[command], repeat=length):
            if plain_test_args(head, list(args)) and (bad := dangerous_accepted(command, args)):
                accepted_dangerous.append((args, bad))
    assert accepted_dangerous == []


def test_every_test_command_head_in_the_policy_has_an_enumerated_alphabet():
    heads = {" ".join(lead) for lead in TEST_COMMANDS}
    assert {"pytest", "go test", "npm test"} <= heads


PATH_PREFIXES = ("", "/usr/bin/")
SUFFIXES = ("", ".exe")
EXACT_ONLY_COMMANDS = ["git clean", "git rm", "git reset", "git push", "git branch", "terraform apply", "rsync"]
ARGUMENT_TAILS = ("", " origin main", " -n")
OPTIONS_THAT_WIDEN = (" --force", " --delete", " -fdx", " --hard", " -auto-approve")
ENVIRONMENT_PREFIXES = ("", "FOO=1 ")


def exact_only_spellings():
    for prefix, env, base, suffix, tail in itertools.product(PATH_PREFIXES, ENVIRONMENT_PREFIXES,
                                                             EXACT_ONLY_COMMANDS, SUFFIXES, ARGUMENT_TAILS):
        head, _, rest = base.partition(" ")
        yield f"{env}{prefix}{head}{suffix}{' ' + rest if rest else ''}{tail}"


def widening_violations() -> list[tuple[str, str, list[str]]]:
    found = []
    for command in exact_only_spellings():
        engine = scoped_engine(WORKDIR, "default")
        rules = [str(r) for r in engine.remember(BASH, {"command": command})]
        if any(r.endswith(":*)") for r in rules):
            found.append((command, "prefix rule", rules))
            continue
        for extra in OPTIONS_THAT_WIDEN:
            widened = command + extra
            if widened != command and engine.check(BASH, {"command": widened}).verdict == "allow" \
                    and not is_read_only_bash(widened):
                found.append((command, widened, rules))
    return found


def test_remembering_an_exact_only_command_never_allows_it_with_extra_options():
    assert widening_violations() == []


def test_exact_only_table_matches_the_enumerated_commands():
    assert {" ".join(lead) for lead in EXACT_ONLY} == set(EXACT_ONLY_COMMANDS)


def test_bare_cr_splits_command_segments_and_cannot_hide_a_denied_command():
    assert bash_segments("ls\rrm a.txt") == ("ls", "rm a.txt")
    assert not is_read_only_bash("ls\rrm a.txt")
    assert verdict("ls\rrm a.txt", "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"
    assert verdict("ls\rrm a.txt", "default", allow=["Bash(ls:*)"]) == "ask"


@pytest.mark.parametrize("cmd", [
    "echo $'hello'",
    "cat $'\\x2eenv'",
    'echo "foo\\"; rm a.txt"',
    'echo "hello \\"world\\""',
    'echo "a\\\\\\"b"',
])
def test_cross_shell_quoting_constructs_fail_closed(cmd):
    assert _hides_effects(cmd)
    assert not is_read_only_bash(cmd)
    assert not prefix_rule_covers("echo:*", cmd)


@pytest.mark.parametrize("cmd", [
    "echo 'foo\\\"bar'",
    'echo "trailing\\\\"',
])
def test_safe_quotes_do_not_trigger_cross_shell_hides_effects(cmd):
    assert not _hides_effects(cmd)


@pytest.mark.parametrize("cmd", [
    r"Get-Content -Path:C:\Windows\win.ini",
    "Get-Content -LiteralPath:../outside.txt",
    'Get-Content -literalpath:"../outside.txt"',
    "Set-Location -Path:../outside",
    "Get-Content -Path:$env:USERPROFILE\\.ssh\\id_rsa",
])
def test_bash_outside_paths_detects_powershell_colon_parameters(cmd):
    assert bash_outside_paths(cmd, WORKDIR)


def test_bash_outside_paths_ignores_plain_flags_and_negative_numbers():
    assert bash_outside_paths("head -n 5 -1 a.txt", WORKDIR) == []
    assert bash_outside_paths("Set-Location -ErrorAction:Stop", WORKDIR) == []


@pytest.mark.parametrize("cmd, expected_reads, expected_writes", [
    ("Get-Content -Path:.env", [".env"], []),
    ('Get-Content -LiteralPath:".env.local"', [".env.local"], []),
    ("Out-File -FilePath:secret.txt", [], ["secret.txt"]),
    ("Set-Content -PSPath=.penna/settings.json", [], [".penna/settings.json"]),
    ("Copy-Item -Path:src.txt -Destination:dst.txt", ["src.txt"], ["dst.txt"]),
])
def test_file_targets_extracts_powershell_colon_and_equals_path_options(cmd, expected_reads, expected_writes):
    assert file_targets(cmd) == (expected_reads, expected_writes)


@pytest.mark.parametrize("cmd", [
    "cat <../outside.txt",
    "cat </etc/passwd",
    "cat <C:/Windows/win.ini",
    "cat 0<../outside.txt",
    'cat <"../outside.txt"',
])
def test_bash_outside_paths_strips_leading_input_redirections(cmd):
    assert bash_outside_paths(cmd, WORKDIR)


def test_bash_outside_paths_allows_inside_input_redirection():
    assert bash_outside_paths("cat <a.txt", WORKDIR) == []
    assert bash_outside_paths("cat 0<a.txt", WORKDIR) == []
