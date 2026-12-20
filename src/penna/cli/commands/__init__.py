"""Slash command registry and domain command handlers."""

from __future__ import annotations

from penna.cli.commands.memory_cmd import cmd_memory
from penna.cli.commands.model_cmd import cmd_model
from penna.cli.commands.model_ops import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
    resolve_classifier_model,
)
from penna.cli.commands.plugins_cmd import cmd_plugins, run_plugin_subcommand
from penna.cli.commands.registry import (
    ALIASES,
    COMMANDS,
    HANDLERS,
    App,
    Result,
    all_slash_commands,
    command,
    dispatch,
    expand_inline_skills,
    mode_changes,
    refresh_project,
    repetition_config,
    skill_command_prompt,
)
from penna.cli.commands.rewind_cmd import cmd_rewind
from penna.cli.commands.session_cmd import (
    cmd_agents,
    cmd_btw,
    cmd_clear,
    cmd_context,
    cmd_copy,
    cmd_diff,
    cmd_mcp,
    cmd_trust,
    last_assistant_text,
)
from penna.cli.commands.settings_cmd import (
    HIDDEN_CONFIG_UI_KEYS,
    apply_config,
    cmd_settings,
    cmd_theme,
    config_rows,
    constant_rows,
    live_config_value,
    open_settings,
    run_config_subcommand,
)

__all__ = [
    "ALIASES",
    "CLASSIFIER_DISABLED_JUDGES_REASON",
    "CLASSIFIER_UNAVAILABLE_ROUTE_REASON",
    "COMMANDS",
    "HANDLERS",
    "HIDDEN_CONFIG_UI_KEYS",
    "App",
    "Result",
    "all_slash_commands",
    "apply_config",
    "cmd_agents",
    "cmd_btw",
    "cmd_clear",
    "cmd_context",
    "cmd_copy",
    "cmd_diff",
    "cmd_mcp",
    "cmd_memory",
    "cmd_model",
    "cmd_plugins",
    "cmd_rewind",
    "cmd_settings",
    "cmd_theme",
    "cmd_trust",
    "command",
    "config_rows",
    "constant_rows",
    "dispatch",
    "expand_inline_skills",
    "last_assistant_text",
    "live_config_value",
    "mode_changes",
    "open_settings",
    "refresh_project",
    "repetition_config",
    "resolve_classifier_model",
    "run_config_subcommand",
    "run_plugin_subcommand",
    "skill_command_prompt",
]
