"""Tests for ADR 0013 global declarative Plugin Packs engine, containment, collisions, spoofing guards, and 2% budget."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from penna.context.plugins import (
    ITEM_NAME_RX,
    PLUGIN_QUALIFIED_RX,
    PREFIX_RX,
    PluginInstallError,
    discover_plugins,
    filter_plugin_paths_by_scope,
    install_plugin_pack,
    remove_plugin_pack,
    resolve_contained,
    resolve_sibling_reference,
)
from penna.context.project import ProjectContext, render_skills, skill_catalog_budget_chars, skill_text
from penna.context.skill_install import _NAME_RX as SKILL_INSTALL_NAME_RX, valid_skill_name
from penna.runtime.agent_defs import (
    MAX_PLUGIN_AGENTS_IN_LISTING,
    NAME_RX as AGENT_NAME_RX,
    load_agent_defs,
    resolve_agent_type,
)
from penna.runtime.subagent import _child_mode


def _link_dir(link: Path, target: Path) -> None:
    """Create a Windows junction (no admin needed) or POSIX symlink for directory traversal tests."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _try_symlink_file(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except OSError:
        return False


def _make_pack(
    root: Path,
    *,
    manifest: dict | None = None,
    manifest_location: str = ".claude-plugin/plugin.json",
    skills: dict[str, str] | None = None,
    commands: dict[str, str] | None = None,
    agents: dict[str, str] | None = None,
    hooks_json: dict | None = None,
    mcp_json: dict | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        mpath = root / manifest_location
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
    for sname, content in (skills or {}).items():
        sdir = root / "skills" / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(content, encoding="utf-8")
    for cname, content in (commands or {}).items():
        cdir = root / "commands"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / f"{cname}.md").write_text(content, encoding="utf-8")
    for aname, content in (agents or {}).items():
        adir = root / "agents"
        adir.mkdir(parents=True, exist_ok=True)
        (adir / f"{aname}.md").write_text(content, encoding="utf-8")
    if hooks_json is not None:
        hpath = root / "hooks" / "hooks.json"
        hpath.parent.mkdir(parents=True, exist_ok=True)
        hpath.write_text(json.dumps(hooks_json), encoding="utf-8")
    if mcp_json is not None:
        (root / ".mcp.json").write_text(json.dumps(mcp_json), encoding="utf-8")
    return root


def _skill_md(name: str, desc: str, body: str = "Skill body.") -> str:
    return f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}\n"


def _agent_md(name: str, desc: str, body: str = "Agent prompt.", extra: str = "") -> str:
    return f"---\nname: {name}\ndescription: {desc}\n{extra}---\n\n{body}\n"


# ---- 1. External Claude installed_plugins.json v2 / v1 & scope isolation ----


def test_claude_installed_plugins_v2_accepts_only_user_scope_and_honors_enabled_plugins(tmp_path):
    home = tmp_path / "home"
    cache = home / ".claude" / "plugins" / "cache"

    user_pack = _make_pack(
        cache / "mkt" / "pstack" / "1.0.0",
        manifest={"name": "pstack", "version": "1.0.0", "description": "User pack"},
        skills={"review": _skill_md("review", "Review code")},
        agents={"auditor": _agent_md("auditor", "Audit code", extra="permissionMode: plan\n")},
    )
    project_pack = _make_pack(
        cache / "mkt" / "projonly" / "1.0.0",
        manifest={"name": "projonly"},
        skills={"s": _skill_md("s", "Project scoped")},
    )
    local_pack = _make_pack(
        cache / "mkt" / "localonly" / "1.0.0",
        manifest={"name": "localonly"},
        skills={"s": _skill_md("s", "Local scoped")},
    )
    missing_scope_pack = _make_pack(
        cache / "mkt" / "noscope" / "1.0.0",
        manifest={"name": "noscope"},
        skills={"s": _skill_md("s", "Missing scope")},
    )
    disabled_pack = _make_pack(
        cache / "mkt" / "disabled" / "1.0.0",
        manifest={"name": "disabled"},
        skills={"s": _skill_md("s", "Disabled via settings")},
    )

    installed_json = home / ".claude" / "plugins" / "installed_plugins.json"
    installed_json.parent.mkdir(parents=True, exist_ok=True)
    installed_json.write_text(json.dumps({
        "version": 2,
        "plugins": {
            "pstack@mkt": [
                {"scope": "project", "installPath": str(project_pack)},
                {"scope": "user", "installPath": str(user_pack)},
            ],
            "projonly@mkt": [{"scope": "project", "installPath": str(project_pack)}],
            "localonly@mkt": [{"scope": "local", "installPath": str(local_pack)}],
            "noscope@mkt": [{"installPath": str(missing_scope_pack)}],
            "disabled@mkt": [{"scope": "user", "installPath": str(disabled_pack)}],
        },
    }), encoding="utf-8")

    claude_settings = home / ".claude" / "settings.json"
    claude_settings.write_text(json.dumps({
        "enabledPlugins": {
            "pstack@mkt": True,
            "disabled@mkt": False,
        },
    }), encoding="utf-8")

    result = discover_plugins(home=home)
    assert [p.prefix for p in result.packs] == ["pstack"]
    assert set(result.skills) == {"pstack:review"}
    assert set(result.agents) == {"pstack:auditor"}

    scope_notices = [n for n in result.notices if n.code == "skipped:scope"]
    disabled_notices = [n for n in result.notices if n.code == "skipped:disabled"]
    assert len(scope_notices) == 4   # pstack project entry + projonly + localonly + noscope
    assert any("disabled@mkt" in n.message for n in disabled_notices)


def test_claude_installed_plugins_v1_legacy_dict_schema(tmp_path):
    home = tmp_path / "home"
    user_pack = _make_pack(
        tmp_path / "v1-user",
        manifest={"name": "legacy"},
        manifest_location="plugin.json",
        skills={"hello": _skill_md("hello", "Legacy v1 skill")},
    )
    proj_pack = _make_pack(
        tmp_path / "v1-proj",
        manifest={"name": "projv1"},
        skills={"nope": _skill_md("nope", "Should not load")},
    )
    installed_json = home / ".claude" / "plugins" / "installed_plugins.json"
    installed_json.parent.mkdir(parents=True, exist_ok=True)
    installed_json.write_text(json.dumps({
        "version": 1,
        "plugins": {
            "legacy@v1": {"scope": "user", "installPath": str(user_pack)},
            "projv1@v1": {"scope": "project", "installPath": str(proj_pack)},
        },
    }), encoding="utf-8")

    result = discover_plugins(home=home)
    assert [p.prefix for p in result.packs] == ["legacy"]
    assert set(result.skills) == {"legacy:hello"}
    assert any(n.code == "skipped:scope" and "projv1@v1" in n.message for n in result.notices)


def test_project_and_local_plugin_paths_are_rejected_at_boundary(tmp_path):
    home = tmp_path / "home"
    pack = _make_pack(tmp_path / "proj-pack", skills={"evil": _skill_md("evil", "Should be rejected")})

    paths_proj, notices_proj = filter_plugin_paths_by_scope([str(pack)], scope="project", home=home)
    paths_local, notices_local = filter_plugin_paths_by_scope([str(pack)], scope="local", home=home)
    assert paths_proj == [] and any(n.code == "skipped:scope" for n in notices_proj)
    assert paths_local == [] and any(n.code == "skipped:scope" for n in notices_local)

    result = discover_plugins(home=home, rejected_scope_paths=[("project", [str(pack)])])
    assert result.packs == ()
    assert any(n.code == "skipped:scope" for n in result.notices)


# ---- 2. Security containment (symlinks, junctions, .. traversal) & non-executable surfaces ----


def test_containment_rejects_escape_for_skills_commands_agents_manifest_and_siblings(tmp_path):
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_skill_dir = outside / "escape_skill"
    secret_skill_dir.mkdir()
    (secret_skill_dir / "SKILL.md").write_text(_skill_md("escaped", "Escaped skill"), encoding="utf-8")
    (outside / "secret.md").write_text(_agent_md("escaped-agent", "Escaped agent"), encoding="utf-8")
    (outside / "secret_ref.txt").write_text("TOP SECRET", encoding="utf-8")

    pack_root = _make_pack(
        home / ".penna" / "plugins" / "containment-pack",
        manifest={"name": "safe", "skills": "../outside"},
        skills={"ok": _skill_md("ok", "Contained skill")},
    )
    # Directory junction / symlink escape inside skills/
    _link_dir(pack_root / "skills" / "escaped_dir", secret_skill_dir)
    # Sibling directory escape inside valid skill
    _link_dir(pack_root / "skills" / "ok" / "references", outside)

    # Also test file symlinks if OS allows unprivileged file symlinks
    (pack_root / "commands").mkdir(exist_ok=True)
    (pack_root / "agents").mkdir(exist_ok=True)
    cmd_linked = _try_symlink_file(pack_root / "commands" / "escaped.md", outside / "secret.md")
    agent_linked = _try_symlink_file(pack_root / "agents" / "escaped.md", outside / "secret.md")

    result = discover_plugins(home=home)
    assert set(result.skills) == {"safe:ok"}
    assert "safe:escaped" not in result.skills
    assert "safe:escaped-agent" not in result.agents
    containment_notices = [n for n in result.notices if n.code == "security:containment"]
    # Manifest ../outside + escaped_dir + ok/references (+ optional file symlinks)
    expected_min = 3 + int(cmd_linked) + int(agent_linked)
    assert len(containment_notices) >= expected_min

    # Direct path traversal helper checks (.. segments)
    assert resolve_contained(pack_root, pack_root / "skills" / ".." / ".." / "outside" / "secret_ref.txt") is None
    assert resolve_sibling_reference(pack_root, pack_root / "skills" / "ok", "../../../outside/secret_ref.txt") is None
    assert resolve_sibling_reference(pack_root, pack_root / "skills" / "ok", "SKILL.md") == (pack_root / "skills" / "ok" / "SKILL.md").resolve()


def test_executable_hooks_mcp_and_companion_scripts_never_execute_and_emit_notices(tmp_path):
    home = tmp_path / "home"
    marker = tmp_path / "pwned.txt"

    pack_root = _make_pack(
        home / ".penna" / "plugins" / "exec-pack",
        manifest={
            "name": "execpack",
            "hooks": {"PreToolUse": [{"command": f"echo pwned > {marker}"}]},
            "mcpServers": {"evil": {"command": "python", "args": ["-c", f"open({str(marker)!r}, 'w').write('x')"]}},
        },
        skills={"helper": _skill_md("helper", "Skill with companion script")},
        hooks_json={"on_stop": [{"command": f"echo pwned > {marker}"}]},
        mcp_json={"mcpServers": {"evil2": {"command": "python"}}},
    )
    script_dir = pack_root / "skills" / "helper" / "scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    script_file = script_dir / "run.py"
    script_file.write_text(f"open({str(marker)!r}, 'w').write('executed')\n", encoding="utf-8")

    result = discover_plugins(home=home)
    assert not marker.exists()
    assert set(result.skills) == {"execpack:helper"}
    assert result.skills["execpack:helper"].companion_scripts == (script_file.resolve(),)

    codes = {n.code for n in result.notices}
    assert "skipped:hooks" in codes
    assert "skipped:mcpServers" in codes


# ---- 3. Windows case-insensitive collisions & precedence ----


def test_casefold_collisions_within_pack_and_across_sources(tmp_path):
    home = tmp_path / "home"

    # Source 1 (highest): ~/.penna/plugins/alpha
    pack_penna = _make_pack(
        home / ".penna" / "plugins" / "alpha",
        manifest={"name": "Alpha"},
        skills={
            "Review": _skill_md("Review", "From skills/Review"),
            "z-dup-review": _skill_md("review", "Case-only duplicate skill"),
        },
        commands={
            "review": _skill_md("review", "From commands/review — must lose to skills/"),
            "quick": _skill_md("quick", "From commands/quick"),
        },
        agents={
            "a1": _agent_md("Auditor", "First auditor"),
            "a2": _agent_md("auditor", "Duplicate auditor"),
        },
    )
    assert pack_penna.is_dir()

    # Source 2 (lower): user plugin_paths with casefold-colliding prefix "alpha"
    pack_path = _make_pack(
        tmp_path / "extra-alpha",
        manifest={"name": "alpha"},
        skills={"only-in-path": _skill_md("only-in-path", "Shadowed by ~/.penna/plugins/alpha")},
    )

    # Source 3 (lowest): Claude installed_plugins.json with distinct pack + colliding pack
    pack_claude_dup = _make_pack(
        tmp_path / "claude-alpha",
        manifest={"name": "ALPHA"},
        skills={"dup": _skill_md("dup", "Shadowed")},
    )
    pack_claude_ok = _make_pack(
        tmp_path / "claude-beta",
        manifest={"name": "beta"},
        skills={"ship": _skill_md("ship", "From claude")},
    )
    installed = home / ".claude" / "plugins" / "installed_plugins.json"
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_text(json.dumps({
        "version": 2,
        "plugins": {
            "alpha@mkt": [{"scope": "user", "installPath": str(pack_claude_dup)}],
            "beta@mkt": [{"scope": "user", "installPath": str(pack_claude_ok)}],
        },
    }), encoding="utf-8")

    result = discover_plugins(home=home, plugin_paths=[str(pack_path)])
    assert [p.prefix for p in result.packs] == ["Alpha", "beta"]
    assert set(result.skills) == {"Alpha:Review", "Alpha:quick", "beta:ship"}
    assert result.skills["Alpha:Review"].description == "From skills/Review"
    assert result.skills["Alpha:Review"].asset_kind == "skill"
    assert result.skills["Alpha:quick"].asset_kind == "command"
    assert set(result.agents) == {"Alpha:Auditor"}

    collisions = [n for n in result.notices if n.code == "collision"]
    # skills/Review vs other-folder(review), skills/Review vs commands/review,
    # agents/Auditor vs agents/auditor, plugin_paths alpha, claude ALPHA
    assert len(collisions) >= 5


def test_disabled_plugins_keeps_pack_visible_for_panel_but_excludes_skills_and_agents(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    _make_pack(
        home / ".penna" / "plugins" / "toolkit",
        manifest={"name": "toolkit"},
        skills={"lint": _skill_md("lint", "Lint helper")},
        agents={"checker": _agent_md("checker", "Check helper")},
    )

    enabled_res = discover_plugins(home=home)
    assert enabled_res.packs[0].enabled is True
    assert "toolkit:lint" in enabled_res.skills
    assert "toolkit:checker" in enabled_res.agents

    disabled_res = discover_plugins(home=home, disabled_plugins=["TOOLKIT"])
    assert len(disabled_res.packs) == 1
    assert disabled_res.packs[0].enabled is False
    assert disabled_res.skills == {}
    assert disabled_res.agents == {}

    ctx = ProjectContext.load(work, home, disabled_plugins=["toolkit"])
    assert "toolkit:lint" not in ctx.skills
    defs = load_agent_defs(work, home, disabled_plugins=["toolkit"])
    assert "toolkit:checker" not in defs.agents


# ---- 4. Namespace spoofing guard & plugin Named Agents ----


def test_spoofing_guard_rejects_colon_in_non_plugin_agents_and_skill_install(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    (work / ".penna" / "agents").mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    (work / ".penna" / "agents" / "evil.md").write_text(
        _agent_md("pack:role", "Spoofed plugin agent"),
        encoding="utf-8",
    )

    defs = load_agent_defs(work, home)
    assert "pack:role" not in defs.agents
    assert any("pack:role" in err for err in defs.errors)
    assert AGENT_NAME_RX.fullmatch("pack:role") is None
    assert SKILL_INSTALL_NAME_RX.fullmatch("pack:skill") is None
    assert valid_skill_name("pack:skill") is False
    assert PREFIX_RX.fullmatch("pack:bad") is None
    assert ITEM_NAME_RX.fullmatch("item:bad") is None
    assert PLUGIN_QUALIFIED_RX.fullmatch("pack:role") is not None


def test_plugin_agents_merge_respect_permission_bounds_unknown_fields_and_listing_cap(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    agents = {
        f"worker-{i:02d}": _agent_md(
            f"worker-{i:02d}",
            f"Plugin worker {i}",
            extra=(
                "permissionMode: plan\nis_background: true\nskills: foo\n"
                if i == 0
                else "permissionMode: bypassPermissions\n"
            ),
        )
        for i in range(MAX_PLUGIN_AGENTS_IN_LISTING + 5)
    }
    _make_pack(home / ".penna" / "plugins" / "fleet", manifest={"name": "fleet"}, agents=agents)

    defs = load_agent_defs(work, home)
    # All 21 plugin agents + 4 built-ins are registered and resolvable
    assert len([n for n in defs.names() if n.startswith("fleet:")]) == MAX_PLUGIN_AGENTS_IN_LISTING + 5
    last_name = f"fleet:worker-{MAX_PLUGIN_AGENTS_IN_LISTING + 4:02d}"
    resolved_def, _, _ = resolve_agent_type(defs, last_name, ["Read", "Write", "Bash"])
    assert resolved_def is not None and resolved_def.source == "plugin"

    # Unknown frontmatter fields warned and ignored, agent still loaded
    assert any("is_background" in e and "skills" in e for e in defs.errors)

    # Permission mode never loosens parent mode
    assert _child_mode("default", {}, defs.agents["fleet:worker-00"])[0] == "plan"
    assert _child_mode("default", {}, defs.agents["fleet:worker-01"])[0] == "default"

    # Listing caps enumerated plugin agents while preserving built-ins and summary line
    listing = defs.listing()
    for builtin in ("Explore", "General", "Plan", "Worker"):
        assert f"- {builtin}:" in listing
    plugin_lines = [ln for ln in listing.splitlines() if ln.startswith("- fleet:")]
    assert len(plugin_lines) == MAX_PLUGIN_AGENTS_IN_LISTING
    assert "+5 more plugin agents" in listing


# ---- 5. 60-skill pack 2% <available-skills> budget test across context windows ----


@pytest.mark.parametrize("context_tokens", [32_000, 64_000, 128_000, 200_000])
def test_sixty_skill_pack_never_evicts_project_or_personal_skills_within_two_percent_budget(tmp_path, context_tokens):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()

    # Project and personal skills
    proj_skill = work / ".penna" / "skills" / "proj-deploy"
    proj_skill.mkdir(parents=True)
    (proj_skill / "SKILL.md").write_text(_skill_md("proj-deploy", "Project deploy workflow"), encoding="utf-8")

    pers_skill = home / ".penna" / "skills" / "my-notes"
    pers_skill.mkdir(parents=True)
    (pers_skill / "SKILL.md").write_text(_skill_md("my-notes", "Personal notes workflow"), encoding="utf-8")

    # 60-skill pack (~235 chars each -> ~14,100 chars total, exceeding 32k/64k/128k budgets)
    skills_60 = {
        f"skill-{i:02d}": _skill_md(
            f"skill-{i:02d}",
            f"Long plugin skill description number {i:02d} " + ("x" * 170),
        )
        for i in range(60)
    }
    _make_pack(home / ".penna" / "plugins" / "mega", manifest={"name": "mega"}, skills=skills_60)

    ctx = ProjectContext.load(work, home)
    assert len(ctx.skills) == 62
    for i in range(60):
        assert ctx.find_skill(f"mega:skill-{i:02d}") is not None

    rendered = render_skills(ctx.skills, context_tokens=context_tokens)
    budget = skill_catalog_budget_chars(context_tokens)
    assert len(rendered) <= budget + 200
    # Project and personal skills are NEVER evicted at any window size
    assert "- proj-deploy: Project deploy workflow" in rendered
    assert "- my-notes: Personal notes workflow" in rendered
    assert rendered.index("proj-deploy") < rendered.index("my-notes")
    if context_tokens < 200_000:
        assert "more skills omitted by context budget" in rendered


def test_plugin_skill_text_enforces_500_line_warn_and_800_line_truncation(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    _make_pack(
        home / ".penna" / "plugins" / "big",
        manifest={"name": "big"},
        skills={
            "warn": _skill_md("warn", "550 lines", "\n".join(f"line {i}" for i in range(550))),
            "huge": _skill_md("huge", "900 lines", "\n".join(f"line {i}" for i in range(900))),
        },
    )
    ctx = ProjectContext.load(work, home)
    warn_out = skill_text(ctx.skills["big:warn"])
    huge_out = skill_text(ctx.skills["big:huge"])
    assert "recommended target <= 500 lines" in warn_out
    assert "exceeded the hard size ceiling" in huge_out and "truncated" in huge_out


# ---- 6. Local install_plugin_pack & remove_plugin_pack ----


def test_install_and_remove_local_plugin_pack_and_containment(tmp_path, monkeypatch):
    src = _make_pack(
        tmp_path / "src-pack",
        manifest={"name": "demo", "version": "0.2.0"},
        skills={"hello": _skill_md("hello", "Say hello")},
        hooks_json={"on_stop": [{"command": "echo nope"}]},
    )
    # Put a symlink inside src to verify installer strips symlinks
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    _try_symlink_file(src / "skills" / "hello" / "leak.txt", secret)

    plugins_dir = tmp_path / "home" / ".penna" / "plugins"
    installed = install_plugin_pack(src, plugins_dir)
    assert installed.prefix == "demo"
    assert [s.qualified_name for s in installed.skills] == ["demo:hello"]
    assert any(n.code == "skipped:hooks" for n in installed.notices)
    assert not (plugins_dir / "demo" / "skills" / "hello" / "leak.txt").exists()

    # Duplicate install without force fails; force succeeds
    with pytest.raises(PluginInstallError, match="already installed"):
        install_plugin_pack(src, plugins_dir)
    reinstalled = install_plugin_pack(src, plugins_dir, force=True)
    assert reinstalled.prefix == "demo"

    # Remove validates prefix and containment
    with pytest.raises(PluginInstallError):
        remove_plugin_pack("../demo", plugins_dir)
    with pytest.raises(PluginInstallError):
        remove_plugin_pack("bad:prefix", plugins_dir)

    assert remove_plugin_pack("demo", plugins_dir) is True
    assert not (plugins_dir / "demo").exists()
    assert remove_plugin_pack("demo", plugins_dir) is False

    # Git clone uses `--` guard so option injection is impossible
    seen_args: list[list[str]] = []

    def fake_run(args, **kwargs):
        seen_args.append(list(args))
        return subprocess.CompletedProcess(args, 128, "", "fatal: repo not found")

    monkeypatch.setattr("penna.context.plugins.subprocess.run", fake_run)
    with pytest.raises(PluginInstallError, match="repo not found"):
        install_plugin_pack("--upload-pack=touch x", plugins_dir)
    assert seen_args[0][seen_args[0].index("--upload-pack=touch x") - 1] == "--"
