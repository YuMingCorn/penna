"""Core agent paths seen through `penna -p`: real tools on a small repo, the task flow of two real traces, the
loop guard, and the way model-server and tool-call errors reach the user.

Each test scripts the model server (tests/e2e/harness.py), runs the real program, and asserts only what a user can
observe: the stream-json events, the files on disk, the exit code and what the model was sent on each request.
"""

from __future__ import annotations

import pytest

from .agent_helpers import all_text, py_command, read_task, run_script, seed_live_task, tool_texts, write_files
from .harness import fail, message_text, say, use

FIXTURE_REPO = {
    "src/util.py": "def helper():\n    return 1  # TODO: remove\n",
    "src/app.py": "from util import helper\n\n\ndef main():\n    return helper() + 1\n",
    "README.md": "# Demo\nTODO write docs\n",
}


# ---- the task flow of two real traces ------------------------------------------------------------------------------

def test_trace_a_edit_then_passing_test_run_then_task_completed_is_accepted(tmp_path):
    """Trace A: the model edited a file, ran the checks (exit 0) and marked its task completed. The old gate refused."""
    work = write_files(tmp_path / "work", {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "check.py": "from calc import add\nassert add(2, 3) == 5, 'add is wrong'\nprint('ALL GOOD')\n",
    })
    script = [
        use("TaskCreate", {"subject": "Fix add"}),
        use("TaskUpdate", {"taskId": "1", "status": "in_progress"}),
        use("Edit", {"file_path": "calc.py", "old_string": "a - b", "new_string": "a + b"}),
        use("Bash", {"command": py_command("check.py")}),
        use("TaskUpdate", {"taskId": "1", "status": "completed", "verification_evidence": "check.py printed ALL GOOD"}),
        say("Fixed add(); check.py passes."),
    ]
    result, server = run_script(work, script, "Fix add() so that check.py passes", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    assert "return a + b" in (work / "calc.py").read_text(encoding="utf-8")
    bash = result.tool_results("Bash")[0]
    assert bash["exit_code"] == 0 and not bash["is_error"] and "ALL GOOD" in bash["content"]
    completed = result.tool_results("TaskUpdate")[-1]
    assert not completed["is_error"] and "completed" in completed["content"]
    assert read_task(work)["status"] == "completed"
    # the answer is the model's own words: nothing was appended or held back, and no extra model call was needed
    assert result.final_text == "Fixed add(); check.py passes."
    assert result.done is not None and result.done["stop_reason"] == "end_turn"
    assert len(server.requests) == len(script)
    assert "ALL GOOD" in tool_texts(server.requests[4])[-1]


def test_trace_c_a_plain_question_is_answered_while_an_older_task_is_still_in_progress(tmp_path):
    """Trace C: a task from an earlier request stays in_progress; the new request only asks a question."""
    work = tmp_path / "work"
    task_file = seed_live_task(work, "Fix the third lint round")
    answer = "About 13k tokens are in use. Task #1 is still in progress."
    result, server = run_script(work, [say(answer)], "Can you print the context information?")

    assert result.ok, result.describe()
    assert result.final_text == answer
    assert result.done is not None and result.done["stop_reason"] == "end_turn"
    assert len(server.requests) == 1                # strict script: a held-back answer would ask the model again
    assert [e for e in result.events_of("tool_call")] == []
    assert '"in_progress"' in task_file.read_text(encoding="utf-8")


# ---- the loop guard -------------------------------------------------------------------------------------------------

def test_loop_guard_stops_a_model_that_rewrites_the_same_file_and_rereads_it_forever(tmp_path):
    work = tmp_path / "work"
    script = []
    for _ in range(12):
        script += [use("Write", {"file_path": "a.txt", "content": "same\n"}), use("Read", {"file_path": "a.txt"})]
    script.append(say("done"))                       # never reached when the guard works
    result, server = run_script(work, script, "keep a.txt right", "--mode", "acceptEdits", strict=False)

    blocked = [r for r in result.events_of("tool_result") if "[loop_guard]" in r["content"]]
    assert blocked and all(r["is_error"] for r in blocked), result.describe()
    assert len(server.requests) < len(script) - 8, "the run went on although it repeated the same calls"
    assert not result.ok and result.done is not None and result.done["stop_reason"] != "end_turn"
    assert (work / "a.txt").read_text(encoding="utf-8") == "same\n"
    assert any("[loop_guard]" in text for text in tool_texts(server.requests[-1]))     # the model was told why


@pytest.mark.xfail(strict=True, reason="Q12: loop guard window reset by mutating tools (Bash and TaskUpdate without a "
                                       "target path clear the whole repeat window, so trace C's spin is never seen)")
def test_loop_guard_stops_trace_c_spin_of_bash_and_taskupdate_completed_to_completed(tmp_path):
    """Trace C ran 232 model turns: Bash (lint), TaskUpdate completed->completed, Bash, TaskUpdate ... until Esc."""
    work = write_files(tmp_path / "work", {"lint.py": "print('lint ok')\n"})
    script = [use("TaskCreate", {"subject": "Lint"}), use("TaskUpdate", {"taskId": "1", "status": "completed"})]
    for _ in range(14):
        script += [use("Bash", {"command": py_command("lint.py")}),
                   use("TaskUpdate", {"taskId": "1", "status": "completed"})]
    script.append(say("done"))
    result, server = run_script(work, script, "finish the lint task", "--mode", "bypassPermissions", strict=False)

    blocked = [r for r in result.events_of("tool_result") if "[loop_guard]" in r["content"]]
    assert blocked, f"{len(server.requests)} model turns ran and no repeat was blocked"
    assert len(server.requests) < 20


@pytest.mark.xfail(strict=True, reason="Q12: loop guard window reset by mutating tools (an Edit drops every earlier "
                                       "call on its path, so an edit/revert cycle never repeats three times)")
def test_loop_guard_stops_a_model_that_flips_an_edit_back_and_forth_and_rereads_the_file(tmp_path):
    """alpha->beta, Read, beta->alpha, Read, ... every call differs from its neighbour, the whole cycle repeats."""
    work = write_files(tmp_path / "work", {"a.txt": "alpha\n"})
    script = []
    for _ in range(8):
        script += [use("Edit", {"file_path": "a.txt", "old_string": "alpha", "new_string": "beta"}),
                   use("Read", {"file_path": "a.txt"}),
                   use("Edit", {"file_path": "a.txt", "old_string": "beta", "new_string": "alpha"}),
                   use("Read", {"file_path": "a.txt"})]
    script.append(say("done"))
    result, server = run_script(work, script, "get a.txt right", "--mode", "acceptEdits", strict=False)

    blocked = [r for r in result.events_of("tool_result") if "[loop_guard]" in r["content"]]
    assert blocked, f"{len(server.requests)} model turns ran and no repeat was blocked"
    assert len(server.requests) < 25


# ---- real tools on a fixture repo ----------------------------------------------------------------------------------

def test_glob_grep_edit_and_read_work_on_a_small_repo_and_each_result_reaches_the_model(tmp_path):
    work = write_files(tmp_path / "work", FIXTURE_REPO)
    script = [
        use("Glob", {"pattern": "**/*.py"}),
        use("Grep", {"pattern": "TODO", "output_mode": "content"}),
        use("Edit", {"file_path": "src/app.py", "old_string": "helper() + 1", "new_string": "helper() + 2"}),
        use("Read", {"file_path": "src/app.py"}),
        say("app.py now adds 2."),
    ]
    result, server = run_script(work, script, "Find the TODOs and make app.py add 2", "--mode", "acceptEdits")

    assert result.ok, result.describe()
    glob, grep, edit, read = (result.tool_results(n)[0] for n in ("Glob", "Grep", "Edit", "Read"))
    assert sorted(glob["content"].splitlines()) == ["src/app.py", "src/util.py"] and not edit["is_error"]
    assert "src/util.py:2:" in grep["content"] and "README.md:2:TODO write docs" in grep["content"]
    assert "return helper() + 2" in read["content"] and "return helper() + 1" not in read["content"]
    assert (work / "src" / "app.py").read_text(encoding="utf-8").endswith("return helper() + 2\n")
    assert (work / "src" / "util.py").read_text(encoding="utf-8") == FIXTURE_REPO["src/util.py"]
    for i, name in enumerate(["Glob", "Grep", "Edit", "Read"]):      # request i+1 carries the result of call i
        assert tool_texts(server.requests[i + 1])[-1] == result.tool_results(name)[0]["content"]


def test_an_edit_that_does_not_match_fails_visibly_and_the_model_can_correct_it(tmp_path):
    work = write_files(tmp_path / "work", {"cfg.txt": "mode=fast\nlevel=3\n"})
    script = [
        use("Edit", {"file_path": "cfg.txt", "old_string": "mode=slow", "new_string": "mode=safe"}),
        use("Edit", {"file_path": "cfg.txt", "old_string": "mode=fast", "new_string": "mode=safe"}),
        say("cfg.txt now says mode=safe."),
    ]
    result, server = run_script(work, script, "set the mode to safe", "--mode", "acceptEdits")

    assert result.ok, result.describe()
    first, second = result.tool_results("Edit")
    assert first["is_error"] and not second["is_error"]
    assert (work / "cfg.txt").read_text(encoding="utf-8") == "mode=safe\nlevel=3\n"
    assert tool_texts(server.requests[1])[-1] == first["content"]       # the model saw why the first edit failed


def test_bash_output_reaches_the_next_request_and_a_failing_exit_code_is_visible(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Bash", {"command": "echo hello-bash-output"}),
        use("Bash", {"command": "echo boom-on-stderr >&2; exit 3"}),
        say("The second command failed with exit code 3."),
    ]
    result, server = run_script(work, script, "run two commands", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    ok, bad = result.tool_results("Bash")
    assert (ok["exit_code"], ok["is_error"], ok["content"].strip()) == (0, False, "hello-bash-output")
    assert (bad["exit_code"], bad["is_error"]) == (3, True)
    assert "boom-on-stderr" in bad["content"] and "3" in bad["content"]
    assert "hello-bash-output" in tool_texts(server.requests[1])[-1]
    last_tool = tool_texts(server.requests[2])[-1]
    assert "boom-on-stderr" in last_tool and "exit code 3" in last_tool


# ---- errors ---------------------------------------------------------------------------------------------------------

def test_a_server_error_500_is_retried_and_the_run_still_completes(tmp_path):
    work = tmp_path / "work"
    result, server = run_script(work, [fail(500, "upstream exploded"), say("recovered fine")], "hello")

    assert result.ok, result.describe()
    assert result.final_text == "recovered fine"
    assert len(server.requests) == 2
    assert server.requests[1].messages == server.requests[0].messages       # the same conversation was sent again
    assert result.events_of("error") == []


def test_a_client_error_400_ends_the_run_with_an_error_and_is_not_retried(tmp_path):
    work = tmp_path / "work"
    result, server = run_script(work, [fail(400, "bad request ZZZ")], "hello")

    assert result.returncode == 1
    assert result.done is not None and result.done["stop_reason"] == "error"
    errors = result.events_of("error")
    assert errors and "400" in errors[0]["message"] and "bad request ZZZ" in errors[0]["message"]
    assert len(server.requests) == 1


def test_broken_tool_arguments_and_an_unknown_tool_come_back_as_errors_and_the_run_goes_on(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Write", "{not json at all"),
        use("Frobnicate", {"x": 1}),
        use("Read", {"nope": 1}),
        say("I could not use those tools."),
    ]
    result, server = run_script(work, script, "try some tools", "--mode", "bypassPermissions")

    assert result.ok and result.final_text == "I could not use those tools."
    write, frob, read = result.events_of("tool_result")
    assert write["is_error"] and "invalid arguments for Write" in write["content"]
    assert frob["is_error"] and "unknown tool 'Frobnicate'" in frob["content"] and "Read" in frob["content"]
    assert read["is_error"] and "file_path" in read["content"]
    assert [m for m in tool_texts(server.requests[3])] == [write["content"], frob["content"], read["content"]]
    assert not any((work / name).exists() for name in ("nope", "Frobnicate"))
    assert all(message_text(m) != "" for m in server.requests[3].messages_of("tool"))
    assert "Frobnicate" not in all_text(server.requests[0])
