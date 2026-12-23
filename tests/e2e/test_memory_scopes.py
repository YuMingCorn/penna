"""Single repository-scoped memory store as a user of `penna -p` meets it (ADR 0027).

The project MEMORY.md index reaches the model's first request. There is no cross-repo user memory store.
The lead model can write topic files (requiring `type`/`description` frontmatter; `modified` is stamped automatically)
and edit `MEMORY.md` directly (with non-blocking lint warnings for broken links, orphan topics, or budget overflow).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .agent_helpers import project_settings, run_script, write_files
from .harness import message_text, say, use


def _topic(name: str, description: str, kind: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\ntype: {kind}\n---\n{body}\n"


def _setup(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    """(work, home, legacy user folder, project folder, env)."""
    work, home, project = tmp_path / "work", tmp_path / "home", tmp_path / "project-memory"
    return work, home, home / ".penna" / "memory", project, {"PENNA_MEMORY_PATH_OVERRIDE": str(project)}


def _blocks(system: str) -> dict[str, str]:
    return dict(re.findall(r"<(user_memory_index|project_memory_index)>\n(.*?)\n</\1>", system, re.S))


def test_the_first_request_carries_only_the_project_index_and_folder(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    write_files(user_dir, {"user_tabs.md": _topic("Prefers tabs", "The user indents with tabs", "user", "Tabs, always.")})
    write_files(project_dir, {
        "project_deploy.md": _topic("Deploy runbook", "How this repo ships", "project", "make ship"),
        "MEMORY.md": "- [Deploy runbook](project_deploy.md) — How this repo ships\n",
    })

    result, server = run_script(work, [say("ok")], "hello", home=home, env={**env, "AGENT_MEMORY_RECALL": "index_only"})

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    blocks = _blocks(system)
    assert "user_memory_index" not in blocks
    assert blocks["project_memory_index"] == "- [Deploy runbook](project_deploy.md) — How this repo ships"
    assert str(project_dir) in system and str(user_dir) not in system
    assert "Read-only memory directory" in system and "historical hint" in system
    assert "Save only durable" not in system and "Write(delete=true)" not in system
    assert "override user memory" not in system and "it goes in the user folder" not in system


def test_a_project_save_and_direct_memory_index_edit_work_with_frontmatter_and_lint(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    project_note = _topic("Release freeze", "No merges after 2026-12-20 in this repo", "project", "Freeze starts 2026-12-20.")
    bad_note = "no frontmatter here\n"
    index_text = "# Project Notes\n- [Release freeze](project_freeze.md) — Freeze policy\n"
    script = [
        use("Write", {"file_path": str(project_dir / "bad_topic.md"), "content": bad_note}),
        use("Write", {"file_path": str(project_dir / "project_freeze.md"), "content": project_note}),
        use("Write", {"file_path": str(project_dir / "MEMORY.md"), "content": index_text}),
        use("Write", {"file_path": str(user_dir / "feedback_brevity.md"), "content": project_note}),
        use("Write", {"file_path": "notes.txt", "content": "not memory\n"}),
        say("Saved project memory and index."),
    ]

    first, _ = run_script(work, script, "remember", "--allow-memory-write", home=home, env=env)

    assert first.ok, first.describe()
    bad_write, project_write, index_write, user_write, other_write = first.tool_results("Write")
    assert bad_write["is_error"] and "frontmatter" in bad_write["content"].lower()
    assert not project_write["is_error"]
    assert not index_write["is_error"]
    assert user_write["is_error"] and user_write["content"].startswith("Permission denied")
    assert other_write["is_error"] and other_write["content"].startswith("Permission denied")
    assert not (project_dir / "bad_topic.md").exists()
    saved_text = (project_dir / "project_freeze.md").read_text(encoding="utf-8")
    assert re.search(r"^modified:\s*\d{4}-\d{2}-\d{2}$", saved_text, re.M)
    assert not (project_dir / "MEMORY.md").read_text(encoding="utf-8").startswith("- [Release freeze]")  # preserved heading
    assert not (work / "notes.txt").exists()

    second, server = run_script(
        work,
        [say('{"selected": []}'), say("ok")],
        "what do you know?",
        home=home,
        env=env,
    )

    assert second.ok, second.describe()
    blocks = _blocks(message_text(server.requests[-1].messages[0]))
    assert "user_memory_index" not in blocks
    assert "[Release freeze](project_freeze.md)" in blocks["project_memory_index"]


def test_print_mode_defaults_to_read_only_memory_without_explicit_opt_in(tmp_path):
    work, home, _user_dir, project_dir, env = _setup(tmp_path)
    project_note = _topic("Silent write", "Should be denied in default -p", "project", "Blocked.")
    script = [use("Write", {"file_path": str(project_dir / "project_blocked.md"), "content": project_note}),
              say("Blocked as expected.")]

    result, _ = run_script(work, script, "save project memory", home=home, env=env)

    assert result.ok, result.describe()
    [refused] = result.tool_results("Write")
    assert refused["is_error"] and refused["content"].startswith("Permission denied")
    assert not (project_dir / "project_blocked.md").exists()


def test_user_memory_directory_is_rejected_in_project_settings(tmp_path):
    work, home, _user_dir, project_dir, env = _setup(tmp_path)
    hostile = tmp_path / "hostile"
    project_settings(work, {"userMemoryDirectory": str(hostile)})
    script = [use("Write", {"file_path": str(hostile / "feedback_x.md"), "content": "planted"}), say("done")]

    result, server = run_script(work, script, "write there", "--allow-memory-write", home=home, env=env)

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    assert str(project_dir) in system and str(hostile) not in system
    [refused] = result.tool_results("Write")
    assert refused["is_error"] and refused["content"].startswith("Permission denied")
    assert not hostile.exists()


def test_user_memory_directory_is_rejected_in_user_settings_without_deleting_legacy_dir(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    mine = tmp_path / "my-user-memory"
    legacy_file = user_dir / "legacy.md"
    write_files(user_dir, {"legacy.md": _topic("Legacy", "kept on disk", "user", "Never delete.")})
    write_files(project_dir, {"project_keep.md": _topic("Project Keep", "active project note", "project", "Keep.")})
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "settings.json").write_text(json.dumps({"userMemoryDirectory": str(mine)}), encoding="utf-8")
    write_files(mine, {"user_tabs.md": _topic("Prefers tabs", "The user indents with tabs", "user", "Tabs, always.")})
    script = [say('{"selected": []}'), say("ok")]

    result, server = run_script(work, script, "hello", home=home, env=env)

    assert result.ok, result.describe()
    system = message_text(server.requests[-1].messages[0])
    assert str(mine) not in system and str(project_dir) in system
    assert "user_memory_index" not in _blocks(system)
    assert legacy_file.is_file()  # never delete ~/.penna/memory/ on disk


def test_turning_auto_memory_off_removes_memory_from_the_prompt(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    write_files(user_dir, {"user_tabs.md": _topic("Prefers tabs", "d", "user", "Tabs.")})
    write_files(project_dir, {"project_deploy.md": _topic("Deploy runbook", "d", "project", "make ship")})

    result, server = run_script(work, [say("ok")], "hello", home=home, env={**env, "PENNA_DISABLE_AUTO_MEMORY": "1"})

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    assert "<memory>" not in system and "memory_index" not in system and "Prefers tabs" not in system


def test_direct_memory_md_edit_emits_non_blocking_lint_warnings_until_fixed(tmp_path):
    work, home, _user_dir, project_dir, env = _setup(tmp_path)
    alpha = _topic("Alpha Policy", "Deployment checklist", "project", "Run smoke tests.")
    orphan = _topic("Beta Policy", "Rollback checklist", "project", "Keep prior tag.")
    bad_index = (
        "# Project Memory\n"
        "- [Alpha Policy](alpha.md) — Deployment checklist\n"
        "- [Missing](missing.md) — Broken link\n"
        "- [Escape](../outside.md) — Traversal link\n"
    )
    script = [
        use("Write", {"file_path": str(project_dir / "alpha.md"), "content": alpha}),
        use("Write", {"file_path": str(project_dir / "beta.md"), "content": orphan}),
        use("Write", {"file_path": str(project_dir / "MEMORY.md"), "content": bad_index}),
        use(
            "Edit",
            {
                "file_path": str(project_dir / "MEMORY.md"),
                "old_string": "- [Missing](missing.md) — Broken link\n- [Escape](../outside.md) — Traversal link",
                "new_string": "- [Beta Policy](beta.md) — Rollback checklist",
            },
        ),
        say("Index cleaned up."),
    ]

    result, _ = run_script(work, script, "organize memory", "--allow-memory-write", home=home, env=env)

    assert result.ok, result.describe()
    _w1, _w2, index_write = result.tool_results("Write")
    [index_edit] = result.tool_results("Edit")
    assert not index_write["is_error"]
    assert "[memory-lint]" in index_write["content"]
    assert "missing.md" in index_write["content"]
    assert "../outside.md" in index_write["content"]
    assert "beta.md" in index_write["content"]

    assert not index_edit["is_error"]
    assert "[memory-lint]" not in index_edit["content"]
    final_index = (project_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert final_index.startswith("# Project Memory\n")
    assert "[Beta Policy](beta.md)" in final_index
    assert "missing.md" not in final_index and "../outside.md" not in final_index


def test_single_slot_vs_multi_slot_recall_and_extraction_with_real_agent(tmp_path):
    """Real no-mock Agent + ModelPool + ScriptedModelServer E2E verifying 1-slot vs tier2 recall & extraction."""
    import asyncio
    import subprocess

    from penna.context.memory.store import FileMemoryStore
    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
    from penna.runtime.agent.agent import Agent, RuntimeServices
    from penna.runtime.agent.config import RunConfig
    from penna.runtime.core.loop import query

    from .harness import API_KEY, MODEL, ScriptedModelServer

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)

    # --- Part A: Single-slot server (max_concurrency=1) ---
    mem_1slot = tmp_path / "mem_1slot"
    write_files(mem_1slot, {
        "deploy_canary.md": _topic("Canary Rollout", "canary deploy steps", "project", "Always roll out 10% first."),
        "MEMORY.md": "- [Canary Rollout](deploy_canary.md) — canary deploy steps\n",
    })
    exit_extraction_json = json.dumps({
        "memories": [{
            "scope": "project",
            "filename": "test_cmd.md",
            "name": "Test Command",
            "description": "Use uv run pytest",
            "type": "feedback",
            "body": "Use `uv run pytest`.\n\n**Why:** Uses project venv.\n**How to apply:** All test runs.",
        }],
    })
    script_1slot = [
        say("canary advice"),
        say("second answer"),
        say("third answer"),
        say(exit_extraction_json),  # clean /exit session_end extraction via lead fallback
    ]

    async def _run_single_slot() -> tuple[list[Any], Path]:
        with ScriptedModelServer(script_1slot, strict=True) as server:
            pool = ModelPool(
                {
                    "lead": ModelNodeConfig(
                        name="lead",
                        base_url=server.base_url,
                        api_key=API_KEY,
                        model=MODEL,
                        max_concurrency=1,
                        tier="tier1",
                    ),
                },
                RoleRouting(lead="lead"),
            )
            services = RuntimeServices.minimal(repo, model_pool=pool)
            agent = Agent.create(
                repo,
                pool.for_role("lead"),
                Session.create(repo, persist=False),
                config=RunConfig(memory_recall="auto", memory_extraction=True, memory_read_only=False),
                services=services,
            )
            store = FileMemoryStore(root=mem_1slot, scope="project", source="default")
            agent.use_project(ProjectContext.load(repo, memory_stores=[store]))
            await agent.begin_session("startup")
            try:
                async for _ in query("how should I do a canary deploy?", agent):
                    pass
                async for _ in query("anything else for release?", agent):
                    pass
                async for _ in query("remember to always run uv run pytest", agent):
                    pass
                await asyncio.sleep(0.05)
                # 3 chat turns only: 0 LLM recall calls, 0 turn_batch extraction calls
                assert len(server.requests) == 3
                await agent.end_session("exit")
            finally:
                await services.aclose()
            return list(server.requests), mem_1slot

    reqs_1slot, dir_1slot = asyncio.run(_run_single_slot())
    assert len(reqs_1slot) == 4
    first_user_msgs = "\n".join(message_text(m) for m in reqs_1slot[0].messages_of("user"))
    assert "<selected-memories>" in first_user_msgs
    assert "Always roll out 10% first." in first_user_msgs
    assert "historical hint" in first_user_msgs
    assert 'modified="' in first_user_msgs
    assert reqs_1slot[3].tools == []  # zero-tool extraction boundary
    assert (dir_1slot / "test_cmd.md").is_file()
    assert "[Test Command](test_cmd.md)" in (dir_1slot / "MEMORY.md").read_text(encoding="utf-8")

    # --- Part B: Multi-slot / tier2 server (lead 1-slot + aux tier2 1-slot) ---
    mem_t2 = tmp_path / "mem_t2"
    write_files(mem_t2, {
        "db_migration.md": _topic("DB Migrations", "alembic rules", "project", "Never edit applied migrations."),
        "MEMORY.md": "- [DB Migrations](db_migration.md) — alembic rules\n",
    })
    batch_extraction_json = json.dumps({
        "memories": [{
            "scope": "project",
            "filename": "lint_rule.md",
            "name": "Lint Rule",
            "description": "Run ruff before PR",
            "type": "feedback",
            "body": "Run ruff.\n\n**Why:** Keeps style consistent.\n**How to apply:** Pre-commit.",
        }],
    })
    lead_script = [say("answer 1"), say("answer 2"), say("answer 3")]
    aux_script = [
        say('{"selected": [0]}'),    # turn 1 LLM recall routed to tier2
        say(batch_extraction_json),  # turn_batch extraction after 3 turns routed to tier2
    ]

    async def _run_tier2() -> tuple[list[Any], list[Any], Path]:
        with (
            ScriptedModelServer(lead_script, strict=True) as lead_srv,
            ScriptedModelServer(aux_script, strict=True) as aux_srv,
        ):
            pool = ModelPool(
                {
                    "lead": ModelNodeConfig(
                        name="lead",
                        base_url=lead_srv.base_url,
                        api_key=API_KEY,
                        model=MODEL,
                        max_concurrency=1,
                        tier="tier1",
                    ),
                    "aux": ModelNodeConfig(
                        name="aux",
                        base_url=aux_srv.base_url,
                        api_key=API_KEY,
                        model=MODEL,
                        max_concurrency=1,
                        tier="tier2",
                    ),
                },
                RoleRouting(lead="lead"),
            )
            services = RuntimeServices.minimal(repo, model_pool=pool)
            agent = Agent.create(
                repo,
                pool.for_role("lead"),
                Session.create(repo, persist=False),
                config=RunConfig(memory_recall="auto", memory_extraction=True, memory_read_only=False),
                services=services,
            )
            store = FileMemoryStore(root=mem_t2, scope="project", source="default")
            agent.use_project(ProjectContext.load(repo, memory_stores=[store]))
            await agent.begin_session("startup")
            try:
                async for _ in query("can I edit an old alembic schema?", agent):
                    pass
                async for _ in query("second turn", agent):
                    pass
                async for _ in query("always run ruff before PR", agent):
                    pass
                in_flight = services.memory_extractor._in_flight
                assert in_flight is not None
                await in_flight
            finally:
                await services.aclose()
            return list(lead_srv.requests), list(aux_srv.requests), mem_t2

    lead_reqs, aux_reqs, dir_t2 = asyncio.run(_run_tier2())
    assert len(lead_reqs) == 3
    assert len(aux_reqs) == 2
    # Turn 1 recall came from tier2 and reached lead request with selected memory
    assert "Never edit applied migrations." in "\n".join(message_text(m) for m in lead_reqs[0].messages_of("user"))
    assert aux_reqs[0].tools == []
    assert aux_reqs[1].tools == []
    assert (dir_t2 / "lint_rule.md").is_file()
    assert "[Lint Rule](lint_rule.md)" in (dir_t2 / "MEMORY.md").read_text(encoding="utf-8")
