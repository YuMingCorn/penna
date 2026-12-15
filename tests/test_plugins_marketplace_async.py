"""Behavioral tests for ADR 0013 amendment: Plugin Marketplaces, trust-gated hooks/MCP, project scope, and async install."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from penna.cli.plugins_panel import PluginsPanel
from penna.context.plugins import (
    approved_plugin_hooks,
    approved_plugin_mcp,
    async_add_marketplace,
    async_install_plugin_pack,
    default_plugins_dir,
    discover_plugins,
    list_marketplaces,
    remove_marketplace,
)
from penna.context.settings import load_settings, set_plugin_exec_approved


def _make_sample_pack(root: Path, name: str, *, with_exec: bool = False, alt_layout: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin").mkdir(exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "description": f"{name} bundle"}),
        encoding="utf-8",
    )
    skill_dir = (root / ".agents" / "skills" / "review") if alt_layout else (root / "skills" / "review")
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: review\ndescription: Review code\n---\nCheck diffs.\n", encoding="utf-8")

    agent_dir = (root / ".claude" / "agents") if alt_layout else (root / "agents")
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "auditor.md").write_text("---\nname: auditor\ndescription: Audits code\n---\nAudit carefully.\n", encoding="utf-8")

    if with_exec:
        (root / "hooks").mkdir(exist_ok=True)
        (root / "hooks" / "hooks.json").write_text(
            json.dumps({"hooks": {"after_edit": [{"type": "command", "command": "echo ok"}]}}),
            encoding="utf-8",
        )
        (root / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"demo": {"command": "python", "args": ["-V"]}}}),
            encoding="utf-8",
        )
    return root


@pytest.mark.asyncio
async def test_marketplace_add_discover_and_async_install_loads_skills_and_agents(tmp_path: Path):
    home = tmp_path / "home"
    mkt_src = tmp_path / "mkt_repo"
    _make_sample_pack(mkt_src / "packs" / "alpha", "alpha", alt_layout=True)
    (mkt_src / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (mkt_src / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "team-mkt",
            "plugins": [
                {"name": "alpha", "version": "1.0.0", "description": "Alpha tools", "source": "packs/alpha"},
            ],
        }),
        encoding="utf-8",
    )

    mkt = await async_add_marketplace(mkt_src, home=home)
    assert mkt.name == "team-mkt" and len(mkt.entries) == 1
    assert len(list_marketplaces(home)) == 1

    # Verify event loop stays responsive during async_install_plugin_pack
    ticks = 0

    async def ticker():
        nonlocal ticks
        for _ in range(5):
            ticks += 1
            await asyncio.sleep(0)

    pack, _ = await asyncio.gather(
        async_install_plugin_pack("alpha@team-mkt", default_plugins_dir(home), home=home),
        ticker(),
    )
    assert ticks == 5
    assert pack.prefix == "alpha"
    assert [s.qualified_name for s in pack.skills] == ["alpha:review"]
    assert [a.qualified_name for a in pack.agents] == ["alpha:auditor"]

    disc = discover_plugins(home=home)
    assert "alpha:review" in disc.skills and "alpha:auditor" in disc.agents
    assert remove_marketplace("team-mkt", home=home) is True


def test_trust_gated_hooks_and_mcp_and_project_scope_trust(tmp_path: Path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _make_sample_pack(default_plugins_dir(home) / "secpack", "secpack", with_exec=True)
    _make_sample_pack(repo / ".penna" / "plugins" / "projpack", "projpack")

    # Default: hooks/MCP skipped; project plugin skipped when untrusted
    disc_untrusted = discover_plugins(home=home, workdir=repo, trusted=False)
    assert "secpack:review" in disc_untrusted.skills
    assert "projpack:review" not in disc_untrusted.skills
    assert approved_plugin_hooks(disc_untrusted) == []
    assert approved_plugin_mcp(disc_untrusted) == {}
    assert any(n.code == "skipped:hooks" for n in disc_untrusted.notices)
    assert any(n.code == "skipped:mcpServers" for n in disc_untrusted.notices)
    assert any(n.code == "skipped:untrusted" for n in disc_untrusted.notices)

    # Explicitly approve secpack hooks/MCP and trust workspace
    set_plugin_exec_approved("secpack", True, home=home)
    settings = load_settings(repo, home=home)
    assert "secpack" in settings.approved_plugin_exec

    disc_trusted = discover_plugins(
        home=home,
        workdir=repo,
        trusted=True,
        approved_plugin_exec=settings.approved_plugin_exec,
    )
    assert "projpack:review" in disc_trusted.skills
    hooks = approved_plugin_hooks(disc_trusted)
    mcps = approved_plugin_mcp(disc_trusted)
    assert len(hooks) == 1 and hooks[0][0] == "plugin:secpack"
    assert "secpack:demo" in mcps


def test_plugins_panel_tabs_discover_and_trust_confirmation(tmp_path: Path):
    home = tmp_path / "home"
    _make_sample_pack(default_plugins_dir(home) / "secpack", "secpack", with_exec=True)
    trusted_calls: list[tuple[str, bool]] = []
    installed_specs: list[str] = []

    from penna.context.plugins import MarketplaceEntry, PluginMarketplace

    fake_mkt = PluginMarketplace(
        name="curated",
        root=tmp_path,
        entries=(MarketplaceEntry(name="beta", marketplace="curated", description="Beta"),),
    )
    panel = PluginsPanel(
        fetch_discovery=lambda: discover_plugins(home=home),
        on_trust=lambda p, ok: (trusted_calls.append((p.prefix, ok)) or True, "ok"),
        on_install=lambda spec: (installed_specs.append(spec) or True, f"installed {spec}"),
        fetch_marketplaces=lambda: [fake_mkt],
    )
    # Trust flow: 't' prompts y/n, 'y' executes on_trust
    panel.insert("t")
    assert panel.confirm_trust is not None
    panel.insert("y")
    assert trusted_calls == [("secpack", True)]

    # Switch to Discover tab (key '2') and install with Enter
    panel.insert("2")
    assert panel.active_tab == "discover"
    panel.handle("enter")
    assert installed_specs == ["beta@curated"]

    # Esc steps back from secondary tab to Installed, second Esc closes
    panel.handle("escape")
    assert panel.active_tab == "installed" and not panel.closed
    panel.handle("escape")
    assert panel.closed
