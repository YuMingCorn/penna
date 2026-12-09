from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from penna.permission.engine import SECRET_ENV_REASON, _inspect_heredocs
from penna.tools import default_tools

from .agent_factory import scoped_engine

BASH = default_tools().get("Bash")
WORKDIR = Path(tempfile.mkdtemp()).resolve()


def _strip_safe_quoted_heredocs(command: str) -> str | None:
    return _inspect_heredocs(command)[0]


def check(command: str, mode: str = "default", workdir: Path = WORKDIR, **rules):
    return scoped_engine(workdir, mode, **rules).check(BASH, {"command": command})


def verdict(command: str, mode: str = "default", workdir: Path = WORKDIR, **rules) -> str:
    return check(command, mode, workdir, **rules).verdict


class _AllowAllClassifier:
    async def classify(self, tool, args, context):
        return "allow", "classifier allowed"


# ---- Safe quoted heredocs --------------------------------------------------

def test_quoted_heredoc_with_apostrophe_allows_in_bypass_and_asks_in_default():
    cmd = 'cd "C:/tmp" && python - <<\'EOF\'\n# apostrophe\'s test\nprint("ok")\nEOF'
    assert verdict(cmd, "bypassPermissions") == "allow"
    assert verdict(cmd, "dontAsk") == "deny"      # 要問的，dontAsk 一律拒絕
    assert verdict(cmd, "default") == "ask"
    assert verdict(cmd, "plan") == "deny"


def test_quoted_heredoc_followed_by_another_command_allows_in_bypass():
    cmd = "cat > /tmp/cfg.json <<'EOF'\n{\"k\": \"v\"}\nEOF\npython train.py"
    assert verdict(cmd, "bypassPermissions") == "allow"
    assert verdict(cmd, "default") == "ask"
    assert verdict(cmd, "bypassPermissions", deny=["Bash(python:*)"]) == "deny"
    assert verdict(cmd, "bypassPermissions", deny=["Bash(cat:*)"]) == "deny"


@pytest.mark.parametrize("command", [
    'python - <<"EOF"\n# don\'t crash\nprint("ok")\nEOF',
    'python - <<\\EOF\n# don\'t crash\nprint("ok")\nEOF',
    "python - << 'EOF'\n# don't crash\nEOF",
    "python - <<-'EOF'\n\t# don't crash\n\tprint('ok')\n\tEOF",
    "python - <<'EOF'\r\n# don't crash\r\nprint(\"ok\")\r\nEOF",
    "cat > a.txt <<'EOF'\ndon't panic\nEOF\ncat > b.txt <<'END'\nwon't crash\nEND",
    "python - <<'A' 3<<'B'\ndon't 1\nA\ndon't 2\nB",
    "uv run python - <<'EOF'\n# don't crash\nEOF",
])
def test_quoted_heredoc_delimiter_variants_allow_in_bypass(command):
    assert verdict(command, "bypassPermissions") == "allow"
    assert verdict(command, "default") == "ask"


# ---- Unterminated heredocs -------------------------------------------------

@pytest.mark.parametrize("command", [
    "python - <<'EOF'\nprint('x')",
    "python - <<'EOF'\n# don't crash",
    "python - <<-'EOF'\n\tprint('x')\n  EOF",
    "python - <<'EOF'\nprint('x')\nEOF && echo trailing",
    "python - <<EOF\nprint('x')",
    "python - <<'A' 3<<'B'\nok\nA\nstill open",
])
@pytest.mark.parametrize("mode, expected", [("bypassPermissions", "ask"), ("dontAsk", "deny")])   # dontAsk 把要問的改成拒絕
def test_unterminated_heredoc_still_asks(command, mode, expected):
    assert verdict(command, mode) == expected


# ---- Unquoted heredocs -----------------------------------------------------

def test_unquoted_heredoc_with_command_substitution_is_still_denied():
    cmd = "python - <<EOF\n$(rm -rf /)\nEOF"
    decision = check(cmd, "bypassPermissions", deny=["Bash(rm:*)"])
    assert decision.verdict == "deny"
    assert decision.source == "rule"

    cmd_non_root = "python - <<EOF\n$(rm a.txt)\nEOF"
    assert verdict(cmd_non_root, "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"
    assert verdict(cmd_non_root, "bypassPermissions", ask=["Bash(rm:*)"]) == "ask"


@pytest.mark.parametrize("mode, expected", [("bypassPermissions", "ask"), ("dontAsk", "deny")])   # dontAsk 把要問的改成拒絕
def test_unquoted_heredoc_with_unmatched_quote_still_asks(mode, expected):
    cmd = "python - <<EOF\n# don't parse\nEOF"
    assert verdict(cmd, mode) == expected


# ---- Shell-targeted & opaque-command heredocs ------------------------------

@pytest.mark.parametrize("command", [
    "bash <<'EOF'\nrm -rf /\nEOF",
    "cat <<'EOF' | sh\nrm -rf /\nEOF",
])
def test_shell_targeted_heredoc_with_rm_rf_root_triggers_deny_rule(command):
    decision = check(command, "bypassPermissions", deny=["Bash(rm:*)"])
    assert decision.verdict == "deny"
    assert decision.source == "rule"


@pytest.mark.parametrize("command", [
    "bash <<'EOF'\nrm a.txt\nEOF",
    "sh <<'EOF'\nrm a.txt\nEOF",
    "cat <<'EOF' | sh\nrm a.txt\nEOF",
    "cat <<'EOF' | bash\nrm a.txt\nEOF",
    "cat <<'EOF' | /bin/sh\nrm a.txt\nEOF",
    "cat <<'EOF' | env bash\nrm a.txt\nEOF",
    "timeout 5 bash <<'EOF'\nrm a.txt\nEOF",
    "b'a'sh <<'EOF'\nrm a.txt\nEOF",
    "\\bash <<'EOF'\nrm a.txt\nEOF",
    "cat <<'EOF' | xargs rm\na.txt\nEOF",
    "powershell -Command - <<'EOF'\nrm a.txt\nEOF",
    "eval cat <<'EOF'\nrm a.txt\nEOF",
])
def test_shell_or_opaque_targeted_heredoc_triggers_deny_and_asks_without_deny(command):
    assert verdict(command, "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"
    assert verdict(command, "bypassPermissions") == "ask"
    assert verdict(command, "dontAsk") == "deny"


def test_command_runner_heredoc_is_not_stripped():
    cmd = "unbuffer python - <<'EOF'\n# don't\nEOF"
    assert _strip_safe_quoted_heredocs(cmd) is None
    assert verdict(cmd, "bypassPermissions") == "ask"


# ---- Protected files & outside-workdir writes ------------------------------

@pytest.mark.parametrize("command", [
    "cat > .env <<'EOF'\nSECRET=1\nEOF",
    "cat > .git/hooks/pre-commit <<'EOF'\n# don't skip\nEOF",
    "cat > AGENTS.md <<'EOF'\n# don't touch\nEOF",
])
def test_protected_file_write_with_quoted_heredoc_stays_guarded(tmp_path, command):
    eng = scoped_engine(tmp_path, "default")
    assert eng.engine._guarded(eng.at, BASH, {"command": command}) is True
    assert eng.suggest_rules(BASH, {"command": command}) == []
    assert eng.check(BASH, {"command": command}).verdict == "ask"
    assert verdict(command, "plan", tmp_path) == "deny"
    assert verdict(command, "bypassPermissions", tmp_path, deny=["Bash(cat:*)"]) == "deny"

    auto_eng = scoped_engine(tmp_path, "auto", classifier=_AllowAllClassifier())
    assert asyncio.run(auto_eng.check_async(BASH, {"command": command})).verdict == "ask"


def test_dot_env_heredoc_keeps_secret_env_reason(tmp_path):
    cmd = "cat > .env <<'EOF'\nSECRET=1\nEOF"
    decision = check(cmd, "default", tmp_path)
    assert decision.verdict == "ask"
    assert decision.reason == SECRET_ENV_REASON


def test_outside_workdir_write_with_quoted_heredoc_asks_in_default_and_respects_deny(tmp_path):
    outside = (tmp_path.parent / "outside_cfg.json").as_posix()
    cmd = f"cat > \"{outside}\" <<'EOF'\n{{\"k\": \"v\"}}\nEOF"
    assert verdict(cmd, "default", tmp_path) == "ask"
    assert verdict(cmd, "plan", tmp_path) == "deny"
    assert verdict(cmd, "bypassPermissions", tmp_path, deny=["Bash(cat:*)"]) == "deny"


# ---- Adversarial bypass attempts -------------------------------------------

@pytest.mark.parametrize("command", [
    'echo "hi <<\'EOF\'"\nrm a.txt\nEOF',
    "echo 'hi <<\"EOF\"'\nrm a.txt\nEOF",
    "echo hi # <<'EOF'\nrm a.txt\nEOF",
    'echo "line1\n<<\'EOF\'\n" && rm a.txt\nEOF',
    "python - <<'EOF' \\\n&& rm a.txt\nprint(1)\nEOF",
    "bash \\\n<<'EOF'\nrm a.txt\nEOF",
    "b\\\nash <<'EOF'\nrm a.txt\nEOF",
    "$(cat <<'EOF'\nrm a.txt\nEOF\n)",
    "`cat <<'EOF'\nrm a.txt\nEOF\n`",
    "rm a.txt && python - <<'EOF'\n# don't\nEOF",
    "python - <<'EOF'\n# don't\nEOF\nrm a.txt",
    "cat <<'EOF' |\nrm a.txt\nEOF\nbash",
])
def test_adversarial_heredoc_constructs_never_hide_denied_command(command):
    assert verdict(command, "bypassPermissions", deny=["Bash(rm:*)"]) == "deny"


def test_hard_deny_pattern_still_blocks_inside_safe_quoted_heredoc():
    cmd = "python - <<'EOF'\nimport os\nos.system('sudo ls')\nEOF"
    decision = check(cmd, "bypassPermissions")
    assert decision.verdict == "deny"
    assert decision.source == "hard_deny"


# ---- Direct helper unit tests & non-heredoc preservation -------------------

def test_strip_helper_returns_none_for_non_heredocs_here_strings_and_bitshifts():
    assert _strip_safe_quoted_heredocs("ls -la") is None
    assert _strip_safe_quoted_heredocs("cat <<< 'hello'") is None
    assert _strip_safe_quoted_heredocs("echo $(( 1 << 2 ))") is None
    assert _strip_safe_quoted_heredocs("echo $(( a << b ))") is None
    assert verdict("echo $(( a << b ))", "bypassPermissions") == "allow"
    assert verdict("cat <<< 'hello'", "bypassPermissions") == "allow"


def test_strip_helper_preserves_header_and_trailing_lines():
    cmd = "cd /tmp && python - <<'EOF'\n# don't\nprint(1)\nEOF\npython train.py"
    assert _strip_safe_quoted_heredocs(cmd) == "cd /tmp && python - <<'EOF'\npython train.py"


@pytest.mark.parametrize("command", [
    "bash -c 'echo hi'",
    "sh -c ls",
    "eval ls",
    "echo a | xargs echo",
    "powershell -Command 'Get-Date'",
    "echo 'unterminated",
])
@pytest.mark.parametrize("mode, expected", [("bypassPermissions", "ask"), ("dontAsk", "deny")])   # dontAsk 把要問的改成拒絕
def test_existing_opaque_commands_remain_ask(command, mode, expected):
    assert verdict(command, mode) == expected
