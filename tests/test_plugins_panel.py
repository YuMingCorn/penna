"""ADR 0009 modal interaction contract tests for PluginsPanel."""

from __future__ import annotations

from pathlib import Path

from penna.cli.plugins_panel import PluginsPanel
from penna.context.plugins import (
    PluginAgentAsset,
    PluginDiscoveryResult,
    PluginNotice,
    PluginPack,
    PluginSkillAsset,
)


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _sample_discovery(tmp_path: Path, disabled: set[str] | None = None, removed: set[str] | None = None) -> PluginDiscoveryResult:
    disabled = disabled or set()
    removed = removed or set()
    packs: list[PluginPack] = []

    if "alpha" not in removed:
        alpha_root = tmp_path / "alpha"
        packs.append(PluginPack(
            prefix="alpha",
            root=alpha_root,
            source="penna_plugins",
            version="1.0.0",
            description="Local alpha pack",
            enabled="alpha" not in disabled,
            removable=True,
            skills=(
                PluginSkillAsset(
                    qualified_name="alpha:review",
                    prefix="alpha",
                    item_name="review",
                    description="Code review workflow",
                    path=alpha_root / "skills" / "review" / "SKILL.md",
                    pack_root=alpha_root,
                ),
            ),
            agents=(
                PluginAgentAsset(
                    qualified_name="alpha:auditor",
                    prefix="alpha",
                    item_name="auditor",
                    description="Security auditor",
                    prompt="Audit carefully.",
                    path=alpha_root / "agents" / "auditor.md",
                    pack_root=alpha_root,
                    permission_mode="plan",
                ),
            ),
            notices=(
                PluginNotice(
                    code="skipped:hooks",
                    pack="alpha",
                    message="Skipped executable hooks in plugin pack 'alpha'.",
                    severity="warning",
                ),
            ),
        ))

    if "beta" not in removed:
        beta_root = tmp_path / "beta"
        packs.append(PluginPack(
            prefix="beta",
            root=beta_root,
            source="claude_installed",
            version="2.1.0",
            description="Claude user pack",
            enabled="beta" not in disabled,
            removable=False,
            skills=(
                PluginSkillAsset(
                    qualified_name="beta:ship",
                    prefix="beta",
                    item_name="ship",
                    description="Release helper",
                    path=beta_root / "commands" / "ship.md",
                    pack_root=beta_root,
                    asset_kind="command",
                ),
            ),
            notices=(
                PluginNotice(
                    code="skipped:mcpServers",
                    pack="beta",
                    message="Skipped executable mcpServers in plugin pack 'beta'.",
                    severity="warning",
                ),
            ),
        ))

    if "gamma" not in removed:
        gamma_root = tmp_path / "gamma"
        packs.append(PluginPack(
            prefix="gamma",
            root=gamma_root,
            source="plugin_paths",
            description="Extra path pack",
            enabled="gamma" not in disabled,
            removable=False,
        ))

    global_notice = PluginNotice(
        code="skipped:scope",
        pack="proj@mkt",
        message="Skipped Claude plugin 'proj@mkt': scope 'project' is not 'user'.",
        severity="info",
    )
    all_notices = tuple([*(n for p in packs for n in p.notices), global_notice])
    return PluginDiscoveryResult(packs=tuple(packs), notices=all_notices)


def test_empty_panel_renders_and_closes_on_escape_or_q():
    panel = PluginsPanel(lambda: PluginDiscoveryResult())
    assert panel.live is False
    assert panel.editing is False
    assert panel.field is not None

    rendered = _text(panel.render(100, 24))
    assert "Plugin Packs" in rendered
    assert "尚未載入任何 Plugin Pack" in rendered

    panel.insert("q")
    assert panel.closed is True

    panel2 = PluginsPanel(lambda: PluginDiscoveryResult())
    panel2.handle("escape")
    assert panel2.closed is True


def test_navigation_jk_gG_tab_focus_and_single_level_step_back(tmp_path):
    panel = PluginsPanel(lambda: _sample_discovery(tmp_path))
    rendered = _text(panel.render(110, 26))
    assert "alpha" in rendered
    assert "/alpha:review" in rendered
    assert "alpha:auditor" in rendered
    assert "skipped:hooks" in rendered

    # j/k/G/g navigation in list
    panel.insert("j")
    assert panel.selected_pack().prefix == "beta"
    assert "skipped:mcpServers" in _text(panel.render(110, 26))

    panel.insert("G")
    assert panel.selected_pack().prefix == "gamma"

    panel.insert("g")
    assert panel.selected_pack().prefix == "alpha"

    panel.insert("j")
    panel.insert("k")
    assert panel.selected_pack().prefix == "alpha"

    # Tab switches to detail focus; Esc steps back one level without closing
    panel.handle("tab")
    assert panel.focus_area == "detail"
    panel.handle("escape")
    assert panel.focus_area == "list"
    assert panel.closed is False

    # Same single-level step-back with 'q' from detail
    panel.handle("tab")
    assert panel.focus_area == "detail"
    panel.insert("q")
    assert panel.focus_area == "list"
    assert panel.closed is False

    # Second 'q' from list closes panel
    panel.insert("q")
    assert panel.closed is True


def test_enter_toggles_enable_disable_and_updates_status(tmp_path):
    disabled: set[str] = set()
    toggled: list[tuple[str, bool]] = []

    def on_toggle(pack: PluginPack, enabled: bool) -> tuple[bool, str]:
        toggled.append((pack.prefix, enabled))
        if enabled:
            disabled.discard(pack.prefix)
        else:
            disabled.add(pack.prefix)
        return True, f"已{'啟用' if enabled else '停用'} {pack.prefix}"

    panel = PluginsPanel(lambda: _sample_discovery(tmp_path, disabled=disabled), on_toggle=on_toggle)
    assert panel.selected_pack().enabled is True

    # Enter disables alpha
    panel.handle("enter")
    assert toggled == [("alpha", False)]
    assert panel.selected_pack().enabled is False
    assert "停用" in _text(panel.render(110, 24))

    # Enter re-enables alpha
    panel.handle("enter")
    assert toggled == [("alpha", False), ("alpha", True)]
    assert panel.selected_pack().enabled is True


def test_destructive_remove_confirmation_enter_and_n_cancel_y_confirms(tmp_path):
    removed: set[str] = set()

    def on_remove(pack: PluginPack) -> tuple[bool, str]:
        removed.add(pack.prefix)
        return True, f"已移除 {pack.prefix}"

    panel = PluginsPanel(lambda: _sample_discovery(tmp_path, removed=removed), on_remove=on_remove)

    # Non-removable Claude pack refuses remove without entering confirmation
    panel.insert("j")
    assert panel.selected_pack().prefix == "beta"
    panel.insert("d")
    assert panel.confirm_remove is None
    assert "無法直接移除" in panel.message[1]

    # Back to removable local pack 'alpha'
    panel.insert("k")
    assert panel.selected_pack().prefix == "alpha"

    # Press 'd' then Enter -> ADR 0009 requires Enter to CANCEL destructive confirmation
    panel.insert("d")
    assert panel.confirm_remove is not None and panel.confirm_remove.prefix == "alpha"
    panel.handle("enter")
    assert panel.confirm_remove is None
    assert removed == set()
    assert panel.closed is False

    # Press 'd' then 'n' -> cancels without closing
    panel.insert("d")
    assert panel.confirm_remove is not None
    panel.insert("n")
    assert panel.confirm_remove is None
    assert removed == set()
    assert panel.closed is False

    # Press 'd' then Esc -> cancels without closing
    panel.insert("d")
    assert panel.confirm_remove is not None
    panel.handle("escape")
    assert panel.confirm_remove is None
    assert removed == set()
    assert panel.closed is False

    # Press 'd' then 'y' -> removes alpha and refreshes list
    panel.insert("d")
    assert panel.confirm_remove is not None
    panel.insert("y")
    assert panel.confirm_remove is None
    assert removed == {"alpha"}
    assert [p.prefix for p in panel.packs] == ["beta", "gamma"]
    assert panel.closed is False
