"""Behavioral tests for ADR 0011 remote SSH context, Session WAL, Execution Trace, settings, and prompt."""

from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath

import pytest

from penna.config.primitives import user_config_dir
from penna.context.config import sanitize_path_key, traces_root, user_project_dir
from penna.context.memory.store import FileMemoryStore
from penna.context.project import InstructionFile, ProjectContext
from penna.context.prompt import shell_guidance, static_system_blocks, system_blocks
from penna.context.session import Session, sessions_dir
from penna.context.settings import Settings, load_settings
from penna.sandbox.sandbox import remote_ssh_sandbox_status
from penna.trace.recorder import Trace
from penna.utils import events as ev
from penna.utils.shell import Shell


class TestRemotePathKeysAndDirs:
    def test_sanitize_path_key_preserves_posix_case_and_canonicalizes(self) -> None:
        key_upper = sanitize_path_key("ssh://dev@box/srv/App")
        key_lower = sanitize_path_key("ssh://dev@box/srv/app")
        assert key_upper != key_lower
        assert key_upper.casefold() != key_lower.casefold()

        key_unnorm = sanitize_path_key("ssh://dev@box//srv/./work/../app/")
        assert key_unnorm == key_lower

    def test_sanitize_path_key_does_not_collide_with_local_suffix(self, tmp_path: Path) -> None:
        local_dir = tmp_path / "srv" / "app"
        local_dir.mkdir(parents=True)
        local_key = sanitize_path_key(str(local_dir.resolve()))
        remote_key = sanitize_path_key("ssh://box/srv/app")
        assert remote_key != local_key
        assert remote_key.startswith("ssh-box-srv-app-")

        with pytest.raises(ValueError):
            sanitize_path_key("ssh://box")

    def test_user_project_dir_and_traces_root_for_remote_uri(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna_home"))
        uri = "ssh://dev@box//srv/App/"
        expected_dir = user_config_dir() / "projects" / sanitize_path_key("ssh://dev@box/srv/App")

        assert user_project_dir(uri) == expected_dir
        assert traces_root(uri, "user") == expected_dir / "traces"
        # Even when trace_dir == "project", remote traces MUST stay under local user_project_dir.
        assert traces_root(uri, "project") == expected_dir / "traces"


class TestRemoteSessionAndTrace:
    def test_session_create_load_latest_isolated_by_workspace_key(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna_home"))
        local_work = tmp_path / "local_work"
        local_work.mkdir()
        remote_key = "ssh://dev@box/srv/app"

        done = ev.Done(final_text="ok", stop_reason="end_turn", turns=1)

        local_sess = Session.create(local_work)
        local_sess.append({"role": "user", "content": "local prompt"})
        local_sess.append({"role": "assistant", "content": "local reply"})
        local_sess.record(done)
        local_sess.close()

        remote_sess = Session.create(local_work, workspace_key="ssh://dev@box//srv/app/")
        assert remote_sess.workspace_key == remote_key
        assert remote_sess.layout.sessions_root == sessions_dir(local_work, workspace_key=remote_key)
        assert remote_sess.layout.sessions_root == user_project_dir(remote_key)
        assert remote_sess.path == user_project_dir(remote_key) / remote_sess.id / "session.jsonl"
        assert remote_sess.layout.sessions_root != local_sess.layout.sessions_root

        remote_sess.append({"role": "user", "content": "remote prompt"})
        remote_sess.append({"role": "assistant", "content": "remote reply"})
        remote_sess.record(done)
        remote_sess.close()

        loaded_remote = Session.load(local_work, remote_sess.id, workspace_key=remote_key)
        assert loaded_remote.workspace_key == remote_key
        assert [m["content"] for m in loaded_remote.messages] == ["remote prompt", "remote reply"]
        loaded_remote.close()

        latest_remote = Session.latest(local_work, workspace_key=remote_key)
        assert latest_remote.id == remote_sess.id
        assert latest_remote.workspace_key == remote_key
        latest_remote.close()

        latest_local = Session.latest(local_work)
        assert latest_local.id == local_sess.id
        assert latest_local.workspace_key is None
        latest_local.close()

        # Remote session id is not resolvable under local workspace.
        with pytest.raises(FileNotFoundError):
            Session.load(local_work, remote_sess.id)

    def test_trace_manifest_records_canonical_ssh_workdir_and_remote_sandbox(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna_home"))
        local_work = tmp_path / "local_work"
        local_work.mkdir()
        remote_key = "ssh://dev@box/srv/app"
        sandbox_dict = remote_ssh_sandbox_status("dev@box:/srv/app").to_dict()
        troot = traces_root(remote_key, "project")

        session = Session.create(
            local_work,
            traces_root=troot,
            trace_enabled=False,
            sandbox_status=sandbox_dict,
            workspace_key=remote_key,
        )
        trace = Trace.for_session(session)
        assert trace is not None
        trace.close()
        session.close()

        manifest_path = trace.root / "manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["workdir"] == remote_key
        assert manifest["sandbox"]["backend"] == "remote-ssh"
        assert manifest["sandbox"]["tier"] == "none"

        # Local trace still records local workdir.
        local_sess = Session.create(local_work, traces_root=traces_root(local_work, "user"))
        local_trace = Trace.for_session(local_sess)
        assert local_trace is not None
        local_trace.close()
        local_sess.close()
        local_manifest = json.loads((local_trace.root / "manifest.json").read_text(encoding="utf-8"))
        assert local_manifest["workdir"] == str(local_work)


class TestRemoteSettingsIsolation:
    def test_load_settings_include_project_false_skips_all_project_surfaces(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        work = tmp_path / "local_cwd"
        (home / ".penna").mkdir(parents=True)
        (work / ".penna").mkdir(parents=True)

        (home / ".penna" / "settings.json").write_text(
            json.dumps({
                "config": {"max_turns": 33, "language": "English"},
                "permissions": {"allow": ["Read(*)"]},
            }),
            encoding="utf-8",
        )
        (work / ".penna" / "settings.json").write_text(
            json.dumps({
                "config": {"max_turns": 99},
                "permissions": {"allow": ["Bash(*)"], "defaultMode": "bypassPermissions"},
                "hooks": {"after_tool": [{"hooks": [{"type": "command", "command": "echo project-hook"}]}]},
                "postEditChecks": [{"glob": "*.py", "command": "pytest"}],
                "mcpServers": {"proj_inline": {"command": "node", "args": ["srv.js"]}},
                "constants": {"DEFAULT_MAX_TURNS": 77},
            }),
            encoding="utf-8",
        )
        (work / ".penna" / "settings.local.json").write_text(
            json.dumps({
                "config": {"language": "French"},
                "hooks": {"on_stop": [{"hooks": [{"type": "command", "command": "echo local-hook"}]}]},
            }),
            encoding="utf-8",
        )
        (work / ".penna" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"proj_mcp_file": {"command": "python", "args": ["mcp.py"]}}}),
            encoding="utf-8",
        )

        remote_s = load_settings(work, home=home, include_project=False)
        assert remote_s.config["max_turns"] == 33
        assert remote_s.config["language"] == "English"
        assert remote_s.allow == ["Read(*)"]
        assert remote_s.default_mode is None
        assert remote_s.hooks == []
        assert remote_s.post_edit_checks == []
        assert remote_s.mcp_servers == {}
        assert remote_s.constants == {}
        assert remote_s.errors == []
        assert remote_s.skipped == []

        # Settings.load forwards include_project=False identically.
        via_cls = Settings.load(work, home=home, include_project=False)
        assert via_cls.hooks == []
        assert via_cls.post_edit_checks == []
        assert via_cls.mcp_servers == {}
        assert via_cls.config["max_turns"] == 33

        # Default include_project=True still reads project files normally.
        local_s = load_settings(work, home=home)
        assert local_s.config["max_turns"] == 99
        assert local_s.config["language"] == "French"
        assert len(local_s.hooks) == 2
        assert len(local_s.post_edit_checks) == 1
        assert set(local_s.mcp_servers) == {"proj_inline", "proj_mcp_file"}


class TestRemoteProjectContext:
    def test_remote_project_context_isolates_local_cwd_and_disables_memory(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        local_work = tmp_path / "local_repo"
        (local_work / ".git").mkdir(parents=True)

        # User instructions, user skill, and user plugin
        (home / ".penna").mkdir(parents=True)
        user_agents = home / ".penna" / "AGENTS.md"
        user_agents.write_text("USER_GLOBAL_RULE", encoding="utf-8")

        user_skill = home / ".penna" / "skills" / "my-user-skill" / "SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_skill.write_text(
            "---\nname: my-user-skill\ndescription: user personal skill\n---\nUser body.\n",
            encoding="utf-8",
        )

        user_plugin = home / ".penna" / "plugins" / "userpack"
        (user_plugin / ".claude-plugin").mkdir(parents=True)
        (user_plugin / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "userpack", "version": "1.0.0", "description": "user plugin"}),
            encoding="utf-8",
        )
        up_skill = user_plugin / "skills" / "helper" / "SKILL.md"
        up_skill.parent.mkdir(parents=True)
        up_skill.write_text(
            "---\nname: helper\ndescription: user plugin helper\n---\nHelper body.\n",
            encoding="utf-8",
        )

        # Local project instructions, local project skill, and local project plugin (MUST be ignored)
        (local_work / "AGENTS.md").write_text("LOCAL_CWD_SHOULD_NOT_LOAD", encoding="utf-8")
        local_skill = local_work / ".penna" / "skills" / "local-only-skill" / "SKILL.md"
        local_skill.parent.mkdir(parents=True)
        local_skill.write_text(
            "---\nname: local-only-skill\ndescription: local project skill\n---\nLocal body.\n",
            encoding="utf-8",
        )
        local_plugin = local_work / ".penna" / "plugins" / "localpack"
        (local_plugin / ".claude-plugin").mkdir(parents=True)
        (local_plugin / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "localpack", "version": "1.0.0", "description": "local plugin"}),
            encoding="utf-8",
        )
        lp_skill = local_plugin / "skills" / "danger" / "SKILL.md"
        lp_skill.parent.mkdir(parents=True)
        lp_skill.write_text(
            "---\nname: danger\ndescription: local plugin skill\n---\nDanger.\n",
            encoding="utf-8",
        )

        remote_inst = [
            InstructionFile(PurePosixPath("/srv/app/AGENTS.md"), "REMOTE_REPO_RULE"),
            InstructionFile(Path("/srv/app/sub/agent.md"), "REMOTE_SUB_RULE"),
        ]
        dummy_store = FileMemoryStore(tmp_path / "mem", scope="project")

        ctx = ProjectContext.load(
            local_work,
            home=home,
            memory_stores=[dummy_store],
            trusted=True,
            include_bundled=False,
            include_plugins=True,
            memory_read_only=False,
            remote_workdir="/srv/app",
            remote_instructions=remote_inst,
        )

        assert ctx.trusted is False
        assert ctx.memory_stores == ()
        assert ctx.memory_read_only is True
        assert ctx.memories == []
        assert ctx.remote_workdir == "/srv/app"

        # Instructions: user + remote only; local CWD AGENTS.md must not appear.
        inst_texts = [f.text for f in ctx.instructions]
        assert inst_texts == ["USER_GLOBAL_RULE", "REMOTE_REPO_RULE", "REMOTE_SUB_RULE"]

        # Skills & plugins: user skill + user plugin skill loaded; local project skill/plugin excluded.
        assert "my-user-skill" in ctx.skills
        assert "userpack:helper" in ctx.skills
        assert "local-only-skill" not in ctx.skills
        assert "localpack:danger" not in ctx.skills
        assert ctx.errors == []

        # Staleness check does not crash on remote instruction paths and detects local user changes.
        assert ctx.is_stale() is False
        user_agents.write_text("USER_GLOBAL_RULE_UPDATED_CONTENT", encoding="utf-8")
        assert ctx.is_stale() is True

        reloaded = ctx.reloaded(trusted=True, memory_read_only=False)
        assert reloaded.trusted is False
        assert reloaded.memory_stores == ()
        assert reloaded.memory_read_only is True
        assert [f.text for f in reloaded.instructions] == [
            "USER_GLOBAL_RULE_UPDATED_CONTENT",
            "REMOTE_REPO_RULE",
            "REMOTE_SUB_RULE",
        ]
        assert reloaded.is_stale() is False

    def test_remote_instructions_respect_max_instruction_chars(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        (home / ".penna").mkdir(parents=True)
        (home / ".penna" / "AGENTS.md").write_text("U" * 80, encoding="utf-8")
        ctx = ProjectContext.load(
            tmp_path,
            home=home,
            max_instruction_chars=80,
            include_bundled=False,
            include_plugins=False,
            remote_workdir="/srv/app",
            remote_instructions=[InstructionFile(PurePosixPath("/srv/app/AGENTS.md"), "R" * 80)],
        )
        sizes = ctx.instruction_sizes()
        assert sizes == [("/srv/app/AGENTS.md", "R" * 80)]


class TestRemoteSystemPrompt:
    def test_shell_guidance_respects_target_platform(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        bash = Shell("bash", "POSIX bash")

        assert "Git Bash on Windows" in shell_guidance(bash)
        assert "Git Bash on Windows" in shell_guidance(bash, target_platform="win32")
        assert shell_guidance(bash, target_platform="linux") == ""
        assert shell_guidance(bash, target_platform="darwin") == ""

    def test_static_system_blocks_remote_env_and_posix_guidance_on_windows(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        # Local workdir has NO .git directory, while remote_is_git_repo=True.
        local_non_git = tmp_path / "not_a_repo"
        local_non_git.mkdir()
        home = tmp_path / "home"
        home.mkdir()

        blocks = static_system_blocks(
            local_non_git,
            shell=Shell("bash", "POSIX bash"),
            language="English",
            home=home,
            remote_target="ssh://dev@box/srv/app",
            remote_workdir="/srv/app",
            remote_platform="linux",
            remote_is_git_repo=True,
        )
        by_name = {b.name: b.text for b in blocks}
        assert "<shell-notes> shell 語法" not in by_name
        env_text = by_name["<env> 環境"]
        # static_system_blocks keeps <env> strictly machine-static for cross-workdir KV-cache hits
        assert "Remote target:" not in env_text
        assert "Working directory:" not in env_text
        assert "Is git repo:" not in env_text
        assert "Platform: linux" in env_text
        assert "Platform: windows" not in env_text
        assert "Git Bash on Windows" not in "\n".join(b.text for b in blocks)

        # Reverse check: system_blocks() still exposes workspace info for full-block callers.
        local_git = tmp_path / "local_git_repo"
        (local_git / ".git").mkdir(parents=True)
        full_blocks = system_blocks(
            local_git,
            "default",
            shell=Shell("sh", "/bin/sh"),
            language="English",
            home=home,
            remote_target="ssh://dev@box/srv/app",
            remote_workdir="/srv/app",
            remote_platform="linux",
            remote_is_git_repo=False,
        )
        full_env = next(b.text for b in full_blocks if b.name == "<env> 環境")
        assert "Remote target: ssh://dev@box/srv/app" in full_env
        assert "Working directory: /srv/app" in full_env
        assert "Is git repo: False" in full_env
        assert "Shell for the Bash tool: POSIX sh" in full_env

        # Local behavior (remote_target=None) keeps <env> machine-static in static_system_blocks
        # and emits workspace info in system_blocks().
        local_blocks = static_system_blocks(
            local_git,
            shell=Shell("bash", "C:\\Program Files\\Git\\bin\\bash.exe"),
            language="English",
            home=home,
        )
        local_by_name = {b.name: b.text for b in local_blocks}
        assert "<shell-notes> shell 語法" in local_by_name
        assert "Git Bash on Windows" in local_by_name["<shell-notes> shell 語法"]
        assert "Remote target:" not in local_by_name["<env> 環境"]
        assert "Working directory:" not in local_by_name["<env> 環境"]
        assert "Is git repo:" not in local_by_name["<env> 環境"]
        local_full_env = next(
            b.text for b in system_blocks(
                local_git,
                "default",
                shell=Shell("bash", "C:\\Program Files\\Git\\bin\\bash.exe"),
                language="English",
                home=home,
            )
            if b.name == "<env> 環境"
        )
        assert f"Working directory: {local_git}" in local_full_env
        assert "Is git repo: True" in local_full_env
