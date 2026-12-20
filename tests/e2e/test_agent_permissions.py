"""Permission modes, settings rules and hooks as a user of `penna -p` meets them.

`-p` cannot ask anything, so a call that would need a confirmation is refused. Each test runs a scripted model that
tries a Write or a Bash command and checks three things: whether the file or side effect exists, what the stream-json
events say, and what the model was told on its next request.
"""

from __future__ import annotations

from .agent_helpers import (
    project_settings,
    py_command,
    run_script,
    tool_texts,
    write_files,
)
from .harness import say, use

WRITE = use("Write", {"file_path": "notes.txt", "content": "from the model\n"})
BASH_WRITE = use("Bash", {"command": "echo made-by-bash > made.txt"})


def test_default_mode_refuses_an_edit_because_nobody_can_confirm_it(tmp_path):
    work = tmp_path / "work"
    result, server = run_script(work, [WRITE, say("I could not write the file.")], "create notes.txt")

    assert result.ok, result.describe()
    assert not (work / "notes.txt").exists()
    decision = result.events_of("permission_decision")[0]
    assert (decision["tool"], decision["verdict"], decision["source"]) == ("Write", "deny", "non_interactive")
    refused = result.tool_results("Write")[0]
    assert refused["is_error"] and refused["content"].startswith("Permission denied")
    assert tool_texts(server.requests[1]) == [refused["content"]]       # the model was told it was refused


def test_plan_mode_lets_the_model_read_but_refuses_to_change_anything(tmp_path):
    work = write_files(tmp_path / "work", {"a.txt": "hello from a\n"})
    script = [WRITE, use("Read", {"file_path": "a.txt"}), BASH_WRITE, say("Here is my plan.")]
    result, server = run_script(work, script, "plan the change", "--mode", "plan")

    assert result.ok, result.describe()
    write, read, bash = result.events_of("tool_result")
    assert write["is_error"] and "plan" in write["content"]
    assert not read["is_error"] and "hello from a" in read["content"]
    assert bash["is_error"]
    assert not (work / "notes.txt").exists() and not (work / "made.txt").exists()
    assert [d["source"] for d in result.events_of("permission_decision")] == ["mode", "mode"]


def test_accept_edits_mode_allows_file_edits_but_still_refuses_a_shell_command_that_writes(tmp_path):
    work = tmp_path / "work"
    result, server = run_script(work, [WRITE, BASH_WRITE, say("done")], "create files", "--mode", "acceptEdits")

    assert result.ok, result.describe()
    write, bash = result.events_of("tool_result")
    assert not write["is_error"] and bash["is_error"] and bash["content"].startswith("Permission denied")
    assert (work / "notes.txt").read_text(encoding="utf-8") == "from the model\n"
    assert not (work / "made.txt").exists()


def test_bypass_mode_runs_every_tool_without_asking(tmp_path):
    work = tmp_path / "work"
    result, server = run_script(work, [WRITE, BASH_WRITE, say("done")], "create files", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    assert [r["is_error"] for r in result.events_of("tool_result")] == [False, False]
    assert (work / "notes.txt").read_text(encoding="utf-8") == "from the model\n"
    assert (work / "made.txt").read_text(encoding="utf-8").strip() == "made-by-bash"
    assert result.events_of("permission_request") == []


def test_a_deny_rule_in_the_project_settings_wins_even_in_bypass_mode(tmp_path):
    work = tmp_path / "work"
    project_settings(work, {"permissions": {"deny": ["Write(secret.txt)"]}})
    script = [use("Write", {"file_path": "secret.txt", "content": "x"}),
              use("Write", {"file_path": "public.txt", "content": "y"}), say("done")]
    result, server = run_script(work, script, "write two files", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    secret, public = result.tool_results("Write")
    assert secret["is_error"] and "Write(secret.txt)" in secret["content"]
    assert not public["is_error"]
    assert not (work / "secret.txt").exists() and (work / "public.txt").read_text(encoding="utf-8") == "y"
    assert "Write(secret.txt)" in tool_texts(server.requests[1])[0]       # the model sees which rule stopped it


def test_an_allow_rule_in_the_project_settings_lets_a_command_run_in_default_mode(tmp_path):
    work = tmp_path / "work"
    project_settings(work, {"permissions": {"allow": ["Bash(touch:*)"]}})
    script = [use("Bash", {"command": "touch allowed.txt"}), use("Bash", {"command": "rm -rf build"}), say("done")]
    result, server = run_script(work, script, "run two commands")

    assert result.ok, result.describe()
    allowed, other = result.tool_results("Bash")
    assert not allowed["is_error"] and (work / "allowed.txt").is_file()
    assert other["is_error"] and other["content"].startswith("Permission denied")     # no rule covers the second one


def test_a_before_tool_hook_that_exits_2_blocks_the_tool_and_the_model_sees_the_reason(tmp_path):
    work = write_files(tmp_path / "work", {
        "hook.py": "import sys\nsys.stderr.write('policy: no shell today')\nsys.exit(2)\n"})
    project_settings(work, {"hooks": {"before_tool": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": py_command("hook.py")}]}]}})
    script = [BASH_WRITE, WRITE, say("the shell was blocked, the file was written")]
    result, server = run_script(work, script, "do both", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    bash, write = result.events_of("tool_result")
    assert bash["is_error"] and "policy: no shell today" in bash["content"]
    assert not write["is_error"]
    assert not (work / "made.txt").exists() and (work / "notes.txt").is_file()      # only Bash is blocked
    assert "policy: no shell today" in tool_texts(server.requests[1])[0]
