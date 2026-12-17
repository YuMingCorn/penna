"""Smoke tests for the E2E harness: the real penna program, a scripted model server, real tools.

One test per way to run penna: a one-shot question (-p), a tool call that changes the workspace, and the
full-screen terminal UI. Each one fails when penna stops talking to the model correctly, so a green run
shows that the harness itself works and can find a break.
"""

from __future__ import annotations

import pytest

from .harness import ScriptedModelServer, message_text, run_penna, say, start_tui, use


def test_single_question_prints_the_answer_and_sends_exactly_one_request(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("The answer is forty-two.")]) as server:
        result = run_penna(work, server, "What is the answer to the ultimate question?")

    assert result.ok, result.describe()
    assert "The answer is forty-two." in result.text
    assert result.final_text == "The answer is forty-two."
    assert result.done is not None and result.done["stop_reason"] == "end_turn"

    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.path == "/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer e2e-key"
    assert request.body["model"] == server.model and request.body["stream"] is True
    assert [m["role"] for m in request.messages] == ["system", "user"]
    assert message_text(request.messages[-1]).endswith("What is the answer to the ultimate question?")
    assert {"Read", "Write", "Edit", "Bash"} <= set(request.tool_names)


def test_write_tool_call_creates_the_file_and_the_next_request_carries_the_tool_result(tmp_path):
    work = tmp_path / "work"
    content = "hello from the scripted model"
    script = [use("Write", {"file_path": "notes/hello.txt", "content": content}, id="call_write_1"),
              say("I wrote notes/hello.txt.")]
    with ScriptedModelServer(script) as server:
        result = run_penna(work, server, "Create notes/hello.txt", "--mode", "acceptEdits")

    assert result.ok, result.describe()
    written = work / "notes" / "hello.txt"
    assert written.is_file(), result.describe()
    assert written.read_bytes().decode("utf-8") == content
    assert result.final_text == "I wrote notes/hello.txt."

    assert len(server.requests) == 2
    first, second = server.requests
    assert [m["role"] for m in first.messages] == ["system", "user"]
    assistant = second.messages_of("assistant")[-1]
    assert assistant["tool_calls"][0]["id"] == "call_write_1"
    assert assistant["tool_calls"][0]["function"]["name"] == "Write"
    tool_message = second.messages[-1]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "call_write_1"
    assert "hello.txt" in message_text(tool_message)
    assert result.tool_results("Write")[0]["is_error"] is False


def test_the_server_fails_the_test_when_the_script_and_penna_disagree_on_the_number_of_requests(tmp_path):
    """The harness contract every scenario relies on: a script that is too short or too long is an error."""
    with pytest.raises(AssertionError, match="script ran out"):
        with ScriptedModelServer([use("Glob", {"pattern": "*"})]) as server:        # penna asks for a second reply
            result = run_penna(tmp_path / "short", server, "list the files")
    assert server.exhausted == [2] and result.returncode == 1

    with pytest.raises(AssertionError, match="never requested"):
        with ScriptedModelServer([say("one"), say("two")]) as server:                # penna stops after the first
            run_penna(tmp_path / "long", server, "hello")


@pytest.mark.terminal
def test_full_screen_ui_sends_a_typed_line_to_the_model_and_shows_the_reply(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("The scripted reply is rainbow.")]) as server:
        with start_tui(work, server) as term:
            term.send("hello model")
            term.wait_for("> hello model", 10)
            term.send("\r")
            term.wait_for("The scripted reply is rainbow.", 30)

            assert len(server.requests) == 1
            assert message_text(server.requests[0].messages[-1]).endswith("hello model")
            assert any("hello model" in line for line in term.screen_lines())
