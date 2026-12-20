"""Global declarative Plugin Packs discovery, containment, and local pack management (ADR 0013).

Plugin Packs are a strictly user-global declarative distribution layer feeding Penna's
existing Skills and Named Agents surfaces under mandatory `<Prefix>:<name>` namespaces.
Executable surfaces (`hooks`, `mcpServers`) are never executed and always emit visible notices.
"""

from __future__ import annotations

from penna.context.plugins.discovery import (
    approved_plugin_hooks,
    approved_plugin_mcp,
    discover_plugins,
    plugin_stamp_paths,
)
from penna.context.plugins.install import (
    async_install_plugin_pack,
    install_plugin_pack,
    remove_plugin_pack,
    set_plugin_enabled,
    set_plugin_exec_approved,
)
from penna.context.plugins.loader import load_plugin_pack
from penna.context.plugins.marketplace import (
    add_marketplace,
    async_add_marketplace,
    async_clone_repo,
    async_refresh_marketplaces,
    default_marketplaces_dir,
    list_marketplaces,
    parse_marketplace_manifest,
    remove_marketplace,
    resolve_marketplace_entry,
)
from penna.context.plugins.models import (
    FOREIGN_KNOWN_FIELDS,
    ITEM_NAME_RX,
    MAX_PLUGIN_PREFIX_LEN,
    PLUGIN_QUALIFIED_RX,
    PREFIX_RX,
    MarketplaceEntry,
    NoticeSeverity,
    PluginAgentAsset,
    PluginDiscoveryResult,
    PluginInstallError,
    PluginMarketplace,
    PluginNotice,
    PluginPack,
    PluginScope,
    PluginSkillAsset,
    PluginSource,
    SkillAssetKind,
    default_plugins_dir,
    filter_plugin_paths_by_scope,
    replace_pack_tree,
    resolve_contained,
    valid_plugin_item_name,
    valid_plugin_prefix,
    valid_plugin_qualified_name,
)

# Back-compat alias for external tests importing the legacy private helper.
_replace_pack_tree = replace_pack_tree

__all__ = [
    "FOREIGN_KNOWN_FIELDS",
    "ITEM_NAME_RX",
    "MAX_PLUGIN_PREFIX_LEN",
    "PLUGIN_QUALIFIED_RX",
    "PREFIX_RX",
    "MarketplaceEntry",
    "NoticeSeverity",
    "PluginAgentAsset",
    "PluginDiscoveryResult",
    "PluginInstallError",
    "PluginMarketplace",
    "PluginNotice",
    "PluginPack",
    "PluginScope",
    "PluginSkillAsset",
    "PluginSource",
    "SkillAssetKind",
    "_replace_pack_tree",
    "add_marketplace",
    "approved_plugin_hooks",
    "approved_plugin_mcp",
    "async_add_marketplace",
    "async_clone_repo",
    "async_install_plugin_pack",
    "async_refresh_marketplaces",
    "default_marketplaces_dir",
    "default_plugins_dir",
    "discover_plugins",
    "filter_plugin_paths_by_scope",
    "install_plugin_pack",
    "list_marketplaces",
    "load_plugin_pack",
    "parse_marketplace_manifest",
    "plugin_stamp_paths",
    "remove_marketplace",
    "remove_plugin_pack",
    "replace_pack_tree",
    "resolve_contained",
    "resolve_marketplace_entry",
    "set_plugin_enabled",
    "set_plugin_exec_approved",
    "valid_plugin_item_name",
    "valid_plugin_prefix",
    "valid_plugin_qualified_name",
]
