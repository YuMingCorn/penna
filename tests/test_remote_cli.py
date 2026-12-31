"""Tests for ADR 0011 remote SSH CLI wiring, build isolation, shell escape, and UI surfaces."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import default_args, parse_args, validate_cli_args
from penna.cli.banner import welcome
from penna.cli.commands import App
from penna.cli.commands.model_ops import register_node
from penna.cli.commands.plugins_cmd import _reload_plugins_live, cmd_plugins
from penna.cli.commands.registry import effective_sources, settings_reload_inputs
from penna.cli.commands.rewind_cmd import cmd_rewind
from penna.cli.commands.session_cmd import cmd_diff, cmd_init, cmd_new, cmd_sessions, cmd_worktrees
from penna.cli.commands.settings_cmd import cmd_settings, constant_resolutions
from penna.cli.completion import make_completer
from penna.cli.render.primitives import is_diagnostic_warning
from penna.cli.render.renderer import Renderer
from penna.cli.render.status import status_line
from penna.cli.render.tools import fmt_tool_args, render_approval_preview, shorten_path
from penna.cli.shell_escape import run_user_shell
from penna.cli.trust_gate import ensure_remote_workspace_trust, ensure_workspace_trust
from penna.cli.views import status_view
from penna.config.primitives import USER_CONFIG_DIR_ENV
from penna.context.config import user_project_dir
from penna.context.project import InstructionFile
from penna.model.pool import ModelNodeConfig
from penna.permission.checkpoint import NOT_GIT
from penna.permission.trust import Trust, TrustStore
from penna.tools.remote import (
    LOCAL_LOOPBACK_ARGS,
    RemoteConnectionError,
    RemoteWorkspace,
    RemoteWorktreeManager,
)
from penna.utils import events as ev
from penna.utils.remote import RemoteTarget, normalize_remote_posix, parse_ssh_target


def _console(width: int = 100) -> Console:
    return Console(record=True, width=width, highlight=False, force_terminal=False)


def _loopback_factory(remote_dir: Path):
    posix_dir = remote_dir.resolve().as_posix()

    def _factory(_target: RemoteTarget) -> list[str]:
        return [sys.executable, *LOCAL_LOOPBACK_ARGS]

    return posix_dir, _factory


async def _connect_loopback(remote_dir: Path) -> tuple[RemoteWorkspace, list[InstructionFile]]:
    posix_dir, factory = _loopback_factory(remote_dir)
    target = parse_ssh_target(f"dev@loopback:{posix_dir}")
    remote = RemoteWorkspace(target, command_factory=factory)
    await remote.connect()
    raw = await remote.read_instruction_files()
    instructions = [InstructionFile(path=PurePosixPath(p), text=text) for p, text in raw]
    return remote, instructions


# ---------------------------------------------------------------------------
# 1. Argument parsing & validation
# ---------------------------------------------------------------------------


def test_parse_args_and_default_args_ssh() -> None:
    ns_default = default_args()
    assert ns_default.ssh is None

    ns_scp = parse_args(["--ssh", "alice@prod:/srv/app"])
    assert ns_scp.ssh == "alice@prod:/srv/app"
    assert validate_cli_args(ns_scp) is None

    ns_uri = parse_args(["--ssh", "ssh://alice@prod:2222/srv/app"])
    assert ns_uri.ssh == "ssh://alice@prod:2222/srv/app"
    assert validate_cli_args(ns_uri) is None


def test_validate_cli_args_ssh_errors_and_workdir_handling() -> None:
    # Leading '-' host injection rejected both via --ssh=... and separate argv token
    bad_host = parse_args(["--ssh=-oProxyCommand=evil"])
    err = validate_cli_args(bad_host)
    assert err is not None
    assert err[0] == 2
    assert err[2] == "invalid_args"

    with pytest.raises(SystemExit) as exc_info:
        parse_args(["--ssh", "-oProxyCommand=evil"])
    assert exc_info.value.code == 2

    # --workdir combined with --ssh host skips local existence check
    combined = parse_args(["--ssh", "prod", "--workdir", "/nonexistent/remote/posix/repo"])
    assert validate_cli_args(combined) is None

    # Conflicting --ssh path and --workdir rejected
    conflict = parse_args(["--ssh", "prod:/srv/a", "--workdir", "/srv/b"])
    err_conflict = validate_cli_args(conflict)
    assert err_conflict is not None
    assert err_conflict[0] == 2
    assert err_conflict[2] == "invalid_args"

    # --init combined with --ssh rejected
    init_conflict = parse_args(["--init", "--ssh", "prod:/srv/a"])
    err_init = validate_cli_args(init_conflict)
    assert err_init is not None
    assert err_init[0] == 2
    assert err_init[2] == "invalid_args"


# ---------------------------------------------------------------------------
# 2. Remote build() isolation with real local-loopback RemoteWorkspace
# ---------------------------------------------------------------------------


def test_build_remote_isolates_local_project_and_wires_remote_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    local_cwd = tmp_path / "local_cwd"
    remote_dir = tmp_path / "remote_repo"
    penna_home.mkdir()
    local_cwd.mkdir()
    remote_dir.mkdir()

    # Poison local CWD with project .penna/settings.json & .env that must NOT be loaded.
    local_penna = local_cwd / ".penna"
    local_penna.mkdir()
    (local_penna / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo LOCAL_HOOK_SHOULD_NOT_LOAD"}]}
                    ]
                },
                "mcpServers": {
                    "local_poison_mcp": {"command": "echo", "args": ["nope"]}
                },
                "postEditChecks": [
                    {"glob": "*.py", "command": "echo LOCAL_CHECK_SHOULD_NOT_LOAD"}
                ],
            }
        ),
        encoding="utf-8",
    )
    (local_cwd / ".env").write_text("PENNA_POISON_FROM_LOCAL_CWD=1\n", encoding="utf-8")

    # Place remote AGENTS.md in the remote workspace.
    (remote_dir / "AGENTS.md").write_text("Remote repo rule: always run pytest.\n", encoding="utf-8")

    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))
    monkeypatch.chdir(local_cwd)

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            console = _console()
            agent, cfg = build(args, console, remote=remote, remote_instructions=instructions)
            try:
                assert agent.services.remote is remote
                assert agent.services.sandbox_policy is None
                assert agent.services.sandbox_status is not None
                assert agent.services.sandbox_status.label() == "none (remote-ssh)"
                assert agent.services.permissions.is_hard_sandbox() is False
                assert agent.services.permissions.local_settings is None

                assert agent.scope.session.workspace_key == remote.canonical_uri
                expected_proj_dir = user_project_dir(remote.canonical_uri)
                assert agent.scope.session.layout.sessions_root == expected_proj_dir
                assert agent.scope.session.path == expected_proj_dir / agent.scope.session.id / "session.jsonl"

                assert agent.services.checkpoints is not None
                assert agent.services.checkpoints.is_git() is False
                rewind_res = agent.services.checkpoints.restore()
                assert rewind_res.problem == NOT_GIT
                assert "ADR 0011" in rewind_res.detail or "remote SSH" in rewind_res.detail

                assert agent.services.project is not None
                assert agent.services.project.memory_stores == ()
                assert agent.config.memory_read_only is True
                assert isinstance(agent.services.worktrees, RemoteWorktreeManager)

                # Local CWD hooks, MCP servers, and postEditChecks were NOT loaded.
                assert [s for s in agent.services.hooks.specs if s.kind != "python"] == []
                assert all(s.event != "after_edit" for s in agent.services.hooks.specs)
                assert agent.services.mcp is not None
                assert "local_poison_mcp" not in agent.services.mcp.configs

                # Remote AGENTS.md instruction file IS loaded read-only.
                inst_texts = [f.text for f in agent.services.project.instructions]
                assert any("Remote repo rule: always run pytest." in t for t in inst_texts)

                # Tasks live under local user_project_dir keyed by canonical URI, not local CWD.
                assert agent.services.tasks is not None
                assert agent.services.tasks.root.is_relative_to(expected_proj_dir)
                assert not agent.services.tasks.root.is_relative_to(local_cwd)

                # Session commands & status_view propagate remote workspace_key / remote target cleanly.
                app = App(console=console, agent=agent, renderer=None, cfg=cfg)
                cmd_worktrees(app, "")
                cmd_sessions(app, "")
                await cmd_new(app, "")
                assert agent.scope.session.workspace_key == remote.canonical_uri
                assert agent.scope.session.layout.sessions_root == expected_proj_dir
                assert agent.scope.session.path == expected_proj_dir / agent.scope.session.id / "session.jsonl"

                status_renderables = status_view(app, console)
                status_con = _console()
                for item in status_renderables:
                    status_con.print(item)
                status_text = status_con.export_text()
                assert "dev@loopback" in status_text
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Shell escape (!cmd) over real local-loopback RemoteWorkspace
# ---------------------------------------------------------------------------


def test_run_user_shell_remote_executes_and_records_wal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    remote_dir = tmp_path / "remote_shell"
    penna_home.mkdir()
    remote_dir.mkdir()
    (remote_dir / "marker.txt").write_text("remote-shell-ok\n", encoding="utf-8")
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            console = _console()
            agent, cfg = build(args, console, remote=remote, remote_instructions=instructions)
            try:
                app = App(console=console, agent=agent, renderer=None, cfg=cfg)
                cmd = f'{sys.executable} -c "print(open(\'marker.txt\').read().strip())"'
                res = await run_user_shell(cmd, app)
                assert res.exit_code == 0
                assert res.cancelled is False
                assert "remote-shell-ok" in res.output

                wal_block = agent.scope.session.take_user_shell_context()
                assert "<user-shell-command>" in wal_block
                assert "remote-shell-ok" in wal_block
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())


def test_run_user_shell_remote_connection_error_returns_clean_result() -> None:
    class _BrokenRemote:
        async def run_bash(self, *_args: object, **_kwargs: object) -> object:
            raise RemoteConnectionError("ssh pipe broken")

    recorded: list[str] = []
    fake_agent = SimpleNamespace(
        scope=SimpleNamespace(
            workdir=Path("."),
            session=SimpleNamespace(record_user_shell=recorded.append),
        ),
        services=SimpleNamespace(remote=_BrokenRemote(), child_env=None),
        lead_model=None,
    )
    console = _console()
    app = App(console=console, agent=fake_agent, renderer=None, cfg=SimpleNamespace())

    res = asyncio.run(run_user_shell("echo hi", app))
    assert res.exit_code == 1
    assert res.cancelled is False
    assert "Error:" in res.output
    assert "ssh pipe broken" in res.output
    assert len(recorded) == 1


# ---------------------------------------------------------------------------
# 4. Status line, welcome banner, diagnostic warnings, approval preview
# ---------------------------------------------------------------------------


def test_status_line_preserves_remote_badge_under_tight_width() -> None:
    con = _console(width=32)
    bar = status_line(
        con,
        task_bits=None,
        usage={"prompt_tokens": 12000, "completion_tokens": 4000, "turns": 5},
        ctx_tokens=30000,
        window=128000,
        mode="default",
        remote="ssh:prod",
    )
    assert "ssh:prod" in bar.plain
    assert bar.cell_len <= 32


def test_welcome_banner_displays_remote_and_remote_ssh_sandbox() -> None:
    con = _console(width=100)
    renderable = welcome(
        encoding="utf-8",
        version="0.1.0",
        model="gpt-5",
        base_url="https://api.example.com/v1",
        workdir="/srv/app",
        mode="default",
        shell="bash",
        session_id="20260101-abc",
        sandbox="none (remote-ssh)",
        remote="dev@prod:/srv/app",
    )
    con.print(renderable)
    out = con.export_text()
    assert "dev@prod:/srv/app" in out
    assert "/srv/app" in out
    assert "none (remote-ssh)" in out


def test_diagnostic_warning_matches_ssh_reconnect_tokens() -> None:
    assert is_diagnostic_warning("SSH connection dropped; reconnecting on next tool call")
    assert is_diagnostic_warning("遠端連線斷線，嘗試重連中")


def test_render_approval_preview_remote_never_reads_local_file(tmp_path: Path) -> None:
    secret_local = tmp_path / "target.txt"
    secret_local.write_text("LOCAL_ONLY_SECRET_CONTENT\n", encoding="utf-8")

    con = _console(width=100)
    req = ev.PermissionRequest(
        agent="lead",
        tool_call_id="tc1",
        tool="Edit",
        args={"file_path": "target.txt", "old_string": "LOCAL_ONLY_SECRET_CONTENT", "new_string": "REPLACED"},
        reason="edit remote file",
    )
    render_approval_preview(con, req, workdir=tmp_path, is_remote=True)
    rendered = con.export_text()
    # Remote approval preview must fall back to raw arg summary without reading local diff hunks
    assert "@@" not in rendered


# ---------------------------------------------------------------------------
# 5. Completion & remote workspace trust gate
# ---------------------------------------------------------------------------


def test_make_completer_remote_suppresses_local_at_completions(tmp_path: Path) -> None:
    (tmp_path / "local_secret.py").write_text("x = 1\n", encoding="utf-8")
    commands = [("/help", "help"), ("/status", "status")]

    comp_remote = make_completer(commands, tmp_path, is_remote=True)
    at_doc = Document("@loc")
    assert list(comp_remote.get_completions(at_doc, CompleteEvent())) == []

    # Slash commands still complete normally
    slash_doc = Document("/st")
    slash_hits = [c.text for c in comp_remote.get_completions(slash_doc, CompleteEvent())]
    assert "/status" in slash_hits

    comp_callable = make_completer(commands, tmp_path, is_remote=lambda: True)
    assert list(comp_callable.get_completions(at_doc, CompleteEvent())) == []


def test_ensure_remote_workspace_trust_uses_canonical_ssh_uri(tmp_path: Path) -> None:
    store = TrustStore(tmp_path / "trust.json")
    con = _console()
    uri = "ssh://alice@prod:2222/srv/app/"

    # Non-interactive without --trust returns RESTRICTED without touching local FS
    dec = ensure_remote_workspace_trust(uri, con, store=store, interactive=False)
    assert dec.trust is Trust.RESTRICTED

    # Interactive choice "1" persists canonical ssh:// URI
    dec_yes = ensure_workspace_trust(
        uri, con, store=store, interactive=True, input_fn=lambda: "1"
    )
    assert dec_yes.trust is Trust.REMEMBERED
    assert store.is_trusted("ssh://alice@prod:2222/srv/app")

    # Subsequent check remembers trust
    dec_again = ensure_remote_workspace_trust(
        "ssh://alice@prod:2222/srv/app", con, store=store, interactive=False
    )
    assert dec_again.trust is Trust.REMEMBERED


# ---------------------------------------------------------------------------
# 6. Regression tests for ADR 0011 CLI audit fixes (P1 #5, P1 #6, P2 #2/#4/#5)
# ---------------------------------------------------------------------------


def test_build_remote_uses_remote_bash_schema_and_omits_local_symbol_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    remote_dir = tmp_path / "remote_tools"
    penna_home.mkdir()
    remote_dir.mkdir()
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            agent, _cfg = build(args, _console(), remote=remote, remote_instructions=instructions)
            try:
                tool_names = set(agent.scope.tools.names())
                assert "SymbolOutline" not in tool_names
                assert "RepoMap" not in tool_names

                bash_tool = agent.scope.tools.get("Bash")
                assert bash_tool is not None
                assert "remote SSH workspace" in bash_tool.description
                assert "remote POSIX shell" in bash_tool.description
                assert "disabled on remote SSH targets" in bash_tool.description
                assert "PowerShell" not in bash_tool.description
                assert "Windows" not in bash_tool.description
                bg_desc = str(bash_tool.parameters.get("properties", {}).get("run_in_background", {}).get("description", ""))
                assert "disabled" in bg_desc.lower()
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())


def test_remote_cmd_init_and_cmd_diff_operate_on_remote_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    remote_dir = tmp_path / "remote_git_repo"
    penna_home.mkdir()
    remote_dir.mkdir()
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))

    # Initialize a real git repo in remote_dir with one tracked file and an uncommitted change.
    subprocess.run(["git", "init"], cwd=str(remote_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(remote_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(remote_dir), check=True, capture_output=True)
    tracked = remote_dir / "app.py"
    tracked.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(remote_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(remote_dir), check=True, capture_output=True)
    tracked.write_text("print('v1')\nprint('REMOTE_DIFF_MARKER')\n", encoding="utf-8")

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            agent, cfg = build(args, _console(), remote=remote, remote_instructions=instructions)
            try:
                local_proj_dir = user_project_dir(remote.canonical_uri)
                # Put a decoy AGENTS.md in the local user_project_dir: cmd_init must ignore it!
                (local_proj_dir / "AGENTS.md").write_text("LOCAL DECOY\n", encoding="utf-8")

                expected_remote_agents = normalize_remote_posix(remote.cwd, "AGENTS.md")

                # 1) /init when remote AGENTS.md does NOT exist yet
                con_create = _console()
                app_create = App(console=con_create, agent=agent, renderer=None, cfg=cfg)
                res_create = await cmd_init(app_create, "")
                assert res_create.error is False
                assert expected_remote_agents in res_create.run_prompt
                assert "create " in res_create.run_prompt
                assert "already exists" not in res_create.run_prompt
                assert str(local_proj_dir) not in res_create.run_prompt
                assert str(local_proj_dir) not in con_create.export_text()

                # 2) /init when remote AGENTS.md DOES exist
                (remote_dir / "AGENTS.md").write_text("# Remote Agents\n", encoding="utf-8")
                con_exists = _console()
                app_exists = App(console=con_exists, agent=agent, renderer=None, cfg=cfg)
                res_exists = await cmd_init(app_exists, "")
                assert res_exists.error is False
                assert f"{expected_remote_agents} already exists" in res_exists.run_prompt
                assert str(local_proj_dir) not in res_exists.run_prompt

                # 3) /diff runs git diff on remote_dir, NOT local_proj_dir
                con_diff = _console()
                app_diff = App(console=con_diff, agent=agent, renderer=None, cfg=cfg)
                await cmd_diff(app_diff, "")
                diff_out = con_diff.export_text()
                assert "REMOTE_DIFF_MARKER" in diff_out

                # 4) /diff stat runs git diff --stat on remote_dir
                con_stat = _console()
                app_stat = App(console=con_stat, agent=agent, renderer=None, cfg=cfg)
                await cmd_diff(app_stat, "stat")
                stat_out = con_stat.export_text()
                assert "app.py" in stat_out
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())


def test_remote_settings_never_read_or_write_local_project_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    remote_dir = tmp_path / "remote_cfg"
    penna_home.mkdir()
    remote_dir.mkdir()
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            agent, cfg = build(args, _console(), remote=remote, remote_instructions=instructions)
            try:
                local_proj_penna = user_project_dir(remote.canonical_uri) / ".penna"
                local_proj_penna.mkdir(parents=True, exist_ok=True)
                poison_settings = local_proj_penna / "settings.json"
                poison_settings.write_text(
                    json.dumps(
                        {
                            "config": {"max_turns": 77},
                            "constants": {"ARG_PREVIEW_CHARS": 999},
                            "skillPaths": [str(tmp_path / "poison_skills")],
                        }
                    ),
                    encoding="utf-8",
                )

                con = _console()
                app = App(console=con, agent=agent, renderer=None, cfg=cfg)

                # effective_sources, constant_resolutions, settings_reload_inputs, /config reload, and plugins ignore project file
                sources = effective_sources(app)
                assert sources["max_turns"].source != "project"
                assert sources["max_turns"].value != 77

                const_res, _ = constant_resolutions(app)
                assert const_res["ARG_PREVIEW_CHARS"].source != "project"
                assert const_res["ARG_PREVIEW_CHARS"].value != 999

                reloaded_inputs = settings_reload_inputs(agent.services.project)
                assert reloaded_inputs is not None
                assert all("poison_skills" not in str(p) for p in reloaded_inputs[0])

                reload_res = await cmd_settings(app, "reload")
                assert reload_res is not None
                assert agent.config.max_turns != 77

                _reload_plugins_live(app)
                assert agent.services.project is not None
                assert all("poison_skills" not in str(p) for p in agent.services.project.skill_paths)

                # Explicit project/local scope mutations are rejected cleanly on remote sessions
                con_err = _console()
                app_err = App(console=con_err, agent=agent, renderer=None, cfg=cfg)
                r1 = await cmd_settings(app_err, "--scope project")
                assert r1 is not None and r1.error is True

                r2 = await cmd_settings(app_err, "set max_turns 42 --scope project")
                assert r2 is not None and r2.error is True

                r3 = await cmd_settings(app_err, "set max_turns 42 --scope local")
                assert r3 is not None and r3.error is True
                assert not (local_proj_penna / "settings.local.json").exists()

                r4 = await cmd_settings(app_err, "reset max_turns --scope project")
                assert r4 is not None and r4.error is True

                await register_node(
                    app_err,
                    "project",
                    ModelNodeConfig(name="poison_node", base_url="http://127.0.0.1:9999/v1", model="x"),
                )
                assert "poison_node" not in agent.services.model_pool.configs

                r5 = await cmd_plugins(app_err, "add dummy_src --scope project")
                assert r5.error is True

                err_text = con_err.export_text()
                assert "remote SSH targets in v1" in err_text
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())


def test_remote_shorten_path_and_renderer_never_resolve_local_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_resolve(self: Path, strict: bool = False) -> Path:
        raise AssertionError(f"Path.resolve should not be called in remote mode: {self!r}")

    def _forbid_home(cls: type[Path]) -> Path:
        raise AssertionError("Path.home should not be called in remote mode")

    monkeypatch.setattr(Path, "resolve", _forbid_resolve)
    monkeypatch.setattr(Path, "home", classmethod(_forbid_home))

    assert shorten_path("/etc/hosts", tmp_path, is_remote=True) == "/etc/hosts"
    assert shorten_path("/home/alice/app.py", tmp_path, is_remote=True) == "/home/alice/app.py"
    assert shorten_path("/srv/app/src/main.py", tmp_path, is_remote=True, remote_cwd="/srv/app") == "src/main.py"
    assert shorten_path("/srv/app", tmp_path, is_remote=True, remote_cwd="/srv/app") == "."
    assert shorten_path("/srv/app2/x.py", tmp_path, is_remote=True, remote_cwd="/srv/app") == "/srv/app2/x.py"
    assert shorten_path("relative/file.py", tmp_path, is_remote=True, remote_cwd="/srv/app") == "relative/file.py"

    assert (
        fmt_tool_args("Read", {"file_path": "/etc/hosts", "offset": 1, "limit": 10}, workdir=tmp_path, is_remote=True)
        == "/etc/hosts:1-10"
    )
    assert (
        fmt_tool_args(
            "Grep",
            {"pattern": "root", "path": "/srv/app/config"},
            workdir=tmp_path,
            is_remote=True,
            remote_cwd="/srv/app",
        )
        == "root in config"
    )

    con = _console()
    renderer = Renderer(con, workdir=tmp_path, is_remote=True, remote_cwd="/srv/app")
    renderer.handle(ev.ToolCall(id="tc1", name="Read", args={"file_path": "/etc/hosts"}))
    renderer.handle(ev.ToolCall(id="tc2", name="Read", args={"file_path": "/home/alice/app.py"}))
    renderer.handle(ev.ToolCall(id="tc3", name="Read", args={"file_path": "/srv/app/src/main.py"}))
    rendered = con.export_text()
    assert "/etc/hosts" in rendered
    assert "/home/alice/app.py" in rendered
    assert "src/main.py" in rendered


def test_remote_rewind_prints_disabled_reason_in_non_tty_and_tty_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    remote_dir = tmp_path / "remote_rewind"
    penna_home.mkdir()
    remote_dir.mkdir()
    monkeypatch.setenv(USER_CONFIG_DIR_ENV, str(penna_home))

    async def _run() -> None:
        remote, instructions = await _connect_loopback(remote_dir)
        try:
            args = parse_args(["--ssh", f"dev@loopback:{remote_dir.as_posix()}"])
            agent, cfg = build(args, _console(), remote=remote, remote_instructions=instructions)
            try:
                assert agent.services.checkpoints is not None
                reason = agent.services.checkpoints.disabled_reason
                assert reason

                # 1) Non-TTY /rewind (no args)
                con_empty = _console()
                app_empty = App(console=con_empty, agent=agent, renderer=None, cfg=cfg)
                await cmd_rewind(app_empty, "")
                out_empty = con_empty.export_text()
                assert reason in out_empty
                assert "工作目錄不是 git repo" not in out_empty

                # 2) Non-TTY /rewind latest
                con_latest = _console()
                app_latest = App(console=con_latest, agent=agent, renderer=None, cfg=cfg)
                await cmd_rewind(app_latest, "latest")
                out_latest = con_latest.export_text()
                assert reason in out_latest
                assert "工作目錄不是 git repo" not in out_latest

                # 3) Interactive TTY /rewind with no conversation turns
                class _FakeTtyLayer:
                    is_interactive_tty = True

                    def __init__(self, answers: list[str]) -> None:
                        self._answers = iter(answers)

                    async def ask_choice(self, _prompt: str, _choices: object, **_kwargs: object) -> str:
                        return next(self._answers, "")

                con_tty_empty = _console()
                app_tty_empty = App(
                    console=con_tty_empty,
                    agent=agent,
                    renderer=None,
                    cfg=cfg,
                    input_layer=_FakeTtyLayer([]),
                )
                await cmd_rewind(app_tty_empty, "")
                out_tty_empty = con_tty_empty.export_text()
                assert reason in out_tty_empty
                assert "工作目錄不是 git repo" not in out_tty_empty

                # 4) Interactive TTY /rewind with user turns allows conversation-only rewind while showing disabled reason
                agent.scope.session.append({"role": "user", "content": "first remote prompt"})
                agent.scope.session.append({"role": "assistant", "content": "first remote reply"})
                con_tty_turns = _console()
                app_tty_turns = App(
                    console=con_tty_turns,
                    agent=agent,
                    renderer=None,
                    cfg=cfg,
                    input_layer=_FakeTtyLayer(["1", "c"]),
                )
                await cmd_rewind(app_tty_turns, "")
                out_tty_turns = con_tty_turns.export_text()
                assert reason in out_tty_turns
                assert "工作目錄不是 git repo" not in out_tty_turns
                assert len(agent.scope.session.messages) == 0
            finally:
                agent.scope.session.close()
                await agent.services.aclose()
        finally:
            await remote.aclose()

    asyncio.run(_run())
