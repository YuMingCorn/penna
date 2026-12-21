"""State that outlives one request: resumed sessions, memory, context compaction and old settings files.

Two runs of `penna -p` share a work directory and a PENNA_HOME, so what the second run's model is sent shows whether
the first run's state arrived. Compaction needs two things: a small context window that penna learns (the server's
model list, or the AGENT_CONTEXT_TOKENS setting) and a reply whose usage says the prompt is nearly full. The script
reports that usage itself (`prompt_tokens=`), so the test does not depend on how big penna's own system prompt is.
Penna then asks the model for a summary, and the scripted reply is that summary.
"""

from __future__ import annotations

import json
import re

from .agent_helpers import all_text, run_script, seed_live_task, tool_texts, write_files
from .harness import fail, message_text, say, use

SMALL_WINDOW = 10_000         # tokens; leaves headroom above the base system prompt before Read triggers summary
NEARLY_FULL = 8_500           # the prompt size a scripted reply reports: well over that line, well under the window
CONFIGURED_WINDOW = {"AGENT_CONTEXT_TOKENS": str(SMALL_WINDOW)}


def _big(tag: str) -> str:
    """About 6,400 characters of file content: a summary of it is much shorter, so penna keeps the summary."""
    return "".join(f"{tag} line {i}: " + "x" * 60 + "\n" for i in range(100))


# ---- resume ---------------------------------------------------------------------------------------------------------

def test_resume_and_continue_carry_the_earlier_conversation_into_the_next_run(tmp_path):
    work = tmp_path / "work"
    first, _ = run_script(work, [say("Noted: your favourite colour is teal.")],
                          "Remember: my favourite colour is teal.", "--output-format", "json")
    session_id = first.events[-1]["session_id"]

    resumed, server = run_script(work, [say("It is teal.")], "What is my favourite colour?", "--resume", session_id)
    assert resumed.ok and resumed.final_text == "It is teal."
    messages = server.requests[0].messages
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    sent_texts = [message_text(m) for m in messages[1:]]
    assert sent_texts[0].endswith("Remember: my favourite colour is teal.")
    assert "<system-reminder>" in sent_texts[0]
    assert sent_texts[1] == "Noted: your favourite colour is teal."
    assert sent_texts[2].endswith("What is my favourite colour?")
    assert "<system-reminder>" in sent_texts[2]

    continued, server = run_script(work, [say("Still teal.")], "And now?", "--continue")
    assert continued.ok
    texts = [message_text(m) for m in server.requests[0].messages[1:]]
    assert texts[0].endswith("Remember: my favourite colour is teal.") and texts[-1].endswith("And now?")
    assert "It is teal." in texts and len(texts) == 5


# ---- memory ---------------------------------------------------------------------------------------------------------

def test_a_memory_the_model_writes_in_one_run_is_in_the_system_prompt_of_the_next_run(tmp_path):
    work = tmp_path / "work"
    memory = tmp_path / "memory"
    env = {"PENNA_MEMORY_PATH_OVERRIDE": str(memory)}
    note = ("---\nname: favourite colour\ndescription: The user's favourite colour is teal\ntype: user\n---\n"
            "The user's favourite colour is teal.\n")
    save = use("Write", {"file_path": str(memory / "user_colour.md"), "content": note})
    update_index = use(
        "Write",
        {
            "file_path": str(memory / "MEMORY.md"),
            "content": "- [favourite colour](user_colour.md) — The user's favourite colour is teal\n",
        },
    )

    first, server = run_script(
        work,
        [save, update_index, say("Saved to memory.")],
        "Remember that my favourite colour is teal.",
        "--mode", "acceptEdits", "--allow-memory-write", env=env,
    )
    assert first.ok, first.describe()
    saved = (memory / "user_colour.md").read_text(encoding="utf-8")
    assert re.search(r"^modified:\s*\d{4}-\d{2}-\d{2}$", saved, re.M)
    assert re.sub(r"^modified:\s*\d{4}-\d{2}-\d{2}\n", "", saved, flags=re.M) == note
    assert str(memory) in message_text(server.requests[0].messages[0])          # the model was told where memory lives
    assert "favourite colour" not in message_text(server.requests[0].messages[0])     # and there was nothing yet

    # ADR 0027: default memory_recall="auto" resolves to "llm" on the default 2-slot ScriptedModelServer.
    second, server = run_script(
        work,
        [say('{"selected": [0]}'), say("Your favourite colour is teal.")],
        "What is my favourite colour?",
        env=env,
    )
    assert second.ok, second.describe()
    system = message_text(server.requests[-1].messages[0])
    assert "[favourite colour](user_colour.md)" in system and "The user's favourite colour is teal" in system


# ---- compaction -----------------------------------------------------------------------------------------------------

def test_a_conversation_over_the_servers_small_window_is_summarised_and_keeps_the_request_the_task_and_the_edits(tmp_path):
    work = write_files(tmp_path / "work", {"a.txt": _big("A")})
    seed_live_task(work, "Keep the migration going")
    script = [use("Write", {"file_path": "out.txt", "content": "done\n"}),
              use("Read", {"file_path": "a.txt"}, prompt_tokens=NEARLY_FULL),
              say("SUMMARY-ONE: wrote out.txt, then read a.txt (100 lines starting with A)."),
              say("a.txt has 100 lines.")]
    result, server = run_script(work, script, "Write out.txt, read a.txt, then report", "--mode", "bypassPermissions",
                                context_window=SMALL_WINDOW)

    assert result.ok and result.final_text == "a.txt has 100 lines.", result.describe()
    started, done = result.events_of("compaction_started"), result.events_of("compaction_done")
    assert [e["kind"] for e in started] == ["summary"] and [e["kind"] for e in done] == ["summary"]
    assert done[0]["tokens_after"] < done[0]["tokens_before"]
    ask, after = server.requests[2], server.requests[3]
    assert ask.tools == [] and "Write out.txt, read a.txt, then report" in all_text(ask)       # the summary request
    carried = message_text(after.messages[1])                                         # the conversation now starts here
    assert "SUMMARY-ONE" in carried                                                   # what the model wrote
    assert "Write out.txt, read a.txt, then report" in carried                       # the user's request
    assert "Keep the migration going" in carried                                      # the open task
    assert "out.txt" in carried.split("modified_files:")[1].split("active_tasks")[0]  # the file that was edited
    assert [m["role"] for m in after.messages[:2]] == ["system", "user"]


def test_the_same_usage_does_not_compact_when_the_server_reports_a_large_window(tmp_path):
    work = write_files(tmp_path / "work", {"a.txt": _big("A")})
    script = [use("Read", {"file_path": "a.txt"}, prompt_tokens=NEARLY_FULL), say("a.txt has 100 lines.")]
    result, server = run_script(work, script, "Read a.txt then report", "--mode", "bypassPermissions",
                                context_window=200_000)

    assert result.ok and result.final_text == "a.txt has 100 lines.", result.describe()
    assert result.events_of("compaction_started") == [] and len(server.requests) == 2
    assert "A line 99" in tool_texts(server.requests[1])[-1]            # the whole file stayed in the conversation


def test_a_second_compaction_still_sees_the_first_summary(tmp_path):
    work = write_files(tmp_path / "work", {"a.txt": _big("A"), "b.txt": _big("B")})
    script = [use("Read", {"file_path": "a.txt"}, prompt_tokens=NEARLY_FULL),
              say("SUMMARY-ONE: read a.txt, which holds 100 lines starting with A."),
              use("Read", {"file_path": "b.txt"}, prompt_tokens=NEARLY_FULL),
              say("SUMMARY-TWO: read a.txt (A lines) and b.txt (B lines)."),
              say("Both files were read.")]
    result, server = run_script(work, script, "Read a.txt and b.txt then report", "--mode", "bypassPermissions",
                                env=CONFIGURED_WINDOW)       # here the window comes from the user's setting

    assert result.ok and result.final_text == "Both files were read.", result.describe()
    assert len(result.events_of("compaction_done")) == 2
    second_ask, last = server.requests[3], server.requests[4]
    assert second_ask.tools == [] and "SUMMARY-ONE" in all_text(second_ask)     # the model could fold it into summary two
    assert "SUMMARY-TWO" in message_text(last.messages[1])
    assert "Read a.txt and b.txt then report" in message_text(last.messages[1])


def test_when_the_summary_request_fails_the_users_request_is_still_in_the_next_prompt(tmp_path):
    work = write_files(tmp_path / "work", {"a.txt": _big("A")})
    seed_live_task(work, "Keep the migration going")
    script = [use("Read", {"file_path": "a.txt"}, prompt_tokens=NEARLY_FULL), fail(400, "summary refused"),
              say("Finished without a summary.")]
    result, server = run_script(work, script, "Read a.txt then report", "--mode", "bypassPermissions",
                                context_window=SMALL_WINDOW)

    assert result.ok and result.final_text == "Finished without a summary.", result.describe()
    assert len(result.events_of("compaction_done")) == 1
    carried = message_text(server.requests[2].messages[1])
    assert "Read a.txt then report" in carried                  # a failed threshold summary keeps every message as it was
    assert "Keep the migration going" not in carried            # (no recovery header is written; the open task is not in it)
    assert "對話保持原樣" in str(result.events_of("compaction_done")[0])
    assert result.events_of("error") == []


# ---- old settings ---------------------------------------------------------------------------------------------------

def _old_user_settings(home, *, constants: dict[str, int | float]):
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "settings.json").write_text(json.dumps({"constants": constants}), encoding="utf-8")
    generated = {f"constants.{name}": value for name, value in constants.items()}     # what penna wrote, never edited
    (home / ".penna" / "settings.baseline.json").write_text(
        json.dumps({"schema": 1, "generated": generated, "explicit": []}), encoding="utf-8")


def test_an_old_settings_file_with_a_removed_constant_at_its_generated_default_loads_cleanly(tmp_path):
    home = tmp_path / "home"
    _old_user_settings(home, constants={"MAX_UNVERIFIED_TASKS": 3, "MAX_COMPLETION_GATE_RETRIES": 2,
                                        "CONVERGENCE_TURN_THRESHOLD": 0.2, "READ_MAX_OUTPUT": 30000})
    result, _ = run_script(tmp_path / "work", [say("ok")], "hello", home=home)

    assert result.ok and result.final_text == "ok", result.describe()
    saved = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
    assert set(saved["constants"]) >= {"READ_MAX_OUTPUT"}
    assert not {"MAX_UNVERIFIED_TASKS", "MAX_COMPLETION_GATE_RETRIES", "CONVERGENCE_TURN_THRESHOLD"} & set(saved["constants"])
    # a leftover would be reported as an unknown setting; the only mention allowed is the "removed" notice
    assert not re.search(r"(?<!constants\.)MAX_UNVERIFIED_TASKS", result.stderr), result.stderr
