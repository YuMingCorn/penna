"""session_start, session_end and user_prompt_submit hooks as a user of `penna -p` meets them: real command hooks in
the project settings, the real program, a scripted model server that records what it was sent."""

from __future__ import annotations

from .agent_helpers import project_settings, py_command, run_script, write_files
from .harness import say

LOG_HOOK = ("import json, sys\npayload = json.load(sys.stdin)\n"
            "open('lifecycle.log', 'a').write(payload['hook_event_name'] + ' ' + "
            "str(payload.get('source') or payload.get('reason')) + '\\n')\n")
CONTEXT_HOOK = ("import json\nprint(json.dumps({'hookSpecificOutput': {'additionalContext': 'CONTEXT-FROM-HOOK'}}))\n")


def command(script: str) -> dict:
    return {"hooks": [{"type": "command", "command": py_command(script)}]}


def last_user_text(request) -> str:
    return str([m for m in request.messages_of("user")][-1]["content"])


def test_a_user_prompt_hook_that_exits_2_stops_the_message_before_the_model_sees_it(tmp_path):
    work = write_files(tmp_path / "work", {
        "gate.py": "import sys\nsys.stderr.write('policy: ask me nicely')\nsys.exit(2)\n"})
    project_settings(work, {"hooks": {"user_prompt_submit": [command("gate.py")]}})

    result, server = run_script(work, [], "delete everything")

    assert result.returncode == 1, result.describe()
    assert server.requests == []                                        # nothing was sent to the model
    ran = result.events_of("hook_ran")
    assert ran and ran[0]["event"] == "user_prompt_submit" and ran[0]["blocked"]
    assert any("policy: ask me nicely" in n["text"] for n in result.events_of("notice"))
    assert result.events_of("done")[-1]["stop_reason"] == "hook_stop"


def test_a_user_prompt_hook_can_add_context_to_the_message(tmp_path):
    work = write_files(tmp_path / "work", {"ctx.py": CONTEXT_HOOK})
    project_settings(work, {"hooks": {"user_prompt_submit": [command("ctx.py")]}})

    result, server = run_script(work, [say("ok")], "hello there")

    assert result.ok, result.describe()
    sent = last_user_text(server.requests[0])
    assert sent.startswith("hello there") and "CONTEXT-FROM-HOOK" in sent


def test_session_start_runs_before_the_first_message_and_session_end_after_the_last(tmp_path):
    work = write_files(tmp_path / "work", {"log.py": LOG_HOOK, "ctx.py": CONTEXT_HOOK})
    project_settings(work, {"hooks": {"session_start": [command("ctx.py"), command("log.py")],
                                      "session_end": [command("log.py")]}})

    result, server = run_script(work, [say("ok")], "hello there")

    assert result.ok, result.describe()
    assert (work / "lifecycle.log").read_text(encoding="utf-8").split() == ["session_start", "startup",
                                                                          "session_end", "exit"]
    sent = last_user_text(server.requests[0])
    assert "<session-start-hook>" in sent and "CONTEXT-FROM-HOOK" in sent and sent.endswith("hello there")
    assert [e["event"] for e in result.events_of("hook_ran")] == ["session_start", "session_start", "session_end"]
