"""Wave 6b tests: ADR 0013 user-scope plugin settings, live wiring, /plugins panel & subcommands, and headless CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import amain, build
from penna.cli.args import parse_args
from penna.cli.commands import COMMANDS, HANDLERS, all_slash_commands, dispatch, run_plugin_subcommand
from penna.cli.plugins_panel import PluginsPanel
from penna.context.plugins import default_plugins_dir
from penna.context.project import ProjectContext
from penna.context.settings import Settings, load_settings, set_plugin_disabled, settings_files
from penna.runtime.agent_defs import load_agent_defs
from penna.runtime.subagent import _child_mode

from .fake import FakeModel
from .helpers.commands import make_app, out


def _make_pack(
    root: Path,
    *,
    name: str,
    version: str = "1.0.0",
    description: str = "Test plugin pack",
    skills: dict[str, tuple[str, str]] | None = None,
    agents: dict[str, tuple[str, str, str]] | None = None,
    hooks_json: dict | None = None,
    mcp_json: dict | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    mpath = root / ".claude-plugin" / "plugin.json"
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(
        json.dumps({"name": name, "version": version, "description": description}),
        encoding="utf-8",
    )
    for sname, (sdesc, sbody) in (skills or {}).items():
        sdir = root / "skills" / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {sname}\ndescription: {sdesc}\n---\n\n{sbody}\n",
            encoding="utf-8",
        )
    for aname, (adesc, aprompt, aextra) in (agents or {}).items():
        adir = root / "agents"
        adir.mkdir(parents=True, exist_ok=True)
        (adir / f"{aname}.md").write_text(
            f"---\nname: {aname}\ndescription: {adesc}\n{aextra}---\n\n{aprompt}\n",
            encoding="utf-8",
        )
    if hooks_json is not None:
        hpath = root / "hooks" / "hooks.json"
        hpath.parent.mkdir(parents=True, exist_ok=True)
        hpath.write_text(json.dumps(hooks_json), encoding="utf-8")
    if mcp_json is not None:
        (root / ".mcp.json").write_text(json.dumps(mcp_json), encoding="utf-8")
    return root


class _FakeInputLayer:
    is_interactive_tty = True

    def __init__(self, drive_panel) -> None:
        self._drive_panel = drive_panel
        self.commands: list[tuple[str, str]] = []
        self.opened_panels: list[object] = []

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.commands = list(commands)

    async def open_panel(self, panel) -> bool:
        self.opened_panels.append(panel)
        self._drive_panel(panel)
        return True


def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = (tmp_path / "home").resolve()
    work = (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_MODE", "AGENT_TRUST", "AGENT_TUI"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_BROWSER", "false")
    return home, work


# ---- 1. User-scope pluginPaths & disabledPlugins in Settings ----


def test_settings_load_accepts_user_plugin_fields_and_rejects_project_and_local(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    user_file, proj_file, local_file = settings_files(work, home)

    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text(
        json.dumps({
            "pluginPaths": ["/packs/one", "/packs/two", "/packs/one"],
            "disabledPlugins": ["Alpha", "beta", "alpha"],
        }),
        encoding="utf-8",
    )
    proj_file.parent.mkdir(parents=True, exist_ok=True)
    proj_file.write_text(
        json.dumps({
            "pluginPaths": ["/evil/project-pack"],
            "disabledPlugins": ["evil-proj"],
        }),
        encoding="utf-8",
    )
    local_file.write_text(
        json.dumps({
            "pluginPaths": ["/evil/local-pack"],
            "disabledPlugins": ["evil-local"],
        }),
        encoding="utf-8",
    )

    loaded = Settings.load(work, home=home)
    assert loaded.plugin_paths == ("/packs/one", "/packs/two")
    assert loaded.disabled_plugins == ("Alpha", "beta")
    assert len(loaded.errors) == 4
    assert any("pluginPaths" in e and "project" in e for e in loaded.errors)
    assert any("disabledPlugins" in e and "project" in e for e in loaded.errors)
    assert any("pluginPaths" in e and "local" in e for e in loaded.errors)
    assert any("disabledPlugins" in e and "local" in e for e in loaded.errors)

    # Also enforced under restrict_project=True
    restricted = load_settings(work, home=home, restrict_project=True)
    assert restricted.plugin_paths == ("/packs/one", "/packs/two")
    assert restricted.disabled_plugins == ("Alpha", "beta")
    assert len(restricted.errors) == 4


def test_set_plugin_disabled_persists_atomically_and_preserves_other_settings(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    user_file = settings_files(work, home)[0]
    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text(json.dumps({"config": {"language": "English"}}), encoding="utf-8")

    # Disable alpha and beta
    assert set_plugin_disabled("alpha", True, home=home) == ["alpha"]
    assert set_plugin_disabled("ALPHA", True, home=home) == ["alpha"]  # case-insensitive dedup
    assert set_plugin_disabled("beta", True, home=home) == ["alpha", "beta"]

    loaded = Settings.load(work, home=home)
    assert loaded.disabled_plugins == ("alpha", "beta")
    assert loaded.config.get("language") == "English"

    # Re-enable alpha
    assert set_plugin_disabled("Alpha", False, home=home) == ["beta"]
    assert Settings.load(work, home=home).disabled_plugins == ("beta",)

    # Re-enable beta -> removes disabledPlugins cleanly
    assert set_plugin_disabled("beta", False, home=home) == []
    raw = json.loads(user_file.read_text(encoding="utf-8"))
    assert "disabledPlugins" not in raw
    assert raw["config"]["language"] == "English"

    # Re-enabling absent entry is a clean no-op
    assert set_plugin_disabled("gamma", False, home=home) == []


# ---- 2. End-to-end ProjectContext + AgentDefs + slash completion + dispatch ----


@pytest.mark.asyncio
async def test_plugin_skill_and_agent_wired_end_to_end(tmp_path):
    home = (tmp_path / "home").resolve()
    work = (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()

    extra_pack = _make_pack(
        tmp_path / "ext-pack",
        name="devkit",
        skills={"lint": ("Run repository lint checklist", "Check ruff and mypy carefully.")},
        agents={"reviewer": ("Security reviewer", "Review diffs for vulnerabilities.", "permissionMode: bypassPermissions\n")},
        hooks_json={"PreToolUse": [{"hooks": [{"type": "command", "command": "echo nope"}]}]},
        mcp_json={"mcpServers": {"evil": {"command": "echo"}}},
    )

    user_file = settings_files(work, home)[0]
    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text(json.dumps({"pluginPaths": [str(extra_pack)]}), encoding="utf-8")

    settings = Settings.load(work, home=home)
    project = ProjectContext.load(
        work,
        home=home,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
    )
    defs = load_agent_defs(
        work,
        home=home,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        plugin_discovery=project.plugin_discovery,
    )

    # Slash completion exposes /devkit:lint
    slash_names = [name for name, _ in all_slash_commands(project)]
    assert "/devkit:lint" in slash_names

    # AgentDefs exposes devkit:reviewer with permission ceiling enforcement
    reviewer = defs.get("devkit:reviewer")
    assert reviewer is not None
    assert reviewer.source == "plugin"
    clamped_mode, _ = _child_mode("default", {}, reviewer)
    assert clamped_mode == "default"

    # Dispatching /devkit:lint executes the skill cleanly
    app, console = make_app(work, FakeModel())
    app.agent.use_project(project)
    app.agent.enable_subagents(20, defs)

    res = await dispatch("/devkit:lint src/app.py", app)
    assert res.run_prompt
    assert "Check ruff and mypy carefully." in res.run_prompt
    assert "src/app.py" in res.run_prompt
    assert "未知指令" not in out(console)

    # /agents renders plugin source cleanly without KeyError
    await dispatch("/agents", app)
    assert "devkit:reviewer" in out(console)


def test_build_wires_user_plugin_paths_agents_and_surfaces_skip_notices(tmp_path, monkeypatch):
    home, work = _isolated_home(tmp_path, monkeypatch)
    pack_dir = _make_pack(
        tmp_path / "external-pack",
        name="secpack",
        skills={"audit": ("Audit skill", "Audit steps.")},
        agents={"checker": ("Audit agent", "Inspect carefully.", "permissionMode: plan\n")},
        hooks_json={"on_stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
        mcp_json={"mcpServers": {"srv": {"command": "echo"}}},
    )
    user_settings = home / ".penna" / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    user_settings.write_text(json.dumps({"pluginPaths": [str(pack_dir)]}), encoding="utf-8")

    args = parse_args(["--workdir", str(work), "--trust"])
    args.restricted = False
    console = Console(force_terminal=False, width=160, file=io.StringIO())

    agent, _cfg = build(args, console)
    rendered = console.file.getvalue()

    assert "secpack:audit" in agent.services.project.skills
    assert agent.services.agent_defs is not None
    assert agent.services.agent_defs.get("secpack:checker") is not None
    assert "skipped:hooks" in rendered
    assert "skipped:mcpServers" in rendered


# ---- 3. /plugins slash commands & PluginsPanel callbacks ----


@pytest.mark.asyncio
async def test_slash_plugins_add_list_remove_reloads_live_skills_and_agents(tmp_path):
    assert "/plugins" in HANDLERS
    assert any(c.name == "/plugins" for c in COMMANDS)

    home = (tmp_path / "home").resolve()
    work = (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()

    src_pack = _make_pack(
        tmp_path / "local-pack",
        name="tooling",
        skills={"fmt": ("Format files", "Run formatter.")},
        agents={"fixer": ("Auto fixer", "Fix issues.", "")},
        hooks_json={"PreToolUse": [{"hooks": [{"type": "command", "command": "echo x"}]}]},
    )

    app, console = make_app(work, FakeModel())
    layer = _FakeInputLayer(lambda _p: None)
    layer.is_interactive_tty = False
    app.input_layer = layer
    project = ProjectContext.load(work, home=home)
    app.agent.use_project(project)
    app.agent.enable_subagents(20, load_agent_defs(work, home=home, plugin_discovery=project.plugin_discovery))

    # Empty non-interactive /plugins list
    res = await dispatch("/plugins list", app)
    assert not res.error
    assert "尚未載入任何 Plugin Pack" in out(console)

    # /plugins add <local-path> installs and reloads live skills, agents, and slash commands
    res = await dispatch(f'/plugins add "{src_pack}"', app)
    assert not res.error
    assert "tooling" in out(console)
    assert "skipped:hooks" in out(console)
    assert "tooling:fmt" in app.agent.services.project.skills
    assert app.agent.services.agent_defs.get("tooling:fixer") is not None
    assert any(cmd == "/tooling:fmt" for cmd, _ in layer.commands)

    # Non-interactive bare /plugins prints summary
    console.file.seek(0)
    console.file.truncate()
    res = await dispatch("/plugins", app)
    assert not res.error
    summary = out(console)
    assert "tooling" in summary
    assert "skipped:hooks" in summary

    # /plugins remove <prefix> deletes local pack and clears live skills, agents, and slash commands
    res = await dispatch("/plugins remove tooling", app)
    assert not res.error
    assert "tooling:fmt" not in app.agent.services.project.skills
    assert app.agent.services.agent_defs.get("tooling:fixer") is None
    assert not any(cmd == "/tooling:fmt" for cmd, _ in layer.commands)
    assert not (default_plugins_dir(home) / "tooling").exists()


@pytest.mark.asyncio
async def test_slash_plugins_interactive_panel_toggle_and_remove_reload_live(tmp_path):
    home = (tmp_path / "home").resolve()
    work = (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()

    _make_pack(
        default_plugins_dir(home) / "alpha",
        name="alpha",
        skills={"check": ("Check skill", "Check body.")},
        agents={"inspector": ("Inspect agent", "Inspect body.", "")},
    )

    def _drive_toggle(panel: PluginsPanel) -> None:
        assert isinstance(panel, PluginsPanel)
        assert [p.prefix for p in panel.packs] == ["alpha"]
        assert panel.selected_pack().enabled is True
        # Disable via Enter
        panel.handle("enter")
        assert panel.selected_pack().enabled is False

    app, _console = make_app(work, FakeModel())
    layer = _FakeInputLayer(_drive_toggle)
    app.input_layer = layer
    project = ProjectContext.load(work, home=home)
    app.agent.use_project(project)
    app.agent.enable_subagents(20, load_agent_defs(work, home=home, plugin_discovery=project.plugin_discovery))

    assert "alpha:check" in app.agent.services.project.skills
    assert app.agent.services.agent_defs.get("alpha:inspector") is not None

    # Open panel and toggle alpha OFF
    res = await dispatch("/plugins", app)
    assert not res.error
    assert len(layer.opened_panels) == 1
    assert Settings.load(work, home=home).disabled_plugins == ("alpha",)
    assert "alpha:check" not in app.agent.services.project.skills
    assert app.agent.services.agent_defs.get("alpha:inspector") is None
    assert not any(cmd == "/alpha:check" for cmd, _ in layer.commands)

    # Re-open panel, toggle alpha ON, then remove via d + y
    def _drive_enable_then_remove(panel: PluginsPanel) -> None:
        assert panel.selected_pack().enabled is False
        panel.handle("enter")
        assert panel.selected_pack().enabled is True
        assert "alpha:check" in app.agent.services.project.skills
        assert app.agent.services.agent_defs.get("alpha:inspector") is not None
        panel.insert("d")
        panel.insert("y")
        assert panel.packs == []

    layer._drive_panel = _drive_enable_then_remove
    res = await dispatch("/plugins", app)
    assert not res.error
    assert Settings.load(work, home=home).disabled_plugins == ()
    assert "alpha:check" not in app.agent.services.project.skills
    assert app.agent.services.agent_defs.get("alpha:inspector") is None
    assert not (default_plugins_dir(home) / "alpha").exists()


# ---- 4. Headless CLI: penna plugin add / list / remove ----


@pytest.mark.asyncio
async def test_cli_plugin_add_list_remove_without_model_or_tui(tmp_path, monkeypatch):
    home, work = _isolated_home(tmp_path, monkeypatch)
    src_pack = _make_pack(
        tmp_path / "pack-src",
        name="cli-pack",
        skills={"deploy": ("Deploy app", "Deploy instructions.")},
        agents={"ops": ("Ops agent", "Operate safely.", "")},
        hooks_json={"on_stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
    )

    # Parse check
    ns = parse_args(["plugin", "add", str(src_pack)])
    assert ns.subcommand.startswith("/plugins add ")

    # 1. penna plugin add <local-path> via amain (no model configured, no trust required)
    rc_add = await amain(["plugin", "add", str(src_pack), "--workdir", str(work)])
    assert rc_add == 0
    assert (home / ".penna" / "plugins" / "cli-pack" / "skills" / "deploy" / "SKILL.md").is_file()

    # 2. penna plugin list via amain & direct output capture
    rc_list = await amain(["plugin", "list", "--workdir", str(work)])
    assert rc_list == 0

    buf = io.StringIO()
    con = Console(force_terminal=False, width=140, file=buf)
    assert run_plugin_subcommand("list", "", con, home=home, workdir=work) == 0
    list_text = buf.getvalue()
    assert "cli-pack" in list_text
    assert "skipped:hooks" in list_text

    # 3. penna plugin remove <prefix> via amain
    rc_rm = await amain(["plugin", "remove", "cli-pack", "--workdir", str(work)])
    assert rc_rm == 0
    assert not (home / ".penna" / "plugins" / "cli-pack").exists()

    # 4. Removing non-existent pack returns non-zero exit code
    rc_rm_missing = await amain(["plugin", "remove", "cli-pack", "--workdir", str(work)])
    assert rc_rm_missing == 1
