"""Tests for idempotent plugin updates, exec-approval revocation, CLI/Web update surfaces, and Web MCP/Hooks wiring."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console
from starlette.testclient import TestClient

from penna.cli.panels.plugins import PluginsPanel
from penna.context.plugins import (
    NEW_SESSION_NOTICE,
    async_update_all_plugins,
    async_update_plugin,
    default_plugins_dir,
    discover_plugins,
    install_plugin_pack,
    set_plugin_exec_approved,
    update_all_plugins,
    update_plugin,
)
from penna.context.plugins.models import PluginPack
from penna.tools.mcp.client import MCPClient
from penna.tools.remote.backend import RemoteWorkspace
from penna.utils.remote import parse_ssh_target
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.server import create_app


def _write_pack(
    root: Path,
    *,
    name: str,
    version: str = "1.0.0",
    skill_body: str = "Say hello v1.",
    hooks: dict[str, object] | None = None,
    mcp_servers: dict[str, object] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    meta_dir = root / ".claude-plugin"
    meta_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {
        "name": name,
        "version": version,
        "description": f"{name} v{version}",
    }
    (meta_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    skill_dir = root / "skills" / "hello"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: hello\ndescription: Hello skill\n---\n{skill_body}\n",
        encoding="utf-8",
    )
    if hooks is not None:
        hdir = root / "hooks"
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "hooks.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    if mcp_servers is not None:
        (root / ".mcp.json").write_text(json.dumps({"mcpServers": mcp_servers}), encoding="utf-8")
    return root


def _read_settings(home: Path) -> dict[str, object]:
    path = home / ".penna" / "settings.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    return raw if isinstance(raw, dict) else {}


def _isolated_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    }
    env.update(
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        AGENT_BROWSER="false",
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
    )
    return env


def _run_penna(args: list[str], *, cwd: Path, home: Path, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cwd.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "penna", *args],
        cwd=cwd,
        env=_isolated_env(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _write_marketplace(
    root: Path,
    *,
    name: str,
    plugin_name: str,
    version: str,
    plugin_rel: str = "plugins/demo",
    hooks: dict[str, object] | None = None,
    mcp_servers: dict[str, object] | None = None,
) -> Path:
    plugin_dir = root / plugin_rel
    _write_pack(
        plugin_dir,
        name=plugin_name,
        version=version,
        skill_body=f"Market v{version}",
        hooks=hooks,
        mcp_servers=mcp_servers,
    )
    mp_meta = root / ".claude-plugin"
    mp_meta.mkdir(parents=True, exist_ok=True)
    (mp_meta / "marketplace.json").write_text(
        json.dumps(
            {
                "name": name,
                "plugins": [
                    {
                        "name": plugin_name,
                        "version": version,
                        "description": f"Marketplace plugin {version}",
                        "source": plugin_rel,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


# ---- 1. Idempotent update, atomic swap & rollback ---------------------------------------------------------------


def test_update_plugin_atomic_swap_and_idempotent_noop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    src = _write_pack(tmp_path / "src", name="updpack", version="1.0.0", skill_body="v1 body")

    install_plugin_pack(src, plugins_dir, home=home)

    # First update with identical source is an idempotent no-op.
    same = update_plugin("updpack", plugins_dir, home=home)
    assert same.status == "unchanged"
    assert not same.requires_new_session

    # Bump version and content; update swaps atomically.
    _write_pack(src, name="updpack", version="1.1.0", skill_body="v2 body")
    updated = update_plugin("updpack", plugins_dir, home=home)
    assert updated.status == "updated"
    assert updated.previous_version == "1.0.0"
    assert updated.new_version == "1.1.0"
    assert updated.requires_new_session
    skill_text = (plugins_dir / "updpack" / "skills" / "hello" / "SKILL.md").read_text(encoding="utf-8")
    assert "v2 body" in skill_text

    # Repeating the update after sync is idempotent again.
    again = update_plugin("updpack", plugins_dir, home=home)
    assert again.status == "unchanged"
    assert not again.requires_new_session


def test_update_plugin_preserves_previous_pack_on_validation_failure(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    src = _write_pack(tmp_path / "src", name="safepack", version="1.0.0", skill_body="stable v1")
    install_plugin_pack(src, plugins_dir, home=home)

    # Corrupt the manifest in the source directory.
    bad_src = tmp_path / "bad_src"
    bad_meta = bad_src / ".claude-plugin"
    bad_meta.mkdir(parents=True)
    (bad_meta / "plugin.json").write_text("{not valid json", encoding="utf-8")

    outcome = update_plugin("safepack", plugins_dir, source=bad_src, home=home)
    assert outcome.status == "error"
    assert not outcome.requires_new_session
    skill_text = (plugins_dir / "safepack" / "skills" / "hello" / "SKILL.md").read_text(encoding="utf-8")
    assert "stable v1" in skill_text

    # Prefix mismatch is also rejected without touching the installed pack.
    wrong_src = _write_pack(tmp_path / "wrong_src", name="otherpack", version="2.0.0", skill_body="wrong")
    mismatch = update_plugin("safepack", plugins_dir, source=wrong_src, home=home)
    assert mismatch.status == "error"
    assert "stable v1" in (plugins_dir / "safepack" / "skills" / "hello" / "SKILL.md").read_text(encoding="utf-8")


# ---- 2. Exec-approval revocation on Hook/MCP hash change --------------------------------------------------------


def test_update_revokes_exec_approval_on_hook_change_and_preserves_when_unchanged(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    hooks_v1: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo v1"}]}]}
    src = _write_pack(tmp_path / "src", name="hookpack", version="1.0.0", skill_body="v1", hooks=hooks_v1)
    install_plugin_pack(src, plugins_dir, home=home)
    set_plugin_exec_approved("hookpack", True, home=home)
    assert "hookpack" in (_read_settings(home).get("approvedPluginExec") or [])

    # Non-executable update preserves approval.
    _write_pack(src, name="hookpack", version="1.0.1", skill_body="v1.0.1 docs", hooks=hooks_v1)
    non_exec = update_plugin("hookpack", plugins_dir, home=home)
    assert non_exec.status == "updated"
    assert not non_exec.hooks_changed
    assert not non_exec.mcp_changed
    assert not non_exec.exec_approval_revoked
    assert "hookpack" in (_read_settings(home).get("approvedPluginExec") or [])

    # Hook change revokes approval automatically.
    hooks_v2: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo v2"}]}]}
    _write_pack(src, name="hookpack", version="1.1.0", skill_body="v1.1.0", hooks=hooks_v2)
    exec_upd = update_plugin("hookpack", plugins_dir, home=home)
    assert exec_upd.status == "updated"
    assert exec_upd.hooks_changed
    assert not exec_upd.mcp_changed
    assert exec_upd.exec_approval_revoked
    approved_after = _read_settings(home).get("approvedPluginExec")
    assert not approved_after or "hookpack" not in approved_after


def test_update_revokes_exec_approval_on_mcp_change(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    mcp_v1: dict[str, object] = {"svc": {"command": sys.executable, "args": ["-c", "pass"]}}
    src = _write_pack(tmp_path / "src", name="mcppack", version="1.0.0", mcp_servers=mcp_v1)
    install_plugin_pack(src, plugins_dir, home=home)
    set_plugin_exec_approved("mcppack", True, home=home)

    mcp_v2: dict[str, object] = {"svc": {"command": sys.executable, "args": ["-c", "print(1)"]}}
    _write_pack(src, name="mcppack", version="1.2.0", mcp_servers=mcp_v2)
    res = asyncio.run(async_update_plugin("mcppack", plugins_dir, home=home))
    assert res.status == "updated"
    assert not res.hooks_changed
    assert res.mcp_changed
    assert res.exec_approval_revoked
    approved_after = _read_settings(home).get("approvedPluginExec")
    assert not approved_after or "mcppack" not in approved_after


def test_update_all_plugins_returns_new_session_notice(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    src_a = _write_pack(tmp_path / "src_a", name="packa", version="1.0.0")
    src_b = _write_pack(tmp_path / "src_b", name="packb", version="1.0.0")
    install_plugin_pack(src_a, plugins_dir, home=home)
    install_plugin_pack(src_b, plugins_dir, home=home)

    _write_pack(src_a, name="packa", version="2.0.0", skill_body="updated A")
    result = update_all_plugins(plugins_dir, home=home)
    assert result.updated_count == 1
    assert result.error_count == 0
    assert result.requires_new_session
    assert result.notice == NEW_SESSION_NOTICE

    async_res = asyncio.run(async_update_all_plugins(plugins_dir, home=home))
    assert async_res.updated_count == 0
    assert not async_res.requires_new_session


# ---- 3. Sync CLI marketplace update + plugin update + TUI panel -------------------------------------------------


def test_update_plugin_refreshes_marketplace_automatically_and_revokes_approval(tmp_path: Path) -> None:
    from penna.context.plugins import add_marketplace

    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    hooks_v1: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo v1"}]}]}
    hooks_v2: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo v2"}]}]}
    mkt_dir = _write_marketplace(
        tmp_path / "mkt",
        name="auto-mkt",
        plugin_name="automktpack",
        version="1.0.0",
        hooks=hooks_v1,
    )
    add_marketplace(mkt_dir, home=home)
    install_plugin_pack("automktpack@auto-mkt", plugins_dir, home=home)
    set_plugin_exec_approved("automktpack", True, home=home)
    assert "automktpack" in (_read_settings(home).get("approvedPluginExec") or [])

    _write_marketplace(
        mkt_dir,
        name="auto-mkt",
        plugin_name="automktpack",
        version="1.1.0",
        hooks=hooks_v2,
    )
    outcome = update_plugin("automktpack", plugins_dir, home=home)
    assert outcome.status == "updated"
    assert outcome.previous_version == "1.0.0"
    assert outcome.new_version == "1.1.0"
    assert outcome.hooks_changed
    assert outcome.exec_approval_revoked
    assert outcome.requires_new_session
    approved_after = _read_settings(home).get("approvedPluginExec")
    assert not approved_after or "automktpack" not in approved_after

    again = update_plugin("automktpack", plugins_dir, home=home)
    assert again.status == "unchanged"


def test_async_update_plugin_refreshes_marketplace_automatically_and_revokes_approval(tmp_path: Path) -> None:
    from penna.context.plugins import add_marketplace

    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    hooks_v1: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo a1"}]}]}
    hooks_v2: dict[str, object] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo a2"}]}]}
    mkt_dir = _write_marketplace(
        tmp_path / "mkt_async",
        name="async-mkt",
        plugin_name="asyncmktpack",
        version="1.0.0",
        hooks=hooks_v1,
    )
    add_marketplace(mkt_dir, home=home)
    install_plugin_pack("asyncmktpack@async-mkt", plugins_dir, home=home)
    set_plugin_exec_approved("asyncmktpack", True, home=home)

    _write_marketplace(
        mkt_dir,
        name="async-mkt",
        plugin_name="asyncmktpack",
        version="1.1.0",
        hooks=hooks_v2,
    )
    outcome = asyncio.run(async_update_plugin("asyncmktpack", plugins_dir, home=home))
    assert outcome.status == "updated"
    assert outcome.previous_version == "1.0.0"
    assert outcome.new_version == "1.1.0"
    assert outcome.hooks_changed
    assert outcome.exec_approval_revoked
    assert outcome.requires_new_session
    approved_after = _read_settings(home).get("approvedPluginExec")
    assert not approved_after or "asyncmktpack" not in approved_after


def test_update_all_plugins_refreshes_each_marketplace_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penna.context.plugins.marketplace as mkt_mod

    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)
    mkt_dir = tmp_path / "multi_mkt"
    _write_pack(mkt_dir / "plugins" / "one", name="packone", version="1.0.0", skill_body="one v1")
    _write_pack(mkt_dir / "plugins" / "two", name="packtwo", version="1.0.0", skill_body="two v1")
    (mkt_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (mkt_dir / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "multi-mkt",
                "plugins": [
                    {"name": "packone", "version": "1.0.0", "source": "plugins/one"},
                    {"name": "packtwo", "version": "1.0.0", "source": "plugins/two"},
                ],
            }
        ),
        encoding="utf-8",
    )
    mkt_mod.add_marketplace(mkt_dir, home=home)
    install_plugin_pack("packone@multi-mkt", plugins_dir, home=home)
    install_plugin_pack("packtwo@multi-mkt", plugins_dir, home=home)

    _write_pack(mkt_dir / "plugins" / "one", name="packone", version="1.1.0", skill_body="one v2")
    _write_pack(mkt_dir / "plugins" / "two", name="packtwo", version="1.1.0", skill_body="two v2")

    real_add = mkt_mod.add_marketplace
    sync_calls: list[str] = []

    def _counting_add(
        source: str | Path, *, home: Path | None = None, force: bool = False
    ) -> mkt_mod.PluginMarketplace:
        sync_calls.append(str(source))
        return real_add(source, home=home, force=force)

    monkeypatch.setattr(mkt_mod, "add_marketplace", _counting_add)
    res = update_all_plugins(plugins_dir, home=home)
    assert res.updated_count == 2
    assert len(sync_calls) == 1

    real_async_add = mkt_mod.async_add_marketplace
    async_calls: list[str] = []

    async def _counting_async_add(
        source: str | Path,
        *,
        home: Path | None = None,
        force: bool = False,
        timeout: float = 120.0,
    ) -> mkt_mod.PluginMarketplace:
        async_calls.append(str(source))
        return await real_async_add(source, home=home, force=force, timeout=timeout)

    monkeypatch.setattr(mkt_mod, "async_add_marketplace", _counting_async_add)
    _write_pack(mkt_dir / "plugins" / "one", name="packone", version="1.2.0", skill_body="one v3")
    async_res = asyncio.run(async_update_all_plugins(plugins_dir, home=home))
    assert async_res.updated_count == 1
    assert len(async_calls) == 1


def test_update_plugin_handles_sourceless_marketplace_and_missing_source_error(tmp_path: Path) -> None:
    import shutil

    from penna.context.plugins import add_marketplace, default_marketplaces_dir

    home = tmp_path / "home"
    plugins_dir = default_plugins_dir(home)

    synth_dir = default_marketplaces_dir(home) / "synth-mkt"
    _write_marketplace(synth_dir, name="synth-mkt", plugin_name="synthpack", version="1.0.0")
    install_plugin_pack("synthpack@synth-mkt", plugins_dir, home=home)
    _write_marketplace(synth_dir, name="synth-mkt", plugin_name="synthpack", version="1.1.0")
    outcome = update_plugin("synthpack", plugins_dir, home=home)
    assert outcome.status == "updated"
    assert outcome.new_version == "1.1.0"

    gone_mkt = _write_marketplace(tmp_path / "gone_mkt", name="gone-mkt", plugin_name="gonepack", version="1.0.0")
    add_marketplace(gone_mkt, home=home)
    install_plugin_pack("gonepack@gone-mkt", plugins_dir, home=home)
    shutil.rmtree(gone_mkt)
    err_outcome = update_plugin("gonepack", plugins_dir, home=home)
    assert err_outcome.status == "error"
    assert "gone-mkt" in err_outcome.message


def test_cli_marketplace_update_and_plugin_update(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    mkt_dir = _write_marketplace(tmp_path / "mkt", name="demo-mkt", plugin_name="mktpack", version="1.0.0")

    add_mkt = _run_penna(["plugin", "marketplace", "add", str(mkt_dir)], cwd=work, home=home)
    assert add_mkt.returncode == 0, add_mkt.stderr + add_mkt.stdout

    add_pack = _run_penna(["plugin", "add", "mktpack@demo-mkt"], cwd=work, home=home)
    assert add_pack.returncode == 0, add_pack.stderr + add_pack.stdout
    assert NEW_SESSION_NOTICE in add_pack.stdout

    # Bump marketplace entry to 2.0.0, run sync marketplace update, then plugin update --all.
    _write_marketplace(mkt_dir, name="demo-mkt", plugin_name="mktpack", version="2.0.0")
    upd_mkt = _run_penna(["plugin", "marketplace", "update"], cwd=work, home=home)
    assert upd_mkt.returncode == 0, upd_mkt.stderr + upd_mkt.stdout
    assert "demo-mkt" in upd_mkt.stdout

    upd_pack = _run_penna(["plugin", "update", "--all"], cwd=work, home=home)
    assert upd_pack.returncode == 0, upd_pack.stderr + upd_pack.stdout
    assert "mktpack" in upd_pack.stdout
    assert NEW_SESSION_NOTICE in upd_pack.stdout
    discovered = discover_plugins(home=home)
    mktpack = next(p for p in discovered.packs if p.prefix == "mktpack")
    assert mktpack.version == "2.0.0"


def test_plugins_panel_exposes_update_action(tmp_path: Path) -> None:
    seen: list[str] = []
    pack = PluginPack(prefix="demo", root=tmp_path, source="penna_plugins", removable=True)
    panel = PluginsPanel(
        fetch_discovery=lambda: [pack],
        on_update=lambda p: (seen.append(p.prefix) or True, f"queued {p.prefix}"),
    )
    buttons = panel._pack_buttons(pack)
    update_idx = next(i for i, b in enumerate(buttons) if b.id == "update")
    for _ in range(update_idx):
        panel.handle("right")
    panel.handle("enter")
    assert seen == ["demo"]


def test_slash_plugins_update_preserves_frozen_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.cli.app import _attr, build
    from penna.cli.args import parse_args
    from penna.cli.commands import App, dispatch

    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    src = _write_pack(tmp_path / "src", name="frozenpack", version="1.0.0", skill_body="v1")
    for k, v in _isolated_env(home).items():
        monkeypatch.setenv(k, v)
    install_plugin_pack(src, default_plugins_dir(home), home=home)

    ns = parse_args(["--workdir", str(work), "--trust"])
    ns.restricted = False
    console = Console(highlight=False, force_terminal=False, record=True)
    agent, cfg = build(ns, console)
    sentinel_prompt = "FROZEN-SENTINEL-PROMPT"
    agent.scope._frozen_prompt = sentinel_prompt
    app = App(console=console, agent=agent, renderer=_attr("Renderer")(console, workdir=cfg.workdir), cfg=cfg)

    async def _run() -> None:
        try:
            _write_pack(src, name="frozenpack", version="1.2.0", skill_body="v2")
            res = await dispatch("/plugins update frozenpack", app)
            assert not res.error
            assert agent.scope._frozen_prompt == sentinel_prompt
            assert NEW_SESSION_NOTICE in console.export_text()
        finally:
            await agent.services.aclose()

    asyncio.run(_run())


# ---- 4. Web API update route & MCPManager/HookDispatcher wiring -------------------------------------------------


def test_web_plugin_update_install_remove_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    (home / ".penna").mkdir(parents=True)
    for k, v in _isolated_env(home).items():
        monkeypatch.setenv(k, v)

    src = _write_pack(tmp_path / "src", name="webpack", version="1.0.0", skill_body="web v1")
    app = create_app(initial_workdir=work, config_dir=home / ".penna")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        inst = client.post("/api/plugins/install", json={"source": str(src)})
        assert inst.status_code == 200, inst.text
        assert inst.json()["requiresNewSession"] is True
        assert inst.json()["notice"] == NEW_SESSION_NOTICE

        _write_pack(src, name="webpack", version="1.3.0", skill_body="web v2")
        upd = client.post("/api/plugins/update", json={"prefix": "webpack"})
        assert upd.status_code == 200, upd.text
        body = upd.json()
        assert body["ok"] is True
        assert body["updatedCount"] == 1
        assert body["requiresNewSession"] is True
        assert body["notice"] == NEW_SESSION_NOTICE

        # Idempotent second call.
        upd2 = client.post("/api/plugins/update", json={})
        assert upd2.status_code == 200
        assert upd2.json()["updatedCount"] == 0
        assert upd2.json()["requiresNewSession"] is False

        rm = client.delete("/api/plugins/webpack")
        assert rm.status_code == 200
        assert rm.json()["requiresNewSession"] is True
        assert rm.json()["notice"] == NEW_SESSION_NOTICE


def test_web_session_wires_approved_hooks_and_mcp_and_closes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    penna_dir = home / ".penna"
    penna_dir.mkdir(parents=True)
    for k, v in _isolated_env(home).items():
        monkeypatch.setenv(k, v)

    # Install one approved pack and one unapproved pack with hooks & MCP servers.
    approved_src = _write_pack(
        tmp_path / "approved_src",
        name="okpack",
        hooks={"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo ok"}]}]},
        mcp_servers={"srv": {"command": sys.executable, "args": ["-c", "pass"]}},
    )
    unapproved_src = _write_pack(
        tmp_path / "unapproved_src",
        name="nopack",
        hooks={"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo no"}]}]},
        mcp_servers={"bad": {"command": sys.executable, "args": ["-c", "pass"]}},
    )
    plugins_dir = default_plugins_dir(home)
    install_plugin_pack(approved_src, plugins_dir, home=home)
    install_plugin_pack(unapproved_src, plugins_dir, home=home)
    set_plugin_exec_approved("okpack", True, home=home)

    # User-level MCP server should also be present.
    settings_path = penna_dir / "settings.json"
    settings_data = json.loads(settings_path.read_text(encoding="utf-8"))
    settings_data["mcpServers"] = {"user_srv": {"command": sys.executable, "args": ["-c", "pass"]}}
    settings_path.write_text(json.dumps(settings_data), encoding="utf-8")

    hub = WsHub()
    approvals = ApprovalBroker(hub)
    mgr = SessionManager(work, hub=hub, approvals=approvals, config_dir=penna_dir)
    project = mgr.registry.ensure_project(work)

    async def _run() -> None:
        managed = mgr.create_session(project.id)
        mcp = managed.agent.services.mcp
        assert mcp is not None
        assert "user_srv" in mcp.configs
        assert "plugin_okpack_srv" in mcp.configs
        assert "plugin_nopack_bad" not in mcp.configs
        plugin_hook_sources = [s.source for s in managed.agent.services.hooks.specs if s.source.startswith("plugin:")]
        assert plugin_hook_sources == ["plugin:okpack"]

        # Verify teardown closes real MCPClient instances via mcp.close_all().
        real_client = MCPClient("plugin_okpack_srv", sys.executable, ["-c", "pass"])
        mcp.clients["plugin_okpack_srv"] = real_client
        await mgr.aclose()
        assert not mcp.clients
        assert mcp.statuses["plugin_okpack_srv"].error == "closed"

    asyncio.run(_run())


def test_web_session_disables_mcp_and_hooks_for_remote_ssh_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    penna_dir = home / ".penna"
    penna_dir.mkdir(parents=True)
    for k, v in _isolated_env(home).items():
        monkeypatch.setenv(k, v)

    src = _write_pack(
        tmp_path / "src",
        name="rempack",
        hooks={"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo remote"}]}]},
        mcp_servers={"srv": {"command": sys.executable, "args": ["-c", "pass"]}},
    )
    install_plugin_pack(src, default_plugins_dir(home), home=home)
    set_plugin_exec_approved("rempack", True, home=home)

    hub = WsHub()
    approvals = ApprovalBroker(hub)
    mgr = SessionManager(work, hub=hub, approvals=approvals, config_dir=penna_dir)
    project = mgr.registry.ensure_project(work)
    remote = RemoteWorkspace(parse_ssh_target("ssh://example.com/repo"))

    async def _run() -> None:
        managed = mgr._build_managed_session(project.id, None, remote=remote)
        try:
            assert managed.agent.services.mcp is None
            assert [s for s in managed.agent.services.hooks.specs if s.source.startswith("plugin:")] == []
            assert [s for s in managed.agent.services.hooks.specs if s.kind == "command"] == []
        finally:
            await mgr.aclose()

    asyncio.run(_run())
