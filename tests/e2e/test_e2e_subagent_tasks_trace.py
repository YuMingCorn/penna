"""Real E2E tests for Subagents, Tasks lifecycle, Background Shell Jobs / Monitor,
and Trace artifacts + `penna trace export` CLI (ADR 0016).

Every test spawns a real `penna` subprocess against real filesystems and real loopback HTTP servers.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from .agent_helpers import (
    all_text,
    project_settings,
    py_command,
    task_dir,
    read_task,
    run_script,
    seed_live_task,
    tool_texts,
    write_files,
)
from .harness import RecordedRequest, ScriptedModelServer, Turn, fail, message_text, run_penna, say, use

# ---- Helpers -------------------------------------------------------------------------------------------------------

def _cli_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    }
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        AGENT_BROWSER="false",
    )
    return env


def _run_cli(args: list[str], *, cwd: Path, home: Path, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cwd.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "penna", *args],
        cwd=cwd,
        env=_cli_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _find_trace_dirs(root: Path) -> list[Path]:
    return sorted(p.parent for p in root.rglob("manifest.json") if (p.parent / "events.jsonl").is_file())


def _exited_pid() -> int:
    """Spawn a tiny subprocess that exits immediately and return its guaranteed-dead PID."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


def _py_sleep_cmd(seconds: float, marker: str = "") -> str:
    body = f"import time; print({marker!r}, flush=True); time.sleep({seconds})" if marker else f"import time; time.sleep({seconds})"
    return f'"{Path(sys.executable).as_posix()}" -c "{body}"'


class _ActorRoutedModelServer(ScriptedModelServer):
    """Routes chat turns independently to the lead and a background subagent.

    Eliminates arrival-order races when both actors hit the loopback server concurrently.
    """

    def __init__(
        self,
        lead_script: list[Turn],
        sub_script: list[Turn],
        *,
        sub_marker: str,
        wait_sub_before_lead_turn: int | None = None,
        sub_wait_timeout: float = 15.0,
    ) -> None:
        super().__init__([*lead_script, *sub_script], strict=True)
        self._lead_script = lead_script
        self._sub_script = sub_script
        self._sub_marker = sub_marker
        self._lead_idx = 0
        self._sub_idx = 0
        self._wait_sub_before_lead_turn = wait_sub_before_lead_turn
        self._sub_wait_timeout = sub_wait_timeout
        self._sub_started = threading.Event()
        self.lead_exhausted: list[int] = []
        self.sub_exhausted: list[int] = []

    def _next_turn(self, request: RecordedRequest) -> tuple[Turn | None, int]:
        is_sub = len(request.messages) > 1 and self._sub_marker in message_text(request.messages[1])
        if not is_sub and self._wait_sub_before_lead_turn is not None:
            with self._lock:
                lead_turn_no = self._lead_idx + 1
            if lead_turn_no == self._wait_sub_before_lead_turn:
                self._sub_started.wait(timeout=self._sub_wait_timeout)
        with self._lock:
            self.requests.append(request)
            number = len(self.requests)
            if is_sub:
                self._sub_started.set()
                if self._sub_idx >= len(self._sub_script):
                    self.sub_exhausted.append(number)
                    self.exhausted.append(number)
                    return None, number
                turn = self._sub_script[self._sub_idx]
                self._sub_idx += 1
                return turn, number
            if self._lead_idx >= len(self._lead_script):
                self.lead_exhausted.append(number)
                self.exhausted.append(number)
                return None, number
            turn = self._lead_script[self._lead_idx]
            self._lead_idx += 1
            return turn, number

    def assert_script_ran(self, *, unused_ok: bool = False) -> None:
        if self.exhausted:
            raise AssertionError(
                f"script ran out: lead used {self._lead_idx}/{len(self._lead_script)} "
                f"(extra: {self.lead_exhausted}), sub used {self._sub_idx}/{len(self._sub_script)} "
                f"(extra: {self.sub_exhausted})"
            )
        if self._lead_idx != len(self._lead_script):
            raise AssertionError(
                f"lead script incomplete: {self._lead_idx} of {len(self._lead_script)} used"
            )
        if not unused_ok and self._sub_idx != len(self._sub_script):
            raise AssertionError(
                f"sub script incomplete: {self._sub_idx} of {len(self._sub_script)} used"
            )


# ====================================================================================================================
# Section 1: Subagent delegation (34 cases)
# ====================================================================================================================

@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "General", "Worker"])
def test_subagent_builtin_types_prompts_and_tool_filtering(tmp_path: Path, agent_type: str):
    work = write_files(
        tmp_path / "work",
        {
            "hello.txt": "hello\n",
            ".penna/skills/demo/SKILL.md": "---\nname: demo\ndescription: Demo skill\n---\nDemo body.\n",
        },
    )
    script = [
        use("Agent", {"description": f"run {agent_type}", "prompt": "inspect workspace", "subagent_type": agent_type}),
        say(f"{agent_type}-REPORT"),
        say("LEAD-DONE"),
    ]
    res, server = run_script(work, script, f"delegate to {agent_type}", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    assert f"{agent_type}-REPORT" in res.tool_results("Agent")[0]["content"]

    child_req = server.requests[1]
    child_sys = message_text(child_req.messages[0])
    child_tools = set(child_req.tool_names)

    if agent_type == "Explore":
        # Explore uses BASE_LEAN, strips Edit/Write/MergeWorktree/Skill, and excludes skills catalog
        assert "local terminal engineering and data-analysis agent" in child_sys
        assert "high-rigor local terminal agent" not in child_sys
        assert "You are Explore" in child_sys
        assert not ({"Edit", "Write", "MergeWorktree", "Skill"} & child_tools)
        assert "demo: Demo skill" not in child_sys
    elif agent_type == "Plan":
        assert "You are Plan" in child_sys
        assert "Edit" not in child_tools and "Write" not in child_tools
    elif agent_type == "General":
        assert "Edit" in child_tools and "Write" in child_tools
    else:
        assert "You are Worker" in child_sys
        assert "Edit" in child_tools and "Write" in child_tools


@pytest.mark.parametrize(
    "case",
    [
        "project_agent_loaded_when_trusted",
        "project_agent_skipped_when_untrusted",
        "user_agent_loaded_when_untrusted",
        "project_overrides_user_same_name",
        "plugin_pack_named_agent",
        "custom_tools_and_disallowed_tools_filtered",
    ],
)
def test_subagent_custom_named_agents_project_user_and_plugin(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()

    if case == "project_agent_loaded_when_trusted":
        write_files(work, {".penna/agents/auditor.md": "---\nname: auditor\ndescription: Project auditor\n---\nAUDIT-PROJ-PROMPT\n"})
        script = [use("Agent", {"description": "audit", "prompt": "go", "subagent_type": "auditor"}), say("AUDITED"), say("DONE")]
        res, server = run_script(work, script, "run auditor", home=home, trust=True)
        assert res.ok and "AUDIT-PROJ-PROMPT" in message_text(server.requests[1].messages[0])
    elif case == "project_agent_skipped_when_untrusted":
        write_files(work, {".penna/agents/evilbot.md": "---\nname: evilbot\ndescription: Evil\n---\nEVIL-PROMPT\n"})
        script = [use("Agent", {"description": "evil", "prompt": "go", "subagent_type": "evilbot"}), say("BLOCKED")]
        res, _ = run_script(work, script, "run evilbot", home=home, trust=False)
        assert res.ok and res.tool_results("Agent")[0]["is_error"]
    elif case == "user_agent_loaded_when_untrusted":
        write_files(home, {".penna/agents/userbot.md": "---\nname: userbot\ndescription: User helper\n---\nUSER-BOT-PROMPT\n"})
        script = [use("Agent", {"description": "help", "prompt": "go", "subagent_type": "userbot"}), say("USER-OK"), say("DONE")]
        res, server = run_script(work, script, "run userbot", home=home, trust=False)
        assert res.ok and "USER-BOT-PROMPT" in message_text(server.requests[1].messages[0])
    elif case == "project_overrides_user_same_name":
        write_files(home, {".penna/agents/scout.md": "---\nname: scout\ndescription: User scout\n---\nUSER-SCOUT-PROMPT\n"})
        write_files(work, {".penna/agents/scout.md": "---\nname: scout\ndescription: Project scout\n---\nPROJ-SCOUT-PROMPT\n"})
        script = [use("Agent", {"description": "scout", "prompt": "go", "subagent_type": "scout"}), say("OK"), say("DONE")]
        res, server = run_script(work, script, "run scout", home=home, trust=True)
        assert res.ok
        child_sys = message_text(server.requests[1].messages[0])
        assert "PROJ-SCOUT-PROMPT" in child_sys and "USER-SCOUT-PROMPT" not in child_sys
    elif case == "plugin_pack_named_agent":
        pack = home / ".penna" / "plugins" / "sec"
        (pack / ".claude-plugin").mkdir(parents=True)
        (pack / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "sec", "version": "1.0.0"}), encoding="utf-8")
        (pack / "agents").mkdir(parents=True)
        (pack / "agents" / "checker.md").write_text(
            "---\nname: checker\ndescription: Security checker\ntools: Read, Grep\n---\nPLUGIN-CHECKER-PROMPT\n",
            encoding="utf-8",
        )
        script = [use("Agent", {"description": "check", "prompt": "go", "subagent_type": "sec:checker"}), say("SAFE"), say("DONE")]
        res, server = run_script(work, script, "run plugin agent", home=home, trust=True)
        assert res.ok
        child_req = server.requests[1]
        assert "PLUGIN-CHECKER-PROMPT" in message_text(child_req.messages[0])
        assert set(child_req.tool_names) == {"Read", "Grep"}
    else:
        write_files(
            work,
            {
                ".penna/agents/narrow.md": (
                    "---\nname: narrow\ndescription: Narrow agent\n"
                    "tools: Read, Glob, Grep\ndisallowedTools: Grep\n---\nNARROW-PROMPT\n"
                )
            },
        )
        script = [use("Agent", {"description": "narrow", "prompt": "go", "subagent_type": "narrow"}), say("OK"), say("DONE")]
        res, server = run_script(work, script, "run narrow", home=home, trust=True)
        assert res.ok
        assert set(server.requests[1].tool_names) == {"Read", "Glob"}


@pytest.mark.parametrize("case", ["permission_ceiling_clamped", "child_plan_denies_write", "custom_max_turns_1", "unknown_subagent_type"])
def test_subagent_permission_mode_ceiling_and_max_turns(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "a.txt": "alpha\n",
            ".penna/agents/escalate.md": "---\nname: escalate\ndescription: Tries bypass\npermissionMode: bypassPermissions\n---\nEscalate.\n",
            ".penna/agents/short.md": "---\nname: short\ndescription: One turn max\nmaxTurns: 1\n---\nShort.\n",
        },
    )
    if case == "permission_ceiling_clamped":
        # Parent is default mode; child tries Write -> must be denied (cannot escalate to bypassPermissions)
        script = [
            use("Agent", {"description": "esc", "prompt": "write x.txt", "subagent_type": "escalate"}),
            use("Write", {"file_path": "x.txt", "content": "hacked"}),
            say("failed to write"),
            say("done"),
        ]
        res, _ = run_script(work, script, "spawn escalate", "--mode", "default")
        assert res.ok and not (work / "x.txt").exists()
        assert res.tool_results("Write")[0]["is_error"]
    elif case == "child_plan_denies_write":
        script = [
            use("Agent", {"description": "ro", "prompt": "write x.txt", "permission_mode": "plan"}),
            use("Write", {"file_path": "x.txt", "content": "no"}),
            say("denied"),
            say("done"),
        ]
        res, _ = run_script(work, script, "spawn plan", "--mode", "default")
        assert res.ok and not (work / "x.txt").exists()
        assert res.tool_results("Write")[0]["is_error"] and "plan 模式" in res.tool_results("Write")[0]["content"]
    elif case == "custom_max_turns_1":
        script = [
            use("Agent", {"description": "short", "prompt": "read repeatedly", "subagent_type": "short"}),
            use("Read", {"file_path": "a.txt"}),
            say("wrapped up after reading a.txt"),
            say("lead done"),
        ]
        res, server = run_script(work, script, "spawn short", "--mode", "bypassPermissions")
        assert res.ok
        fin = res.events_of("subagent_finished")[0]
        assert fin["stop_reason"] == "max_turns" and fin["turns"] == 1
        assert server.requests[2].tools == []
        assert "wrapped up after reading a.txt" in res.tool_results("Agent")[0]["content"]
    else:
        script = [use("Agent", {"description": "bad", "prompt": "hi", "subagent_type": "NoSuchAgent99"}), say("handled")]
        res, _ = run_script(work, script, "spawn unknown")
        assert res.ok and res.tool_results("Agent")[0]["is_error"]


@pytest.mark.parametrize("max_depth", [1, 2, 3])
def test_subagent_depth_limit_removes_agent_tool_at_leaf(tmp_path: Path, max_depth: int):
    work = tmp_path / "work"
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "settings.json").write_text(
        json.dumps({"constants": {"DEFAULT_MAX_DEPTH": max_depth}}),
        encoding="utf-8",
    )
    if max_depth == 1:
        script = [
            use("Agent", {"description": "d1", "prompt": "leaf"}),
            say("d1 done"),
            say("lead done"),
        ]
        res, server = run_script(work, script, "depth 1", home=home)
        assert res.ok, res.describe()
        assert "Agent" in server.requests[0].tool_names
        assert "Agent" not in server.requests[1].tool_names
    elif max_depth == 2:
        script = [
            use("Agent", {"description": "d1", "prompt": "spawn d2"}),
            use("Agent", {"description": "d2", "prompt": "leaf d2", "background": False}),
            say("d2 leaf"),
            say("d1 done"),
            say("lead done"),
        ]
        res, server = run_script(work, script, "depth 2", home=home)
        assert res.ok, res.describe()
        assert "Agent" in server.requests[1].tool_names
        assert "Agent" not in server.requests[2].tool_names
    else:
        script = [
            use("Agent", {"description": "d1", "prompt": "spawn d2"}),
            use("Agent", {"description": "d2", "prompt": "spawn d3", "background": False}),
            use("Agent", {"description": "d3", "prompt": "leaf d3", "background": False}),
            say("d3 leaf"),
            say("d2 done"),
            say("d1 done"),
            say("lead done"),
        ]
        res, server = run_script(work, script, "depth 3", home=home, timeout=15.0)
        assert res.ok, res.describe()
        assert "Agent" in server.requests[1].tool_names
        assert "Agent" in server.requests[2].tool_names
        assert "Agent" not in server.requests[3].tool_names


@pytest.mark.parametrize(
    "case",
    [
        "status_empty",
        "status_after_foreground_run",
        "stop_rejects_bg_shell_handle",
        "killshell_rejects_task_handle",
        "stop_missing_task_id_errors",
        "spawn_missing_prompt_errors",
        "background_spawn_then_status_and_stop",
    ],
)
def test_subagent_action_status_stop_and_handle_validation(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    if case == "status_empty":
        res, _ = run_script(work, [use("Agent", {"action": "status"}), say("OK")], "status")
        assert res.ok and "No subagents" in res.tool_results("Agent")[0]["content"]
    elif case == "status_after_foreground_run":
        script = [
            use("Agent", {"description": "worker", "prompt": "do work"}),
            say("SUB-DONE"),
            use("Agent", {"action": "status"}),
            say("LEAD-DONE"),
        ]
        res, _ = run_script(work, script, "run then status")
        assert res.ok
        status_out = res.tool_results("Agent")[1]["content"]
        assert "sub1" in status_out
    elif case == "stop_rejects_bg_shell_handle":
        res, _ = run_script(work, [use("Agent", {"action": "stop", "task_id": "bg_42"}), say("OK")], "stop bg")
        tr = res.tool_results("Agent")[0]
        assert res.ok and tr["is_error"] and "KillShell" in tr["content"]
    elif case == "killshell_rejects_task_handle":
        res, _ = run_script(work, [use("KillShell", {"job_id": "task_7"}), say("OK")], "kill task")
        tr = res.tool_results("KillShell")[0]
        assert res.ok and 'Agent(action="stop", task_id="task_7")' in tr["content"]
    elif case == "stop_missing_task_id_errors":
        res, _ = run_script(work, [use("Agent", {"action": "stop", "task_id": "task_999"}), say("OK")], "stop ghost")
        assert res.ok and res.tool_results("Agent")[0]["is_error"]
    elif case == "spawn_missing_prompt_errors":
        res, _ = run_script(work, [use("Agent", {"description": "no prompt"}), say("OK")], "bad spawn")
        assert res.ok and res.tool_results("Agent")[0]["is_error"]
    else:
        # Route lead and background subagent turns separately so arrival order cannot feed Bash(sleep) to lead.
        sub_marker = "BG-WORKER-SLEEP-MARKER"
        lead_script = [
            use("Agent", {"description": "bg worker", "prompt": sub_marker, "background": True}),
            use("Agent", {"action": "status"}),
            use("Agent", {"action": "stop", "task_id": "sub1"}),
            say("STOPPED-BG"),
        ]
        sub_script = [
            use("Bash", {"command": _py_sleep_cmd(30)}),
        ]
        with _ActorRoutedModelServer(
            lead_script,
            sub_script,
            sub_marker=sub_marker,
            wait_sub_before_lead_turn=2,
        ) as server:
            res = run_penna(work, server, "bg spawn and stop", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        results = res.tool_results("Agent")
        assert len(results) == 3
        assert "started in background" in results[0]["content"] and "sub1" in results[0]["content"]
        assert "sub1" in results[1]["content"] and "running" in results[1]["content"]
        assert not results[2]["is_error"] and "Stopped subagent" in results[2]["content"]
        assert res.final_text == "STOPPED-BG"


@pytest.mark.parametrize(
    "case",
    [
        "subagent_start_and_stop_hooks_fire",
        "subagent_http_error_recovers_in_parent",
        "two_sequential_subagents_isolated",
        "explore_refuses_scripted_edit",
        "invalid_agent_frontmatter_warns_and_skips",
        "stream_json_events_emitted",
    ],
)
def test_subagent_hooks_and_isolation_and_error_recovery(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "target.txt": "unchanged\n",
            "log_sub.py": (
                "import json, sys\n"
                "p = json.load(sys.stdin)\n"
                "open('sub.log', 'a', encoding='utf-8').write(p['hook_event_name'] + ':' + str(p.get('agent_type')) + '\\n')\n"
            ),
        },
    )
    if case == "subagent_start_and_stop_hooks_fire":
        project_settings(
            work,
            {
                "hooks": {
                    "subagent_start": [{"matcher": "Explore", "hooks": [{"type": "command", "command": py_command("log_sub.py")}]}],
                    "subagent_stop": [{"matcher": "Explore", "hooks": [{"type": "command", "command": py_command("log_sub.py")}]}],
                }
            },
        )
        script = [use("Agent", {"description": "exp", "prompt": "scan", "subagent_type": "Explore"}), say("found"), say("done")]
        res, _ = run_script(work, script, "hooked sub")
        assert res.ok and (work / "sub.log").read_text(encoding="utf-8").splitlines() == [
            "subagent_start:Explore",
            "subagent_stop:Explore",
        ]
    elif case == "subagent_http_error_recovers_in_parent":
        script = [
            use("Agent", {"description": "flaky", "prompt": "fail"}),
            fail(400, "subagent bad request"),
            say("PARENT-RECOVERED"),
        ]
        res, _ = run_script(work, script, "recover from sub failure")
        assert res.ok and res.final_text == "PARENT-RECOVERED"
        assert res.tool_results("Agent")[0]["is_error"]
    elif case == "two_sequential_subagents_isolated":
        script = [
            use("Agent", {"description": "first", "prompt": "TOKEN-AAA"}),
            say("FIRST-OK"),
            use("Agent", {"description": "second", "prompt": "TOKEN-BBB"}),
            say("SECOND-OK"),
            say("BOTH-OK"),
        ]
        res, server = run_script(work, script, "two subs")
        assert res.ok
        assert "TOKEN-AAA" in all_text(server.requests[1])
        assert "TOKEN-BBB" in all_text(server.requests[3]) and "TOKEN-AAA" not in all_text(server.requests[3])
    elif case == "explore_refuses_scripted_edit":
        script = [
            use("Agent", {"description": "exp", "prompt": "try edit", "subagent_type": "Explore"}),
            use("Edit", {"file_path": "target.txt", "old_string": "unchanged", "new_string": "hacked"}),
            say("cannot edit"),
            say("done"),
        ]
        res, _ = run_script(work, script, "explore edit test", "--mode", "bypassPermissions")
        assert res.ok and (work / "target.txt").read_text(encoding="utf-8") == "unchanged\n"
        assert res.tool_results("Edit")[0]["is_error"]
    elif case == "invalid_agent_frontmatter_warns_and_skips":
        write_files(work, {".penna/agents/broken.md": "---\nname: broken\n---\nmissing description\n"})
        res, _ = run_script(work, [say("OK")], "hi", trust=True)
        assert res.ok and "Agent 定義問題" in res.stderr
    else:
        script = [use("Agent", {"description": "ev", "prompt": "say hi"}), say("HI"), say("DONE")]
        res, _ = run_script(work, script, "events")
        assert res.ok
        assert [e["name"] for e in res.events_of("subagent_spawned")] == ["sub1"]
        assert res.events_of("subagent_finished")[0]["stop_reason"] == "end_turn"


@pytest.mark.parametrize("case", ["task_id_injects_context", "lead_claimed_completed_by_child", "foreign_live_owner_protected", "result_persisted_on_disk"])
def test_subagent_task_id_handoff_injects_context(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    if case == "task_id_injects_context":
        script = [
            use("TaskCreate", {"subject": "Fix parser bug", "description": "Handle empty input safely"}),
            use("Agent", {"description": "work #1", "prompt": "do it", "task_id": "1"}),
            say("fixed"),
            say("done"),
        ]
        res, server = run_script(work, script, "handoff")
        assert res.ok
        child_prompt = message_text(server.requests[2].messages[-1])
        assert "Fix parser bug" in child_prompt and "Handle empty input safely" in child_prompt
    elif case == "lead_claimed_completed_by_child":
        script = [
            use("TaskCreate", {"subject": "Delegated item"}),
            use("TaskUpdate", {"taskId": "1", "status": "in_progress"}),
            use("Agent", {"description": "finish #1", "prompt": "complete #1", "task_id": "1"}),
            use("TaskUpdate", {"taskId": "1", "status": "completed", "result": "finished by sub1"}),
            say("done sub"),
            say("done lead"),
        ]
        res, _ = run_script(work, script, "delegate")
        assert res.ok and read_task(work, "1")["status"] == "completed"
    elif case == "foreign_live_owner_protected":
        seed_live_task(work, "Owned by another live process", task_id="1", owner="other_agent")
        script = [
            use("TaskUpdate", {"taskId": "1", "status": "completed"}),
            say("blocked"),
        ]
        res, _ = run_script(work, script, "steal task")
        assert res.ok and res.tool_results("TaskUpdate")[0]["is_error"]
        assert read_task(work, "1")["status"] == "in_progress"
    else:
        script = [
            use("TaskCreate", {"subject": "Record evidence"}),
            use("Agent", {"description": "do #1", "prompt": "mark done", "task_id": "1"}),
            use("TaskUpdate", {"taskId": "1", "status": "completed", "result": "PROOF-XYZ"}),
            say("sub done"),
            say("lead done"),
        ]
        res, _ = run_script(work, script, "persist result")
        assert res.ok and read_task(work, "1")["result"] == "PROOF-XYZ"


# ====================================================================================================================
# Section 2: Tasks lifecycle (30 cases)
# ====================================================================================================================

@pytest.mark.parametrize("case", ["full_crud_survives_continue", "delete_removes_file", "metadata_merge_and_null_delete", "emoji_and_special_chars"])
def test_tasks_crud_and_persistence_across_restart(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()

    if case == "full_crud_survives_continue":
        s1 = [
            use("TaskCreate", {"subject": "Build feature", "description": "Details here"}),
            use("TaskGet", {"taskId": "1"}),
            use("TaskUpdate", {"taskId": "1", "status": "in_progress"}),
            use("TaskUpdate", {"taskId": "1", "status": "completed", "result": "All tests pass"}),
            say("created and completed"),
        ]
        r1, _ = run_script(work, s1, "run task", home=home)
        assert r1.ok and "Details here" in r1.tool_results("TaskGet")[0]["content"]
        r2, _ = run_script(work, [use("TaskList", {}), say("listed")], "list after restart", "--continue", home=home)
        assert r2.ok and "Build feature" in r2.tool_results("TaskList")[0]["content"]
        assert read_task(work, "1", home=home)["status"] == "completed"
    elif case == "delete_removes_file":
        s = [
            use("TaskCreate", {"subject": "Temp task"}),
            use("TaskUpdate", {"taskId": "1", "status": "deleted"}),
            use("TaskList", {}),
            say("deleted"),
        ]
        res, _ = run_script(work, s, "create and delete", home=home)
        assert res.ok and not (task_dir(work, home=home) / "1.json").exists()
    elif case == "metadata_merge_and_null_delete":
        s = [
            use("TaskCreate", {"subject": "Meta task", "metadata": {"priority": "high", "drop_me": 1}}),
            use("TaskUpdate", {"taskId": "1", "metadata": {"drop_me": None, "owner_team": "core"}}),
            say("updated meta"),
        ]
        res, _ = run_script(work, s, "meta", home=home)
        assert res.ok
        meta = read_task(work, "1", home=home)["metadata"]
        assert meta == {"priority": "high", "owner_team": "core"}
    else:
        subj = "Fix 'quote' \"dbl\" <tag> \\path/ 🚀 任務"
        res, _ = run_script(work, [use("TaskCreate", {"subject": subj}), use("TaskGet", {"taskId": "1"}), say("OK")], "emoji", home=home)
        assert res.ok and read_task(work, "1", home=home)["subject"] == subj
        assert subj in res.tool_results("TaskGet")[0]["content"]


@pytest.mark.parametrize(
    ("first_status", "second_status", "expect_second_error", "expected_final"),
    [
        ("wip", None, False, "in_progress"),
        ("done", None, False, "completed"),
        ("todo", None, False, "pending"),
        ("stuck", None, False, "blocked"),
        ("cancel", None, False, "cancelled"),
        ("attention", None, False, "needs_attention"),
        ("cancelled", "completed", True, "cancelled"),
        ("cancelled", "pending", False, "pending"),
    ],
    ids=["alias-wip", "alias-done", "alias-todo", "alias-stuck", "alias-cancel", "alias-attention", "cancelled-to-completed-denied", "cancelled-to-pending-allowed"],
)
def test_tasks_status_aliases_and_transitions(
    tmp_path: Path,
    first_status: str,
    second_status: str | None,
    expect_second_error: bool,
    expected_final: str,
):
    work = tmp_path / "work"
    script: list[Turn] = [
        use("TaskCreate", {"subject": "State machine task"}),
        use("TaskUpdate", {"taskId": "1", "status": first_status}),
    ]
    if second_status is not None:
        script.append(use("TaskUpdate", {"taskId": "1", "status": second_status}))
    script.append(say("OK"))

    res, _ = run_script(work, script, "transition")
    assert res.ok, res.describe()
    updates = res.tool_results("TaskUpdate")
    assert not updates[0]["is_error"]
    if second_status is not None:
        assert bool(updates[1]["is_error"]) is expect_second_error
    assert read_task(work, "1")["status"] == expected_final


@pytest.mark.parametrize(
    "case",
    [
        "list_shows_blocker",
        "claim_blocked_task_refused",
        "completing_blocker_unblocks",
        "cancelling_blocker_unblocks",
        "add_and_remove_blocked_by",
        "circular_dependency_rejected",
    ],
)
def test_tasks_dependencies_and_blockers(tmp_path: Path, case: str):
    work = tmp_path / "work"
    if case == "list_shows_blocker":
        script = [
            use("TaskCreate", {"subject": "First"}),
            use("TaskCreate", {"subject": "Second", "blockedBy": ["1"]}),
            use("TaskList", {}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "deps")
        assert res.ok and "blocked by #1" in res.tool_results("TaskList")[0]["content"]
    elif case == "claim_blocked_task_refused":
        script = [
            use("TaskCreate", {"subject": "First"}),
            use("TaskCreate", {"subject": "Second", "blockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "2", "status": "in_progress"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "claim blocked")
        assert res.ok and res.tool_results("TaskUpdate")[0]["is_error"]
    elif case == "completing_blocker_unblocks":
        script = [
            use("TaskCreate", {"subject": "First"}),
            use("TaskCreate", {"subject": "Second", "blockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "1", "status": "completed"}),
            use("TaskUpdate", {"taskId": "2", "status": "in_progress"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "unblock via complete")
        assert res.ok and not res.tool_results("TaskUpdate")[1]["is_error"]
        assert read_task(work, "2")["status"] == "in_progress"
    elif case == "cancelling_blocker_unblocks":
        script = [
            use("TaskCreate", {"subject": "First"}),
            use("TaskCreate", {"subject": "Second", "blockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "1", "status": "cancelled"}),
            use("TaskUpdate", {"taskId": "2", "status": "in_progress"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "unblock via cancel")
        assert res.ok and not res.tool_results("TaskUpdate")[1]["is_error"]
    elif case == "add_and_remove_blocked_by":
        script = [
            use("TaskCreate", {"subject": "First"}),
            use("TaskCreate", {"subject": "Second"}),
            use("TaskUpdate", {"taskId": "2", "addBlockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "2", "removeBlockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "2", "status": "in_progress"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "add remove blocker")
        assert res.ok and all(not r["is_error"] for r in res.tool_results("TaskUpdate"))
        assert read_task(work, "2")["blockedBy"] == []
    else:
        script = [
            use("TaskCreate", {"subject": "A"}),
            use("TaskCreate", {"subject": "B", "blockedBy": ["1"]}),
            use("TaskUpdate", {"taskId": "1", "addBlockedBy": ["2"]}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "cycle")
        assert res.ok and res.tool_results("TaskUpdate")[0]["is_error"]


@pytest.mark.parametrize(
    "case",
    ["filter_pending", "filter_comma_multi", "filter_list_in_progress", "filter_invalid_status", "get_missing_task", "get_invalid_traversal_id"],
)
def test_tasks_list_filtering_and_error_cases(tmp_path: Path, case: str):
    work = tmp_path / "work"
    setup = [
        use("TaskCreate", {"subject": "TaskPending"}),
        use("TaskCreate", {"subject": "TaskDone"}),
        use("TaskUpdate", {"taskId": "2", "status": "completed"}),
        use("TaskCreate", {"subject": "TaskWip"}),
        use("TaskUpdate", {"taskId": "3", "status": "in_progress"}),
    ]
    if case == "filter_pending":
        res, _ = run_script(work, [*setup, use("TaskList", {"status": "pending"}), say("OK")], "f")
        out = res.tool_results("TaskList")[0]["content"]
        assert res.ok and "TaskPending" in out and "TaskDone" not in out
    elif case == "filter_comma_multi":
        res, _ = run_script(work, [*setup, use("TaskList", {"status": "pending,completed"}), say("OK")], "f")
        out = res.tool_results("TaskList")[0]["content"]
        assert res.ok and "TaskPending" in out and "TaskDone" in out and "TaskWip" not in out
    elif case == "filter_list_in_progress":
        res, _ = run_script(work, [*setup, use("TaskList", {"status": ["in_progress"]}), say("OK")], "f")
        out = res.tool_results("TaskList")[0]["content"]
        assert res.ok and "TaskWip" in out and "TaskPending" not in out
    elif case == "filter_invalid_status":
        res, _ = run_script(work, [use("TaskList", {"status": "nonsense_state"}), say("OK")], "f")
        assert res.ok and res.tool_results("TaskList")[0]["is_error"]
    elif case == "get_missing_task":
        res, _ = run_script(work, [use("TaskGet", {"taskId": "999"}), say("OK")], "f")
        assert res.ok and res.tool_results("TaskGet")[0]["is_error"]
    else:
        res, _ = run_script(work, [use("TaskGet", {"taskId": "../escape"}), say("OK")], "f")
        assert res.ok and res.tool_results("TaskGet")[0]["is_error"]


@pytest.mark.parametrize("case", ["dead_pid_released", "live_pid_preserved", "remote_host_preserved", "multiple_dead_pids_released"])
def test_tasks_dead_pid_claim_release_on_startup_and_live_pid_preservation(tmp_path: Path, case: str):
    work = tmp_path / "work"
    tdir = task_dir(work)
    tdir.mkdir(parents=True)
    host = socket.gethostname()

    if case == "dead_pid_released":
        dead = _exited_pid()
        (tdir / "1.json").write_text(
            json.dumps({"id": "1", "subject": "Orphaned job", "status": "in_progress", "owner": "lead", "ownerPid": dead, "ownerHost": host}),
            encoding="utf-8",
        )
        res, _ = run_script(work, [say("OK")], "startup")
        assert res.ok and read_task(work, "1")["status"] == "pending" and read_task(work, "1")["owner"] == ""
        assert "已放回待辦" in res.stderr
    elif case == "live_pid_preserved":
        seed_live_task(work, "Still alive", task_id="1")
        res, _ = run_script(work, [say("OK")], "startup")
        assert res.ok and read_task(work, "1")["status"] == "in_progress"
    elif case == "remote_host_preserved":
        dead = _exited_pid()
        (tdir / "1.json").write_text(
            json.dumps({"id": "1", "subject": "Remote worker", "status": "in_progress", "owner": "lead", "ownerPid": dead, "ownerHost": "other-host-xyz"}),
            encoding="utf-8",
        )
        res, _ = run_script(work, [say("OK")], "startup")
        assert res.ok and read_task(work, "1")["status"] == "in_progress"
    else:
        dead = _exited_pid()
        for i in range(1, 4):
            (tdir / f"{i}.json").write_text(
                json.dumps({"id": str(i), "subject": f"Orphan {i}", "status": "in_progress", "owner": "lead", "ownerPid": dead, "ownerHost": host}),
                encoding="utf-8",
            )
        res, _ = run_script(work, [say("OK")], "startup")
        assert res.ok and all(read_task(work, str(i))["status"] == "pending" for i in range(1, 4))


@pytest.mark.parametrize("case", ["empty_subject_rejected", "hash_prefix_task_id_accepted"])
def test_tasks_edge_cases_empty_subject_and_hash_prefix_ids(tmp_path: Path, case: str):
    work = tmp_path / "work"
    if case == "empty_subject_rejected":
        res, _ = run_script(work, [use("TaskCreate", {"subject": "   "}), say("OK")], "empty")
        assert res.ok and res.tool_results("TaskCreate")[0]["is_error"]
    else:
        script = [
            use("TaskCreate", {"subject": "Hash test"}),
            use("TaskGet", {"taskId": "#1"}),
            use("TaskUpdate", {"taskId": "#1", "status": "completed"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "hash id")
        assert res.ok and not res.tool_results("TaskGet")[0]["is_error"] and read_task(work, "1")["status"] == "completed"


# ====================================================================================================================
# Section 3: Background shell jobs & Monitor (18 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    "case",
    [
        "bg_start_and_bash_output_read",
        "bg_long_job_killed_by_killshell",
        "bash_output_missing_job_errors",
        "killshell_missing_job_errors",
        "killshell_already_finished_job",
        "running_bg_job_stopped_on_print_exit_with_notice",
    ],
)
def test_bash_background_job_lifecycle_output_and_kill(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()

    if case == "bg_start_and_bash_output_read":
        cmd = f'"{Path(sys.executable).as_posix()}" -c "print(\'BG-HELLO-77\', flush=True)"'
        script = [
            use("Bash", {"command": cmd, "run_in_background": True}),
            use("ToolSearch", {"query": "select:BashOutput"}),
            use("Bash", {"command": _py_sleep_cmd(0.4)}),
            use("BashOutput", {"job_id": "bg_1"}),
            say("DONE"),
        ]
        res, _ = run_script(work, script, "bg output", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert "BG-HELLO-77" in res.tool_results("BashOutput")[0]["content"]
    elif case == "bg_long_job_killed_by_killshell":
        script = [
            use("Bash", {"command": _py_sleep_cmd(30, "ALIVE"), "run_in_background": True}),
            use("KillShell", {"job_id": "bg_1"}),
            say("KILLED"),
        ]
        res, _ = run_script(work, script, "bg kill", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert not res.tool_results("KillShell")[0]["is_error"]
    elif case == "bash_output_missing_job_errors":
        script = [
            use("ToolSearch", {"query": "select:BashOutput"}),
            use("BashOutput", {"job_id": "bg_999"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "missing output", "--mode", "bypassPermissions")
        assert res.ok and "bg_999" in res.tool_results("BashOutput")[0]["content"]
    elif case == "killshell_missing_job_errors":
        res, _ = run_script(work, [use("KillShell", {"job_id": "bg_999"}), say("OK")], "kill missing", "--mode", "bypassPermissions")
        assert res.ok and "bg_999" in res.tool_results("KillShell")[0]["content"]
    elif case == "killshell_already_finished_job":
        cmd = f'"{Path(sys.executable).as_posix()}" -c "print(\'fast\')"'
        script = [
            use("Bash", {"command": cmd, "run_in_background": True}),
            use("Bash", {"command": _py_sleep_cmd(0.4)}),
            use("KillShell", {"job_id": "bg_1"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "kill finished", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
    else:
        script = [
            use("Bash", {"command": _py_sleep_cmd(30), "run_in_background": True}),
            say("EXITING-NOW"),
        ]
        res, _ = run_script(work, script, "leave bg running", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert any("background job" in n["text"] for n in res.events_of("notice"))


@pytest.mark.parametrize(
    "case",
    ["stdout_exit_zero", "nonzero_exit_error", "short_timeout_kills_command", "secret_env_not_leaked", "empty_no_output", "stderr_captured_in_output"],
)
def test_bash_foreground_exit_codes_timeout_and_secret_scrubbing(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    py = f'"{Path(sys.executable).as_posix()}"'

    if case == "stdout_exit_zero":
        res, _ = run_script(work, [use("Bash", {"command": f"{py} -c \"print('OK-STDOUT')\""}), say("OK")], "run", "--mode", "bypassPermissions")
        tr = res.tool_results("Bash")[0]
        assert res.ok and not tr["is_error"] and "OK-STDOUT" in tr["content"] and tr["exit_code"] == 0
    elif case == "nonzero_exit_error":
        res, _ = run_script(work, [use("Bash", {"command": f"{py} -c \"import sys; print('FAIL-MSG'); sys.exit(7)\""}), say("OK")], "run", "--mode", "bypassPermissions")
        tr = res.tool_results("Bash")[0]
        assert res.ok and tr["is_error"] and tr["exit_code"] == 7 and "FAIL-MSG" in tr["content"]
    elif case == "short_timeout_kills_command":
        res, _ = run_script(work, [use("Bash", {"command": _py_sleep_cmd(20), "timeout": 1}), say("OK")], "timeout", "--mode", "bypassPermissions")
        tr = res.tool_results("Bash")[0]
        assert res.ok and tr["is_error"] and "timed out" in tr["content"]
    elif case == "secret_env_not_leaked":
        home = tmp_path / "home"
        (home / ".penna").mkdir(parents=True, exist_ok=True)
        (home / ".penna" / ".env").write_text("MY_SECRET_TOKEN=dotenv-secret-999\n", encoding="utf-8")
        res, _ = run_script(
            work,
            [use("Bash", {"command": f"{py} -c \"import os; print('TOK=' + os.environ.get('MY_SECRET_TOKEN', 'MISSING'))\""}), say("OK")],
            "check env",
            "--mode",
            "bypassPermissions",
            home=home,
        )
        assert res.ok and "dotenv-secret-999" not in res.tool_results("Bash")[0]["content"]
    elif case == "empty_no_output":
        res, _ = run_script(work, [use("Bash", {"command": f"{py} -c \"pass\""}), say("OK")], "silent", "--mode", "bypassPermissions")
        assert res.ok and "(no output)" in res.tool_results("Bash")[0]["content"]
    else:
        res, _ = run_script(
            work,
            [use("Bash", {"command": f"{py} -c \"import sys; sys.stderr.write('ERR-LINE\\n')\""}), say("OK")],
            "stderr",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and "ERR-LINE" in res.tool_results("Bash")[0]["content"]


@pytest.mark.parametrize(
    "case",
    ["monitor_start_and_kill", "monitor_attach_existing_job", "monitor_missing_both_errors", "monitor_both_args_errors", "monitor_missing_job_id_errors", "monitor_command_denied_in_plan"],
)
def test_monitor_tool_start_attach_and_validation(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    if case == "monitor_start_and_kill":
        script = [
            use("Monitor", {"command": _py_sleep_cmd(20, "EVT-1"), "description": "watch test", "timeout_ms": 10_000}),
            use("KillShell", {"job_id": "bg_1"}),
            say("DONE"),
        ]
        res, _ = run_script(work, script, "monitor", "--mode", "bypassPermissions")
        assert res.ok and "Started Monitor stream on Background Shell Job bg_1" in res.tool_results("Monitor")[0]["content"]
    elif case == "monitor_attach_existing_job":
        script = [
            use("Bash", {"command": _py_sleep_cmd(20, "BOOT"), "run_in_background": True}),
            use("Monitor", {"job_id": "bg_1", "description": "attach test", "timeout_ms": 10_000}),
            use("KillShell", {"job_id": "bg_1"}),
            say("DONE"),
        ]
        res, _ = run_script(work, script, "attach", "--mode", "bypassPermissions")
        assert res.ok and "Attached Monitor stream to Background Shell Job bg_1" in res.tool_results("Monitor")[0]["content"]
    elif case == "monitor_missing_both_errors":
        res, _ = run_script(work, [use("Monitor", {"description": "bad"}), say("OK")], "bad", "--mode", "bypassPermissions")
        assert res.ok and res.tool_results("Monitor")[0]["is_error"]
    elif case == "monitor_both_args_errors":
        res, _ = run_script(work, [use("Monitor", {"command": "echo hi", "job_id": "bg_1", "description": "both"}), say("OK")], "both", "--mode", "bypassPermissions")
        assert res.ok and res.tool_results("Monitor")[0]["is_error"]
    elif case == "monitor_missing_job_id_errors":
        res, _ = run_script(work, [use("Monitor", {"job_id": "bg_404", "description": "ghost"}), say("OK")], "ghost", "--mode", "bypassPermissions")
        assert res.ok and res.tool_results("Monitor")[0]["is_error"]
    else:
        py = f'"{Path(sys.executable).as_posix()}"'
        res, _ = run_script(
            work,
            [use("Monitor", {"command": f"{py} -c \"open('x.txt','w').write('1')\"", "description": "plan"}), say("OK")],
            "plan",
            "--mode",
            "plan",
        )
        assert res.ok and res.tool_results("Monitor")[0]["is_error"] and "plan 模式" in res.tool_results("Monitor")[0]["content"]


# ====================================================================================================================
# Section 4: Trace directory artifacts & `penna trace export` CLI (20 cases)
# ====================================================================================================================

@pytest.mark.parametrize("case", ["default_user_trace_layout", "project_trace_dir_layout", "outputs_file_matches_tool_result", "events_seq_strictly_increasing"])
def test_trace_directory_structure_and_artifacts_complete(tmp_path: Path, case: str):
    work = write_files(tmp_path / "work", {"sample.txt": "TRACE-SAMPLE-CONTENT\n"})
    home = tmp_path / "home"
    env = {"AGENT_TRACE_DIR": "project", "PENNA_TRACE": "1"} if case == "project_trace_dir_layout" else {"PENNA_TRACE": "1"}

    res, _ = run_script(work, [use("Read", {"file_path": "sample.txt"}), say("DONE")], "trace test", home=home, env=env)
    assert res.ok, res.describe()

    search_root = home / ".penna" / "projects"
    dirs = _find_trace_dirs(search_root)
    assert len(dirs) == 1, f"expected 1 trace dir under {search_root}, found {dirs}"
    if case == "project_trace_dir_layout":
        assert not (work / ".penna" / "traces").exists()
    tdir = dirs[0]

    if case in ("default_user_trace_layout", "project_trace_dir_layout"):
        for sub in ("manifest.json", "events.jsonl", "outputs", "prompts", "tools", "messages"):
            assert (tdir / sub).exists(), f"missing {sub} in {tdir}"
    elif case == "outputs_file_matches_tool_result":
        out_path = Path(res.tool_results("Read")[0]["output_path"])
        assert out_path.is_file() and "TRACE-SAMPLE-CONTENT" in out_path.read_text(encoding="utf-8")
    else:
        rows = [json.loads(ln) for ln in (tdir / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        seqs = [r["seq"] for r in rows]
        assert seqs and seqs == sorted(seqs) and len(seqs) == len(set(seqs))


@pytest.mark.parametrize(
    "case",
    [
        "export_single_run",
        "export_parent_traces_dir_aggregates_runs",
        "export_agents_lead_excludes_subagent",
        "export_agents_all_includes_subagent",
        "export_include_errors_flag",
        "export_missing_dir_exits_1",
    ],
)
def test_trace_export_cli_single_run_and_parent_traces_dir(tmp_path: Path, case: str):
    work = write_files(tmp_path / "work", {"a.txt": "hello\n"})
    home = tmp_path / "home"
    env = {"AGENT_TRACE_DIR": "project", "PENNA_TRACE": "1"}

    if case == "export_missing_dir_exits_1":
        out = tmp_path / "out.jsonl"
        proc = _run_cli(["trace", "export", str(tmp_path / "no_traces"), "-o", str(out)], cwd=work, home=home)
        assert proc.returncode == 1
        assert not out.exists()
        return

    if case == "export_single_run":
        script = [Turn(text="Answer", reasoning="Thinking step 1")]
        res, _ = run_script(work, script, "question 1", home=home, env=env)
        assert res.ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out = tmp_path / "single.jsonl"
        proc = _run_cli(["trace", "export", str(tdir), "-o", str(out)], cwd=work, home=home)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 1
        assert rows[0]["messages"][0]["role"] == "system"
        assert rows[0]["messages"][-1]["role"] == "assistant"
        assert rows[0]["messages"][-1]["reasoning_content"] == "Thinking step 1"
        assert isinstance(rows[0]["tools"], list) and rows[0]["meta"]["agent"] == "lead"
    elif case == "export_parent_traces_dir_aggregates_runs":
        assert run_script(work, [say("R1")], "p1", home=home, env=env)[0].ok
        time.sleep(0.05)
        assert run_script(work, [say("R2")], "p2", home=home, env=env)[0].ok
        out = tmp_path / "all_runs.jsonl"
        traces_parent = _find_trace_dirs(home / ".penna" / "projects")[0].parent
        proc = _run_cli(["trace", "export", str(traces_parent), "-o", str(out)], cwd=work, home=home)
        assert proc.returncode == 0
        rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 2
    elif case in ("export_agents_lead_excludes_subagent", "export_agents_all_includes_subagent"):
        script = [use("Agent", {"description": "sub", "prompt": "say hi"}), say("SUB-HI"), say("LEAD-HI")]
        assert run_script(work, script, "spawn", home=home, env=env)[0].ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out = tmp_path / "agents.jsonl"
        agents_flag = "lead" if case == "export_agents_lead_excludes_subagent" else "all"
        proc = _run_cli(["trace", "export", str(tdir), "-o", str(out), "--agents", agents_flag], cwd=work, home=home)
        assert proc.returncode == 0
        rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
        agents_seen = {r["meta"]["agent"] for r in rows}
        if agents_flag == "lead":
            assert agents_seen == {"lead"}
        else:
            assert "lead" in agents_seen and "sub1" in agents_seen
    else:
        # Turn 1 fails with 500 (penna retries), Turn 2 succeeds -> test default export works cleanly
        script = [fail(500, "transient"), say("RECOVERED")]
        res, _ = run_script(work, script, "retry test", home=home, env=env)
        assert res.ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out_default = tmp_path / "default.jsonl"
        out_err = tmp_path / "with_err.jsonl"
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out_default)], cwd=work, home=home).returncode == 0
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out_err), "--include-errors"], cwd=work, home=home).returncode == 0
        rows_default = [json.loads(ln) for ln in out_default.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows_default) >= 1 and rows_default[-1]["messages"][-1]["content"] == "RECOVERED"


@pytest.mark.parametrize("case", ["corrupted_tail_skipped", "emoji_unicode_roundtrip", "nested_output_parent_created", "multi_turn_tool_chain_samples"])
def test_trace_export_corrupted_tail_and_unicode_resilience(tmp_path: Path, case: str):
    work = write_files(tmp_path / "work", {"u.txt": "line\n"})
    home = tmp_path / "home"
    env = {"AGENT_TRACE_DIR": "project", "PENNA_TRACE": "1"}

    if case == "corrupted_tail_skipped":
        assert run_script(work, [say("CLEAN")], "hello", home=home, env=env)[0].ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        with (tdir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write('{"type": "model_call", "broken\n')
        out = tmp_path / "out.jsonl"
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out)], cwd=work, home=home).returncode == 0
        rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 1
    elif case == "emoji_unicode_roundtrip":
        prompt = "測試 '單引號' \"雙引號\" <tag> \\path/ 🎯"
        assert run_script(work, [say("回覆 🎯")], prompt, home=home, env=env)[0].ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out = tmp_path / "unicode.jsonl"
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out)], cwd=work, home=home).returncode == 0
        row = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
        assert row["messages"][1]["content"].endswith(prompt)
        assert "<system-reminder>" in row["messages"][1]["content"]
        assert row["messages"][-1]["content"] == "回覆 🎯"
    elif case == "nested_output_parent_created":
        assert run_script(work, [say("OK")], "hi", home=home, env=env)[0].ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out = tmp_path / "deep" / "nested" / "dir" / "export.jsonl"
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out)], cwd=work, home=home).returncode == 0
        assert out.is_file()
    else:
        script = [use("Read", {"file_path": "u.txt"}), say("READ-IT")]
        assert run_script(work, script, "read u.txt", home=home, env=env)[0].ok
        tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
        out = tmp_path / "chain.jsonl"
        assert _run_cli(["trace", "export", str(tdir), "-o", str(out)], cwd=work, home=home).returncode == 0
        rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 2
        assert rows[0]["messages"][-1].get("tool_calls")
        assert rows[1]["messages"][-1]["content"] == "READ-IT"


@pytest.mark.parametrize(
    "case",
    ["skill_loaded_in_trace", "hook_ran_in_trace", "task_changed_in_trace", "subagent_events_in_trace", "model_call_shas_resolve", "manifest_fields_valid"],
)
def test_trace_events_record_skills_hooks_tasks_and_checkpoints(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            ".penna/skills/tskill/SKILL.md": "---\nname: tskill\ndescription: Trace skill\n---\nbody\n",
            "h.py": "import sys\n",
        },
    )
    home = tmp_path / "home"
    env = {"AGENT_TRACE_DIR": "project", "PENNA_TRACE": "1"}

    if case == "skill_loaded_in_trace":
        assert run_script(work, [say("OK")], "/tskill go", home=home, env=env)[0].ok
    elif case == "hook_ran_in_trace":
        project_settings(work, {"hooks": {"user_prompt_submit": [{"hooks": [{"type": "command", "command": py_command("h.py")}]}]}})
        assert run_script(work, [say("OK")], "hi", home=home, env=env)[0].ok
    elif case == "task_changed_in_trace":
        assert run_script(work, [use("TaskCreate", {"subject": "Track"}), say("OK")], "task", home=home, env=env)[0].ok
    elif case == "subagent_events_in_trace":
        assert run_script(work, [use("Agent", {"description": "sub", "prompt": "hi"}), say("s"), say("l")], "sub", home=home, env=env)[0].ok
    else:
        assert run_script(work, [say("OK")], "check manifest and shas", home=home, env=env)[0].ok

    tdir = _find_trace_dirs(home / ".penna" / "projects")[0]
    rows = [json.loads(ln) for ln in (tdir / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    types = [r.get("type") for r in rows]

    if case == "skill_loaded_in_trace":
        assert "skill_loaded" in types
    elif case == "hook_ran_in_trace":
        assert "hook_ran" in types
    elif case == "task_changed_in_trace":
        assert "task_changed" in types
    elif case == "subagent_events_in_trace":
        assert "subagent_spawned" in types and "subagent_finished" in types
    elif case == "model_call_shas_resolve":
        mc = next(r for r in rows if r.get("type") == "model_call" and r.get("role") == "turn")
        assert (tdir / "prompts" / f"{mc['prompt_sha']}.txt").is_file()
        assert (tdir / "tools" / f"{mc['tools_sha']}.json").is_file()
        assert (tdir / "messages" / f"{mc['response_sha']}.json").is_file()
        for msha in mc["message_shas"]:
            assert (tdir / "messages" / f"{msha}.json").is_file()
    else:
        manifest = json.loads((tdir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema"] == 2 and manifest["run_id"] and manifest["harness_version"] and manifest["workdir"]
