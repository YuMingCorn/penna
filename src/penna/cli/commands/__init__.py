"""Slash command registry and domain command handlers."""

from __future__ import annotations

from .registry import (
    ALIASES,
    App,
    COMMANDS,
    HANDLERS,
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
from .settings_cmd import (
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
from .model_ops import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
    resolve_classifier_model,
)
from .model_cmd import (
    cmd_model,
)
from .session_cmd import (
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
from .memory_cmd import (
    cmd_memory,
)
from .plugins_cmd import (
    cmd_plugins,
    run_plugin_subcommand,
)
from .rewind_cmd import (
    cmd_rewind,
)

__all__ = [
    "ALIASES",
    "App",
    "CLASSIFIER_DISABLED_JUDGES_REASON",
    "CLASSIFIER_UNAVAILABLE_ROUTE_REASON",
    "COMMANDS",
    "HANDLERS",
    "HIDDEN_CONFIG_UI_KEYS",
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
