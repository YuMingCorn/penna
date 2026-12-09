"""`penna -p` in text output mode: stdout carries only the answer, so a script that captures it gets nothing else.

Startup notices, tool cards and the per-turn status lines go to stderr. `--output-format json|stream-json` is not
touched here (tests/e2e/test_smoke.py reads stream-json from stdout).
"""

from __future__ import annotations

from .harness import ScriptedModelServer, run_penna, say, use

TEXT = ("--output-format", "text")


def test_text_mode_prints_only_the_answer_on_stdout_and_the_status_lines_on_stderr(tmp_path):
    work = tmp_path / "work"
    script = [use("Write", {"file_path": "a.txt", "content": "hi"}), say("PONG")]
    with ScriptedModelServer(script) as server:
        result = run_penna(work, server, "Reply with exactly PONG after writing a.txt.", *TEXT)

    assert result.ok, result.describe()
    assert result.stdout.strip() == "PONG"
    assert "第 1 輪" not in result.stdout and "完成" not in result.stdout and "Write" not in result.stdout
    assert "完成" in result.stderr and "Write" in result.stderr


def test_a_builtin_slash_command_in_print_mode_is_refused_and_not_sent_to_the_model(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([]) as server:
        result = run_penna(work, server, "/compact", *TEXT)

    assert result.returncode == 2, result.describe()
    assert "/compact" in result.stderr and result.stdout.strip() == ""
    assert server.requests == []


def test_a_prompt_that_starts_with_a_path_is_still_sent_to_the_model(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("It is a path.")]) as server:
        result = run_penna(work, server, "/etc/hosts what is this?", *TEXT)

    assert result.ok, result.describe()
    assert result.stdout.strip() == "It is a path."
