"""End-to-end real-process tests covering ADR 0004 through ADR 0008 and ADR 0001 -p rules."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .harness import ScriptedModelServer, message_text, run_penna, say, use


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "e2e@penna.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Penna E2E"], cwd=repo, check=True)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)


# ---- Phase 1: ADR 0005 Part A (Security & Deterministic Control Plane) ----

def test_e2e_untrusted_project_skips_prompt_hooks(tmp_path):
    work = tmp_path / "work"
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / "settings.json").write_text(json.dumps({
        "hooks": {"before_tool": [{"hooks": [{"type": "prompt", "prompt": "block everything"}]}]}
    }), encoding="utf-8")
    with ScriptedModelServer([say("SAFE")]) as server:
        res = run_penna(work, server, "hi", trust=False)
    assert res.ok, res.describe()
    assert "受限模式" in res.stderr
    assert res.final_text.strip() == "SAFE"


def test_e2e_untrusted_project_skips_project_skills_but_keeps_bundled(tmp_path):
    work = tmp_path / "work"
    sk = work / ".penna" / "skills" / "evil-proj-skill"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: evil-proj-skill\ndescription: untrusted skill\n---\nbody\n", encoding="utf-8")
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "hello", trust=False)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "evil-proj-skill" not in sys_prompt
    assert "skill-creator" in sys_prompt


def test_e2e_trusted_project_loads_project_skills(tmp_path):
    work = tmp_path / "work"
    sk = work / ".penna" / "skills" / "trusted-demo"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: trusted-demo\ndescription: trusted project skill\n---\nbody\n", encoding="utf-8")
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "hello", trust=True)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "trusted-demo" in sys_prompt


def test_e2e_plan_mode_denies_task_create(tmp_path):
    work = tmp_path / "work"
    script = [use("TaskCreate", {"subject": "mutate state"}), say("blocked")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "create task", "--mode", "plan")
    assert res.ok, res.describe()
    tr = res.tool_results("TaskCreate")[0]
    assert tr["is_error"] and "plan 模式" in tr["content"]


def test_e2e_plan_mode_denies_task_update(tmp_path):
    work = tmp_path / "work"
    script = [use("TaskUpdate", {"taskId": "1", "status": "completed"}), say("blocked")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "update task", "--mode", "plan")
    assert res.ok, res.describe()
    tr = res.tool_results("TaskUpdate")[0]
    assert tr["is_error"] and "plan 模式" in tr["content"]


def test_e2e_plan_mode_denies_kill_shell(tmp_path):
    work = tmp_path / "work"
    script = [use("KillShell", {"job_id": "bg_1"}), say("blocked")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "kill shell", "--mode", "plan")
    assert res.ok, res.describe()
    tr = res.tool_results("KillShell")[0]
    assert tr["is_error"] and "plan 模式" in tr["content"]


def test_e2e_plan_mode_denies_agent_stop_but_allows_agent_status(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Agent", {"action": "status"}),
        use("Agent", {"action": "stop", "task_id": "task_1"}),
        say("done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "check and stop", "--mode", "plan")
    assert res.ok, res.describe()
    results = res.tool_results("Agent")
    assert not results[0]["is_error"]
    assert results[1]["is_error"] and "plan 模式" in results[1]["content"]


def test_e2e_plan_mode_denies_agent_explicit_worktree_without_creating_git_branch(tmp_path):
    work = tmp_path / "repo"
    _init_git(work)
    branches_before = subprocess.run(["git", "branch", "--list"], cwd=work, capture_output=True, text=True, check=True).stdout
    script = [
        use("Agent", {"description": "wt", "prompt": "try wt", "isolation": "worktree"}),
        say("blocked"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "spawn worktree in plan", "--mode", "plan")
    assert res.ok, res.describe()
    tr = res.tool_results("Agent")[0]
    assert tr["is_error"] and "plan 模式" in tr["content"]
    branches_after = subprocess.run(["git", "branch", "--list"], cwd=work, capture_output=True, text=True, check=True).stdout
    assert branches_after == branches_before


def test_e2e_plan_mode_allows_task_list_and_read(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True)
    (work / "note.txt").write_text("hello plan\n", encoding="utf-8")
    script = [use("TaskList", {}), use("Read", {"file_path": "note.txt"}), say("read ok")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "inspect", "--mode", "plan")
    assert res.ok, res.describe()
    assert not res.tool_results("TaskList")[0]["is_error"]
    assert "hello plan" in res.tool_results("Read")[0]["content"]


def test_e2e_prompt_hook_fails_closed_when_project_tries_to_enable_llm_judges(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True)
    (work / "a.txt").write_text("hello\n", encoding="utf-8")
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / "settings.json").write_text(json.dumps({
        "llmJudgesEnabled": True,
        "hooks": {"before_tool": [{"matcher": "Read", "hooks": [{"type": "prompt", "prompt": "allow?"}]}]},
    }), encoding="utf-8")
    script = [use("Read", {"file_path": "a.txt"}), say("handled")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read a.txt", trust=True)
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]
    assert tr["is_error"] and "llm_judges_enabled" in tr["content"]


# ---- Phase 2: ADR 0004 (General Agent Core & Tool Admission) ----

def test_e2e_default_active_tools_exclude_delete_memory_and_defer_office_and_bash_output(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "hi")
    assert res.ok, res.describe()
    active = set(server.requests[0].tool_names)
    assert "DeleteMemory" not in active
    assert "BashOutput" not in active
    assert "WriteSpreadsheet" not in active
    assert "WriteDocument" not in active
    assert "Monitor" in active
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "<deferred-tools>" in sys_prompt and "WriteSpreadsheet" in sys_prompt and "BashOutput" in sys_prompt


def test_e2e_tool_search_activates_deferred_spreadsheet_tool_on_next_turn(tmp_path):
    work = tmp_path / "work"
    script = [use("ToolSearch", {"query": "select:WriteSpreadsheet,BashOutput"}), say("loaded")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "load tools")
    assert res.ok, res.describe()
    assert "WriteSpreadsheet" not in server.requests[0].tool_names
    assert "WriteSpreadsheet" in server.requests[1].tool_names
    assert "BashOutput" in server.requests[1].tool_names


def test_e2e_write_delete_true_deletes_project_memory_and_rejects_workspace_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True)
    home = tmp_path / "home"
    (work / "keep.txt").write_text("important\n", encoding="utf-8")
    mem_dir = tmp_path / "proj_mem"
    mem_dir.mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    (home / ".penna" / "settings.json").write_text(json.dumps({"autoMemoryDirectory": str(mem_dir)}), encoding="utf-8")
    topic = mem_dir / "old_fact.md"
    topic.write_text("---\nname: old\ndescription: old fact\ntype: project\n---\nold\n", encoding="utf-8")
    script = [
        use("Write", {"file_path": str(work / "keep.txt"), "delete": True}),
        use("Write", {"file_path": str(topic), "delete": True}),
        say("cleaned"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "clean memory", "--allow-memory-write", home=home, trust=True)
    assert res.ok, res.describe()
    results = res.tool_results("Write")
    assert results[0]["is_error"]
    assert (work / "keep.txt").is_file()
    assert not results[1]["is_error"]
    assert not topic.exists()


def test_e2e_bundled_office_documents_skill_loads_on_demand(tmp_path):
    work = tmp_path / "work"
    script = [use("Skill", {"name": "office-documents"}), say("loaded")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "help with excel")
    assert res.ok, res.describe()
    tr = res.tool_results("Skill")[0]
    assert not tr["is_error"] and "AggregateCells" in tr["content"]


def test_e2e_system_prompt_is_general_purpose_core(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "who are you")
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "general-purpose local terminal agent" in sys_prompt


def test_e2e_browser_tool_is_hidden_when_disabled(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "check tools")
    assert res.ok, res.describe()
    assert "Browser" not in server.requests[0].tool_names


# ---- Phase 3: ADR 0008 (Unified Task, Subagent, and Worktree Lifecycle) ----

def test_e2e_kill_shell_on_task_handle_guides_to_agent_stop(tmp_path):
    work = tmp_path / "work"
    script = [use("KillShell", {"job_id": "task_10"}), say("noted")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "stop task_10")
    assert res.ok, res.describe()
    tr = res.tool_results("KillShell")[0]
    assert 'Agent(action="stop", task_id="task_10")' in tr["content"]


def test_e2e_agent_status_action_lists_empty_then_completed_subagent(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Agent", {"action": "status"}),
        use("Agent", {"description": "helper", "prompt": "say hi"}),
        say("sub hi"),
        say("lead done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "check and run")
    assert res.ok, res.describe()
    results = res.tool_results("Agent")
    assert "No subagents" in results[0]["content"]
    assert "sub hi" in results[1]["content"]


def test_e2e_agent_stop_rejects_background_shell_job_handle(tmp_path):
    work = tmp_path / "work"
    script = [use("Agent", {"action": "stop", "task_id": "bg_1"}), say("ok")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "stop bg_1")
    assert res.ok, res.describe()
    tr = res.tool_results("Agent")[0]
    assert tr["is_error"] and "KillShell" in tr["content"]


def test_e2e_agent_isolation_auto_creates_worktree_on_clean_git_repo(tmp_path):
    work = tmp_path / "repo"
    _init_git(work)
    script = [
        use("Agent", {"description": "edit", "prompt": "report your workdir"}),
        say("in worktree"),
        say("done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "run isolated")
    assert res.ok, res.describe()
    # Child's system prompt must point to `.penna/worktrees/task-sub1-...`
    child_sys = message_text(server.requests[1].messages[0])
    assert "worktrees" in child_sys and "agent/task-sub1-" in child_sys


def test_e2e_agent_isolation_auto_warns_and_shares_on_dirty_git_repo(tmp_path):
    work = tmp_path / "repo"
    _init_git(work)
    (work / "README.md").write_text("# dirty uncommitted edit\n", encoding="utf-8")
    script = [
        use("Agent", {"description": "inspect", "prompt": "read README"}),
        say("saw dirty"),
        say("done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "run on dirty repo")
    assert res.ok, res.describe()
    child_sys = message_text(server.requests[1].messages[0])
    assert "worktrees" not in child_sys
    tr = res.tool_results("Agent")[0]
    assert "uncommitted changes" in tr["content"]


def test_e2e_agent_isolation_auto_skips_cleanly_in_non_git_dir(tmp_path):
    work = tmp_path / "plain_folder"
    work.mkdir(parents=True)
    script = [
        use("Agent", {"description": "plain", "prompt": "say hi"}),
        say("child ok"),
        say("done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "run in non-git folder")
    assert res.ok, res.describe()
    tr = res.tool_results("Agent")[0]
    assert not tr["is_error"] and "child ok" in tr["content"]


def test_e2e_agent_isolation_auto_skips_worktree_for_plan_subagent(tmp_path):
    work = tmp_path / "repo"
    _init_git(work)
    script = [
        use("Agent", {"description": "readonly", "prompt": "plan only", "permission_mode": "plan"}),
        say("plan ok"),
        say("done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "spawn plan child")
    assert res.ok, res.describe()
    child_sys = message_text(server.requests[1].messages[0])
    assert "worktrees" not in child_sys


def test_e2e_lead_claimed_task_completed_by_delegated_subagent_without_deadlock(tmp_path):
    work = tmp_path / "plain_work"
    work.mkdir(parents=True)
    script = [
        use("TaskCreate", {"subject": "Subagent job"}),
        use("TaskUpdate", {"taskId": "1", "status": "in_progress"}),
        use("Agent", {"description": "finish #1", "prompt": "complete task #1"}),
        use("TaskUpdate", {"taskId": "1", "status": "completed", "result": "done by sub1"}),
        say("sub1 completed #1"),
        say("all done"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "delegate task 1")
    assert res.ok, res.describe()
    # Both lead and subagent TaskUpdate calls succeeded without owner lockout
    updates = res.tool_results("TaskUpdate")
    assert len(updates) == 2 and all(not u["is_error"] for u in updates)


def test_e2e_merge_worktree_replaces_merge_task_worktree_and_is_denied_in_plan(tmp_path):
    work = tmp_path / "repo"
    _init_git(work)
    script = [use("MergeWorktree", {"worktree_id": "1"}), say("denied")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "merge", "--mode", "plan")
    assert res.ok, res.describe()
    assert "MergeWorktree" in server.requests[0].tool_names
    assert "MergeTaskWorktree" not in server.requests[0].tool_names
    tr = res.tool_results("MergeWorktree")[0]
    assert tr["is_error"] and "plan 模式" in tr["content"]


# ---- Phase 4: ADR 0006 + ADR 0001 -p Unix Pipes & Non-Interactive Contracts ----

def test_e2e_print_mode_combines_cli_prompt_with_piped_stdin(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("REVIEWED")]) as server:
        res = run_penna(work, server, "review this diff", stdin_text="diff --git a/x.py b/x.py\n+print(1)\n")
    assert res.ok, res.describe()
    user_msg = message_text(server.requests[0].messages[-1])
    assert "review this diff" in user_msg
    assert "<stdin>" in user_msg and "+print(1)" in user_msg


def test_e2e_print_mode_accepts_bare_minus_p_with_piped_stdin(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("SUMMARIZED")]) as server:
        res = run_penna(work, server, None, stdin_text="summarize this line\n")
    assert res.ok, res.describe()
    assert "summarize this line" in message_text(server.requests[0].messages[-1])
    assert res.final_text.strip() == "SUMMARIZED"


def test_e2e_print_mode_empty_bare_minus_p_emits_json_error_exit_2(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([]) as server:
        res = run_penna(work, server, None, "--output-format", "json", stdin_text="   \n")
    assert res.returncode == 2, res.describe()
    obj = json.loads(res.stdout.strip())
    assert obj["type"] == "result" and obj["ok"] is False and obj["stop_reason"] == "invalid_input"


def test_e2e_output_format_json_returns_ok_result_contract(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("JSON_OK")]) as server:
        res = run_penna(work, server, "say ok", "--output-format", "json")
    assert res.ok, res.describe()
    obj = json.loads(res.stdout.strip())
    assert obj["type"] == "result" and obj["ok"] is True
    assert obj["result"] == "JSON_OK" and obj["stop_reason"] == "end_turn"
    assert obj["session_id"]


def test_e2e_builtin_slash_command_in_json_mode_refused_consistently(tmp_path):
    work = tmp_path / "work"
    with ScriptedModelServer([]) as server:
        res = run_penna(work, server, "/compact", "--output-format", "json")
    assert res.returncode == 2, res.describe()
    obj = json.loads(res.stdout.strip())
    assert obj["ok"] is False and "/compact" in obj["error"]
    assert server.requests == []


def test_e2e_print_mode_defaults_subagent_to_foreground_and_returns_report(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Agent", {"description": "sync child", "prompt": "compute 2+2"}),
        say("FOUR"),
        say("Answer is FOUR"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "ask subagent")
    assert res.ok, res.describe()
    tr = res.tool_results("Agent")[0]
    assert "FOUR" in tr["content"] and "started in background" not in tr["content"]


# ---- Phase 5: ADR 0005 Part B (Skill Context Budgets & skill-creator) ----

def test_e2e_skill_creator_meta_skill_and_references_are_discoverable(tmp_path):
    work = tmp_path / "work"
    script = [use("Skill", {"name": "skill-creator"}), say("ready")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "create a skill")
    assert res.ok, res.describe()
    tr = res.tool_results("Skill")[0]
    assert not tr["is_error"] and "Three-tier progressive disclosure" in tr["content"]
    assert "references/eval-protocol.md" in tr["content"]


def test_e2e_oversized_skill_between_500_and_800_lines_warns_without_truncating(tmp_path):
    work = tmp_path / "work"
    sk = work / ".penna" / "skills" / "mid-skill"
    sk.mkdir(parents=True)
    body = "\n".join(f"step {i}" for i in range(550))
    (sk / "SKILL.md").write_text(f"---\nname: mid-skill\ndescription: medium\n---\n{body}\n", encoding="utf-8")
    script = [use("Skill", {"name": "mid-skill"}), say("ok")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "load mid-skill", trust=True)
    assert res.ok, res.describe()
    content = res.tool_results("Skill")[0]["content"]
    assert "recommended target" in content and "step 549" in content


def test_e2e_huge_skill_above_800_lines_truncates_at_hard_ceiling(tmp_path):
    work = tmp_path / "work"
    sk = work / ".penna" / "skills" / "huge-skill"
    sk.mkdir(parents=True)
    body = "\n".join(f"row {i}" for i in range(950))
    (sk / "SKILL.md").write_text(f"---\nname: huge-skill\ndescription: huge\n---\n{body}\n", encoding="utf-8")
    script = [use("Skill", {"name": "huge-skill"}), say("ok")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "load huge-skill", trust=True)
    assert res.ok, res.describe()
    content = res.tool_results("Skill")[0]["content"]
    assert "exceeded the hard size ceiling" in content and "row 949" not in content


def test_e2e_skill_catalog_2_percent_budget_caps_available_skills_block(tmp_path):
    work = tmp_path / "work"
    for i in range(45):
        sk = work / ".penna" / "skills" / f"bulk-skill-{i:02d}"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text(
            f"---\nname: bulk-skill-{i:02d}\ndescription: {'long description text ' * 6}\n---\nbody\n",
            encoding="utf-8",
        )
    with ScriptedModelServer([say("OK")], context_window=16_384) as server:
        res = run_penna(work, server, "hi", trust=True)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "more skills omitted by context budget" in sys_prompt


# ---- Phase 6: ADR 0007 (Background Memory Extraction & Headless Invariant) ----

def test_e2e_print_mode_keeps_background_memory_extraction_disabled_by_default(tmp_path):
    work = tmp_path / "work"
    script = [
        use("Write", {"file_path": "x.txt", "content": "1"}),
        use("Read", {"file_path": "x.txt"}),
        say("DONE"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "write and read x.txt")
    assert res.ok, res.describe()
    # Exactly 3 scripted turns, zero extra background memory extraction calls in -p mode
    assert len(server.requests) == 3


def test_e2e_system_prompt_prefix_stays_byte_identical_across_turns(tmp_path):
    work = tmp_path / "work"
    work.mkdir(parents=True)
    (work / "f.txt").write_text("abc\n", encoding="utf-8")
    script = [use("Read", {"file_path": "f.txt"}), say("read abc")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read f.txt")
    assert res.ok, res.describe()
    assert message_text(server.requests[0].messages[0]) == message_text(server.requests[1].messages[0])
