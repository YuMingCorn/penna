"""Basic guards for the full-screen terminal UI: the real penna in a real pseudo terminal, a scripted model server.

Each test is one thing a user does on the first day: ask a question, stop a long answer with Esc, answer a permission
question, open /help. They read the screen the way a user does (rows of text, the history counter) and the requests
the model server recorded, so they fail when that behavior breaks and not when the internals change.
"""

from __future__ import annotations

import time

import pytest

from .harness import message_text, say, use
from .tui_support import (
    TuiModelServer,
    ask,
    history_tally,
    locate,
    open_tui,
    run_command,
    submit,
    wait_answered,
)

pytestmark = pytest.mark.terminal


def test_a_prompt_reaches_the_model_and_the_reply_and_history_count_show_on_screen(tmp_path):
    with TuiModelServer([say("The scripted reply is rainbow.")]) as server:
        with open_tui(tmp_path / "work", server) as term:
            assert history_tally(term) == "0/0 history"

            ask(term, "hello model")

            assert locate(term, "The scripted reply is rainbow.") is not None, term.dump()
            user_texts = [message_text(m) for m in server.requests[0].messages_of("user")]
            assert len(user_texts) == 1 and user_texts[0].endswith("hello model")
            assert history_tally(term) == "1/1 history", term.dump()      # the prompt joined the ↑ history


def test_esc_stops_a_streaming_reply_and_the_next_prompt_still_works(tmp_path):
    script = [say("Streaming begins here and keeps going for a while longer than a blink."),
              say("Second answer after the interrupt.")]
    with TuiModelServer(script, hold=(1,), pause=0.02) as server:       # request 1 never finishes by itself
        with open_tui(tmp_path / "work", server) as term:
            submit(term, "tell me a long story")
            term.wait_for("Streaming begins here", 30)
            term.wait_for("回覆中", 10)                                   # the activity line: the reply is streaming

            started = time.monotonic()
            term.send("\x1b")
            term.wait_until(lambda: any(row.startswith("· 已中斷") for row in term.screen_lines()), 10,
                            "the interrupt line")
            assert time.monotonic() - started < 5
            assert not any("回覆中" in row for row in term.screen_lines()), term.dump()   # nothing is running any more

            ask(term, "ok, say something else")
            assert locate(term, "Second answer after the interrupt.") is not None, term.dump()
            assert message_text(server.requests[1].messages_of("user")[-1]) == "ok, say something else"


def test_a_write_asks_for_permission_in_default_mode_and_both_answers_work(tmp_path):
    work = tmp_path / "work"
    script = [use("Write", {"file_path": "notes/a.txt", "content": "alpha"}, id="w1"), say("Wrote a."),
              use("Write", {"file_path": "notes/b.txt", "content": "beta"}, id="w2"), say("Left b alone.")]
    with TuiModelServer(script) as server:
        with open_tui(work, server) as term:
            submit(term, "make a")
            term.wait_for("允許？", 30)
            assert not (work / "notes" / "a.txt").exists()                 # nothing is written before the answer
            time.sleep(0.8)                                                # the choice list ignores keys for 0.5 s
            term.send("y")
            wait_answered(term, "make a")
            assert (work / "notes" / "a.txt").read_text(encoding="utf-8") == "alpha"
            assert locate(term, "Wrote a.") is not None, term.dump()

            submit(term, "make b")
            term.wait_for("允許？", 30)
            time.sleep(0.8)
            term.send("n")
            wait_answered(term, "make b")
            assert not (work / "notes" / "b.txt").exists()
            assert locate(term, "Left b alone.") is not None, term.dump()
            denial = server.requests[3].messages[-1]                       # what the model was told about the refusal
            assert denial["role"] == "tool" and denial["tool_call_id"] == "w2"
            assert message_text(denial) != "" and "beta" not in message_text(denial)


def test_help_lists_the_slash_commands(tmp_path):
    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server) as term:
            run_command(term, "/help", "輸入框空白時離開", echo=False)      # the last line of the help text
            screens = [term.screen_text()]
            for _ in range(3):
                term.send("\x1b[5~")                                       # PageUp so commands above the fold are visible
                time.sleep(0.15)
                screens.append(term.screen_text())
            combined = "\n".join(screens)
            for command in ("/clear", "/compact", "/theme", "/mode"):
                assert command in combined, f"{command} is missing from /help\n{term.dump()}"
            assert "Esc" in combined and "Ctrl-D" in combined


def test_bare_model_opens_the_keyboard_panel_probes_in_place_and_esc_closes_it(tmp_path):
    with TuiModelServer([]) as server:                                     # no chat request: the panel only probes
        with open_tui(tmp_path / "work", server) as term:
            submit(term, "/model", echo=False)
            term.wait_for("[寫入範圍:", 15)                                # scope selector lives in the toolbar row
            assert locate(term, "Models 模型") is not None, term.dump()
            assert locate(term, "[全部探測]") is not None, term.dump()
            assert locate(term, "[ + 新增模型… ]") is not None, term.dump()
            assert locate(term, "角色分流") is not None, term.dump()
            strip = "[編輯] [探測] [刪除]"
            term.wait_for(strip, 15)                                       # body opens focused on the first node row
            term.wait_stable(0.2)
            probes_before = len(server.probes)
            term.send("\x1b[C\r")                                          # Right focuses [探測], Enter probes in place
            term.wait_until(lambda: len(server.probes) > probes_before, 20,
                            "a fresh /v1/models probe request")
            term.wait_until(lambda: any("OK (" in row for row in term.screen_lines()), 20,
                            "the probe result in the node row")
            assert locate(term, strip) is not None, term.dump()            # the panel stayed open while probing
            term.send("\x1b")
            term.wait_until(lambda: locate(term, strip) is None and locate(term, "[寫入範圍:") is None, 10,
                            "the panel to close")
