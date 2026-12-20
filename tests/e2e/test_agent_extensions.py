"""Things a user plugs into penna with files: skills, an MCP server, and sub-agents the model starts itself.

Skills and the MCP server live in the project's `.penna` folder (a trusted workdir, `--trust`); the MCP server is a
20-line stdio program written next to the test. A sub-agent shares the scripted model server with its parent, so the
script lists the replies in the order the requests arrive: parent, sub-agent (as many as it needs), parent again.
"""

from __future__ import annotations

import sys

from .agent_helpers import (
    all_text,
    project_settings,
    run_script,
    tool_texts,
    write_files,
)
from .harness import message_text, say, use

SKILL = "---\nname: greeter\ndescription: How to greet users in the house style\n---\nAlways greet with: Ahoy, matey!\n"

MCP_SERVER = '''\
import json
import sys

for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue                                    # a notification: no reply
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "demo", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "lookup", "description": "Look up a code name",
                             "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}},
                                             "required": ["key"]}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "codename for " + msg["params"]["arguments"]["key"]
                               + " is BLUE-HERON"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


def test_a_project_skill_is_listed_for_the_model_and_the_skill_tool_returns_its_instructions(tmp_path):
    work = write_files(tmp_path / "work", {".penna/skills/greeter/SKILL.md": SKILL})
    script = [use("Skill", {"name": "greeter"}), say("Ahoy, matey!")]
    result, server = run_script(work, script, "Greet me in the house style")

    assert result.ok and result.final_text == "Ahoy, matey!", result.describe()
    system = message_text(server.requests[0].messages[0])
    assert "- greeter: How to greet users in the house style" in system              # listed, body not loaded yet
    assert "Ahoy, matey" not in system
    loaded = result.events_of("skill_loaded")
    assert [(e["name"], e["source"], e["via"]) for e in loaded] == [("greeter", "project", "tool")]
    skill_result = result.tool_results("Skill")[0]
    assert not skill_result["is_error"] and "Always greet with: Ahoy, matey!" in skill_result["content"]
    assert tool_texts(server.requests[1])[-1] == skill_result["content"]


def test_a_slash_command_prompt_loads_the_skill_into_the_first_request(tmp_path):
    work = write_files(tmp_path / "work", {".penna/skills/greeter/SKILL.md": SKILL})
    result, server = run_script(work, [say("Ahoy, Bob!")], "/greeter Bob")

    assert result.ok and result.final_text == "Ahoy, Bob!", result.describe()
    assert len(server.requests) == 1
    prompt = message_text(server.requests[0].messages[-1])
    assert "Always greet with: Ahoy, matey!" in prompt and prompt.rstrip().endswith("Bob")


def test_an_mcp_server_from_the_project_settings_offers_a_tool_the_model_loads_and_calls(tmp_path):
    work = write_files(tmp_path / "work", {"mcp_demo.py": MCP_SERVER})
    project_settings(work, {"mcpServers": {"demo": {"command": sys.executable, "args": ["mcp_demo.py"]}}})
    script = [use("ToolSearch", {"query": "select:mcp__demo__lookup"}),
              use("mcp__demo__lookup", {"key": "falcon"}),
              say("The codename for falcon is BLUE-HERON.")]
    result, server = run_script(work, script, "What is the codename for falcon?", "--mode", "bypassPermissions")

    assert result.ok, result.describe()
    first, second, third = server.requests
    assert "mcp__demo__lookup" in message_text(first.messages[0]) and "mcp__demo__lookup" not in first.tool_names
    assert "mcp__demo__lookup" in second.tool_names and "mcp__demo__lookup" in third.tool_names   # loaded by ToolSearch
    called = result.tool_results("mcp__demo__lookup")[0]
    assert not called["is_error"] and called["content"] == "codename for falcon is BLUE-HERON"
    assert tool_texts(third)[-1] == called["content"]
    assert result.final_text == "The codename for falcon is BLUE-HERON."


def test_a_subagent_works_in_a_fresh_context_and_only_its_report_comes_back_to_the_parent(tmp_path):
    work = write_files(tmp_path / "work", {"secret.txt": "swordfish\n"})
    script = [
        use("Agent", {"description": "read a file", "prompt": "Read secret.txt and report its content verbatim.", "background": False}),
        use("Read", {"file_path": "secret.txt"}),                                    # the sub-agent's own tool call
        say("SUB-REPORT: secret.txt says swordfish."),                               # the sub-agent's final report
        say("The subagent found: swordfish"),                                        # the parent's answer
    ]
    result, server = run_script(work, script, "Ask a subagent what secret.txt says", "--mode", "bypassPermissions")

    assert result.ok and result.final_text == "The subagent found: swordfish", result.describe()
    assert [e["name"] for e in result.events_of("subagent_spawned")] == ["sub1"]
    finished = result.events_of("subagent_finished")[0]
    assert (finished["stop_reason"], finished["tool_calls"]) == ("end_turn", 1)
    parent_first, sub_first, sub_second, parent_last = server.requests
    assert "Ask a subagent" in all_text(parent_first) and "Ask a subagent" not in all_text(sub_first)   # fresh context
    assert message_text(sub_first.messages[-1]).endswith("Read secret.txt and report its content verbatim.")
    assert "MergeWorktree" in parent_first.tool_names and "MergeWorktree" not in sub_first.tool_names
    assert "swordfish" in tool_texts(sub_second)[-1]
    report = tool_texts(parent_last)[-1]
    assert "SUB-REPORT: secret.txt says swordfish." in report
    # the sub-agent's own steps stay out of the parent's context: one tool result (the report), no Read call, no raw file text
    assert len(tool_texts(parent_last)) == 1
    parent_calls = [c["function"]["name"] for m in parent_last.messages for c in m.get("tool_calls") or []]
    assert parent_calls == ["Agent"]
    assert tool_texts(sub_second)[-1] not in all_text(parent_last)
