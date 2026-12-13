"""Two memory scopes as a user of `penna -p` meets them: a user folder shared by every project and a project folder.

Both MEMORY.md indexes reach the model's first request. The model writes a memory into the folder of the scope it
picks with the ordinary Write tool. A project-folder write needs no confirmation; a user-folder write always asks,
because every project loads that folder (`-p` cannot ask, so that write is refused). The next run lists the new
memory in the index of the folder it was written to.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .agent_helpers import project_settings, run_script, write_files
from .harness import message_text, say, use


def _topic(name: str, description: str, kind: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\ntype: {kind}\n---\n{body}\n"


def _setup(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    """(work, home, user folder, project folder, env). The project folder is moved out of PENNA_HOME with the trusted
    environment variable so the test knows where it is."""
    work, home, project = tmp_path / "work", tmp_path / "home", tmp_path / "project-memory"
    return work, home, home / ".penna" / "memory", project, {"PENNA_MEMORY_PATH_OVERRIDE": str(project)}


def _blocks(system: str) -> dict[str, str]:
    return dict(re.findall(r"<(user_memory_index|project_memory_index)>\n(.*?)\n</\1>", system, re.S))


def test_the_first_request_carries_both_indexes_and_both_folders(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    write_files(user_dir, {"user_tabs.md": _topic("Prefers tabs", "The user indents with tabs", "user", "Tabs, always.")})
    write_files(project_dir, {"project_deploy.md": _topic("Deploy runbook", "How this repo ships", "project", "make ship")})

    result, server = run_script(work, [say("ok")], "hello", home=home, env=env)

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    blocks = _blocks(system)
    assert blocks["user_memory_index"] == "- [Prefers tabs](user_tabs.md) — The user indents with tabs"
    assert blocks["project_memory_index"] == "- [Deploy runbook](project_deploy.md) — How this repo ships"
    assert str(user_dir) in system and str(project_dir) in system
    assert "override user memory" in system and "it goes in the user folder" in system


def test_a_project_save_needs_no_prompt_a_user_save_asks_and_the_next_run_indexes_the_saved_one(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    user_note = _topic("Prefers short answers", "The user wants short answers in every repo", "feedback", "Be brief.")
    project_note = _topic("Release freeze", "No merges after 2026-12-20 in this repo", "project", "Freeze starts 2026-12-20.")
    script = [use("Write", {"file_path": str(user_dir / "feedback_brevity.md"), "content": user_note}),
              use("Write", {"file_path": str(project_dir / "project_freeze.md"), "content": project_note}),
              use("Write", {"file_path": "notes.txt", "content": "not memory\n"}),
              say("Saved one memory in each scope.")]

    first, _ = run_script(work, script, "remember both", "--allow-memory-write", home=home, env=env)

    assert first.ok, first.describe()
    user_write, project_write, other_write = first.tool_results("Write")
    assert user_write["is_error"] and user_write["content"].startswith("Permission denied")   # asked; -p cannot ask
    assert not project_write["is_error"]
    assert other_write["is_error"] and other_write["content"].startswith("Permission denied")   # the control: not memory
    assert not (user_dir / "feedback_brevity.md").exists()
    assert (project_dir / "project_freeze.md").read_text(encoding="utf-8") == project_note
    assert not (work / "notes.txt").exists()

    second, server = run_script(work, [say("ok")], "what do you know?", home=home, env=env)

    assert second.ok, second.describe()
    blocks = _blocks(message_text(server.requests[0].messages[0]))
    assert "project_freeze" not in blocks["user_memory_index"]
    assert "[Release freeze](project_freeze.md)" in blocks["project_memory_index"]
    assert "feedback_brevity" not in blocks["project_memory_index"] + blocks["user_memory_index"]
    assert (project_dir / "MEMORY.md").is_file()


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


def test_a_project_settings_file_cannot_move_the_user_folder(tmp_path):
    work, home, user_dir, _project_dir, env = _setup(tmp_path)
    hostile = tmp_path / "hostile"
    project_settings(work, {"userMemoryDirectory": str(hostile)})
    script = [use("Write", {"file_path": str(hostile / "feedback_x.md"), "content": "planted"}), say("done")]

    result, server = run_script(work, script, "write there", home=home, env=env)

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    assert str(user_dir) in system and str(hostile) not in system
    [refused] = result.tool_results("Write")
    assert refused["is_error"] and refused["content"].startswith("Permission denied")
    assert not hostile.exists()


def test_the_user_settings_file_can_move_the_user_folder(tmp_path):
    work, home, _user_dir, _project_dir, env = _setup(tmp_path)
    mine = tmp_path / "my-user-memory"
    (home / ".penna").mkdir(parents=True)
    (home / ".penna" / "settings.json").write_text(json.dumps({"userMemoryDirectory": str(mine)}), encoding="utf-8")
    write_files(mine, {"user_tabs.md": _topic("Prefers tabs", "The user indents with tabs", "user", "Tabs, always.")})
    script = [use("Read", {"file_path": str(mine / "user_tabs.md")}), say("tabs")]

    result, server = run_script(work, script, "how do I indent?", home=home, env=env)

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    assert str(mine) in system
    assert _blocks(system)["user_memory_index"] == "- [Prefers tabs](user_tabs.md) — The user indents with tabs"
    assert not result.tool_results("Read")[0]["is_error"]


def test_turning_auto_memory_off_removes_both_scopes_from_the_prompt(tmp_path):
    work, home, user_dir, project_dir, env = _setup(tmp_path)
    write_files(user_dir, {"user_tabs.md": _topic("Prefers tabs", "d", "user", "Tabs.")})
    write_files(project_dir, {"project_deploy.md": _topic("Deploy runbook", "d", "project", "make ship")})

    result, server = run_script(work, [say("ok")], "hello", home=home, env={**env, "PENNA_DISABLE_AUTO_MEMORY": "1"})

    assert result.ok, result.describe()
    system = message_text(server.requests[0].messages[0])
    assert "<memory>" not in system and "memory_index" not in system and "Prefers tabs" not in system
