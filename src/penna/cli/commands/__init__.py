"""Slash command registry and domain command handlers."""

from __future__ import annotations

import importlib
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from penna.cli.commands.artifact_cmd import cmd_artifact
    from penna.cli.commands.context_cmd import cmd_btw, cmd_context
    from penna.cli.commands.memory_cmd import cmd_memory
    from penna.cli.commands.model_cmd import cmd_model
    from penna.cli.commands.model_ops import resolve_classifier_model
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
        refresh_project_async,
        repetition_config,
        skill_command_prompt,
    )
    from penna.cli.commands.rewind_cmd import cmd_rewind
    from penna.cli.commands.session_cmd import (
        cmd_attach,
        cmd_clear,
        cmd_copy,
        cmd_takeover,
        last_assistant_text,
    )
    from penna.cli.commands.settings_cmd import (
        HIDDEN_CONFIG_UI_KEYS,
        apply_config,
        cmd_settings,
        config_rows,
        constant_rows,
        live_config_value,
        open_settings,
        run_config_subcommand,
    )
    from penna.cli.commands.workspace_cmd import (
        cmd_agents,
        cmd_diff,
        cmd_jobs,
        cmd_mcp,
        cmd_trust,
    )

_COMMAND_MODULES = (
    "artifact_cmd",
    "context_cmd",
    "memory_cmd",
    "model_cmd",
    "plugins_cmd",
    "rewind_cmd",
    "session_cmd",
    "settings_cmd",
    "workspace_cmd",
)
_REQUIRES_ALL_COMMANDS = frozenset({
    "ALIASES",
    "COMMANDS",
    "HANDLERS",
    "all_slash_commands",
    "dispatch",
})
_EXPORT_MAP: dict[str, str] = {
    "cmd_artifact": "artifact_cmd",
    "cmd_memory": "memory_cmd",
    "cmd_model": "model_cmd",
    "resolve_classifier_model": "model_ops",
    "cmd_plugins": "plugins_cmd",
    "run_plugin_subcommand": "plugins_cmd",
    "ALIASES": "registry",
    "COMMANDS": "registry",
    "HANDLERS": "registry",
    "App": "registry",
    "Result": "registry",
    "all_slash_commands": "registry",
    "command": "registry",
    "dispatch": "registry",
    "expand_inline_skills": "registry",
    "mode_changes": "registry",
    "refresh_project": "registry",
    "refresh_project_async": "registry",
    "repetition_config": "registry",
    "skill_command_prompt": "registry",
    "cmd_rewind": "rewind_cmd",
    "cmd_agents": "workspace_cmd",
    "cmd_attach": "session_cmd",
    "cmd_btw": "context_cmd",
    "cmd_clear": "session_cmd",
    "cmd_context": "context_cmd",
    "cmd_copy": "session_cmd",
    "cmd_diff": "workspace_cmd",
    "cmd_jobs": "workspace_cmd",
    "cmd_mcp": "workspace_cmd",
    "cmd_takeover": "session_cmd",
    "cmd_trust": "workspace_cmd",
    "last_assistant_text": "session_cmd",
    "HIDDEN_CONFIG_UI_KEYS": "settings_cmd",
    "apply_config": "settings_cmd",
    "cmd_settings": "settings_cmd",
    "config_rows": "settings_cmd",
    "constant_rows": "settings_cmd",
    "live_config_value": "settings_cmd",
    "open_settings": "settings_cmd",
    "run_config_subcommand": "settings_cmd",
}

_commands_loaded = False
_load_lock = threading.Lock()


def _ensure_commands_loaded() -> None:
    """Import all command submodules once so @command decorators populate registry globals."""
    global _commands_loaded
    if _commands_loaded:
        return
    with _load_lock:
        if _commands_loaded:
            return
        for mod_name in _COMMAND_MODULES:
            importlib.import_module(f"{__name__}.{mod_name}")
        _commands_loaded = True


def __getattr__(name: str) -> object:
    if name in _REQUIRES_ALL_COMMANDS:
        _ensure_commands_loaded()
    mod_name = _EXPORT_MAP.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = importlib.import_module(f"{__name__}.{mod_name}")
    val = getattr(mod, name)
    globals()[name] = val
    return val


__all__ = [
    "ALIASES",
    "COMMANDS",
    "HANDLERS",
    "HIDDEN_CONFIG_UI_KEYS",
    "App",
    "Result",
    "all_slash_commands",
    "apply_config",
    "cmd_agents",
    "cmd_artifact",
    "cmd_attach",
    "cmd_btw",
    "cmd_clear",
    "cmd_context",
    "cmd_copy",
    "cmd_diff",
    "cmd_jobs",
    "cmd_mcp",
    "cmd_memory",
    "cmd_model",
    "cmd_plugins",
    "cmd_rewind",
    "cmd_settings",
    "cmd_takeover",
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
    "refresh_project_async",
    "repetition_config",
    "resolve_classifier_model",
    "run_config_subcommand",
    "run_plugin_subcommand",
    "skill_command_prompt",
]
