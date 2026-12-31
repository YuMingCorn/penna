"""Configuration application, settings panel integration, and config command handlers."""

from __future__ import annotations

import asyncio
import json
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console, RenderableType
from rich.text import Text

from penna.cli.args import validate_base_url
from penna.cli.commands.model_ops import build_models_callbacks, sync_agent_models
from penna.cli.commands.registry import (
    MODEL_SCOPE_DEFAULT,
    REMOTE_PROJECT_SETTINGS_DISABLED_MSG,
    App,
    Result,
    can_prompt,
    command,
    effective_sources,
    is_remote_app,
    mode_changes,
    record_setting,
    refresh_screen,
    repetition_config,
    scope_path,
)
from penna.cli.panels.common import Fragments, rich_lines
from penna.cli.panels.panel import UI_SCOPE_CYCLE, ConfigRow, ConstantRow, SettingsPanel
from penna.cli.render import data_table, kv_table, section
from penna.cli.slider import SliderSpec, numeric_slider, preset_slider
from penna.cli.spinner import spinner_spec_from_config
from penna.cli.theme import current_theme
from penna.cli.views import effective_window, stats_view, status_view, usage_view
from penna.config.defaults import (
    CONSTANTS,
    GROUPS,
    Constant,
    constant,
    constant_overrides,
    int_constant,
    set_constant_overrides,
    without_overrides,
)
from penna.config.modes import MODES
from penna.config.primitives import mask_url_password
from penna.config.sources import (
    JSON_SOURCES,
    Candidate,
    Resolved,
    SourceInputs,
    describe,
    resolve,
    shadow_summary,
    short_label,
    visible_shadowed,
    written_value_notice,
)
from penna.config.specs import (
    CONFIG_GROUPS,
    CONFIG_SPECS,
    SAMPLING_ENV_KEYS,
)
from penna.context.config import (
    PROFILE_REGISTRY,
    SETTING_DEFS,
    USER_SCOPE_KEYS,
    compaction_for,
    config_value,
    profile_guards,
    resolve_config_settings,
)
from penna.context.settings import (
    SCOPES,
    Scope,
    load_settings,
    reset_constant,
    reset_setting,
    save_constant,
    save_setting,
)
from penna.context.user_file import slot_for_setting
from penna.model.sampling import Sampling
from penna.runtime.core.loop import install_hook_runners

if TYPE_CHECKING:
    from penna.context.config import Config
    from penna.context.settings import Settings
    from penna.model.client import ModelClient
    from penna.runtime.agent.agent import Agent


_LIVE_VALUES: dict[str, Callable[[App], object]] = {
    "model": lambda app: getattr(app.agent.scope.model, "name", "") or (config_value(app.cfg, "model") if app.cfg is not None else ""),
    "effort": lambda app: config_value(app.cfg, "effort") if app.cfg is not None else "",
    "permission_mode": lambda app: app.agent.config.mode,
    "language": lambda app: app.agent.config.language,
    "max_turns": lambda app: app.agent.config.max_turns,
}

_NEXT_START_KEYS = ("browser", "worktrees", "provider")

_LEGACY_KEYS = {"ip": "base_url", "host": "base_url", "url": "base_url", "base_url": "base_url",
                "base-url": "base_url", "endpoint": "base_url",
                "api-key": "api_key", "api_key": "api_key", "apikey": "api_key", "key": "api_key",
                "model": "model"}

_LEGACY_MESSAGES = {"base_url": "端點位址已切換為 {}", "api_key": "API Key 已更新為 {}", "model": "模型已切換為 {}"}

CONFIG_USAGE = ("用法：/config list | /config get <鍵> | /config set <鍵> <值> [--scope user|project|local] | "
                "/config reset <鍵> [--scope user|project|local]（預設 user；寫專案檔用 --scope local|project；空字串寫 \"\"）| "
                "/config reload（重新讀設定檔：手動改過 JSON 後用）")

def live_config_value(app: App, key: str) -> object:
    getter = _LIVE_VALUES.get(key)
    if getter is not None:
        return getter(app)
    return config_value(app.cfg, key) if app.cfg is not None else None

_COMPACTION_KEYS: frozenset[str] = frozenset({
    "context_tokens",
    "compact_keep_recent",
    "compact_threshold",
    "compact_clear_ratio",
    "compaction_strategy",
    "compact_precompute_ratio",
    "compact_swap_cap_tokens",
    "compact_shard_min_tokens",
    "compact_user_messages_budget",
})

_SPINNER_KEYS: frozenset[str] = frozenset({
    "thinking_visual",
    "spinner_preset",
    "spinner_custom_frames",
    "spinner_interval_ms",
    "spinner_ping_pong",
    "spinner_shimmer",
    "prefers_reduced_motion",
})

_MODEL_ENDPOINT_KEYS: frozenset[str] = frozenset({"model", "base_url", "api_key"})

def _apply_memory_setting(cfg: Config, agent: Agent, key: str, value: object) -> str | None:
    if key in PROFILE_REGISTRY:
        agent.reconfigure(guards=profile_guards(cfg))
        if key == "memory_select":
            cfg.memory_recall = "auto" if value else "index_only"
            agent.reconfigure(memory_select=bool(value), memory_recall=cfg.memory_recall)
    if key == "memory_recall":
        cfg.memory_select = value != "index_only"
        agent.reconfigure(memory_recall=value, memory_select=cfg.memory_select)
    elif key == "auto_memory":
        agent.reconfigure(memory_extraction=bool(value and cfg.memory_extraction and not cfg.restrict_project))
        return "（記憶載入與否會在下次啟動時套用）"
    elif key == "memory_extraction":
        agent.reconfigure(memory_extraction=bool(cfg.auto_memory and value and not cfg.restrict_project))
    elif key == "memory_extraction_skip_external":
        agent.reconfigure(memory_extraction_skip_external=bool(value))
    return None

def _apply_model_endpoint(agent: Agent, model: ModelClient | None, key: str, value: object) -> None:
    if model is not None and hasattr(model, "reconfigure"):
        model.reconfigure(**{key: value})
        if key == "api_key":
            agent.services.child_env.register_credential(str(value))
        if key == "base_url":
            agent.services.model_pool.wire()
    elif key == "model" and model is not None:
        model.name = str(value)

def _apply_compaction(cfg: Config, agent: Agent, key: str, value: object) -> None:
    if key == "context_tokens":
        cfg.context_explicit = value != int_constant("DEFAULT_CONTEXT_WINDOW")
        agent.services.model_pool.set_window_setting(value if isinstance(value, int) and cfg.context_explicit else None)
    agent.reconfigure(compaction=compaction_for(cfg))

def _apply_llm_judges(app: App, agent: Agent, value: object) -> None:
    enabled = bool(value)
    agent.reconfigure(llm_judges_enabled=enabled)
    hooks_mgr = getattr(agent.services, "hooks", None)
    if hooks_mgr is not None:
        hooks_mgr.prompt_hooks_enabled = enabled
        if not enabled:
            hooks_mgr.prompt_runner = None
        elif getattr(getattr(agent, "scope", None), "tools", None) is not None:
            install_hook_runners(agent)
    if getattr(getattr(agent, "scope", None), "tools", None) is not None:
        sync_agent_models(app, "llm_judges_enabled changed")

def _apply_repetition(cfg: Config, agent: Agent, model: ModelClient | None) -> None:
    pool = agent.services.model_pool
    pool.set_repetition_config(repetition_config(cfg, pool.repetition_config))
    if model is not None and hasattr(model, "repetition_config"):
        model.repetition_config = repetition_config(cfg, model.repetition_config)

def _as_scope(raw: str) -> Scope:
    if raw == "user":
        return "user"
    if raw == "project":
        return "project"
    if raw == "local":
        return "local"
    raise ValueError(f"未知範圍 {raw!r}；可用 {', '.join(SCOPES)}")


def _as_number(value: object, default: int | float) -> int | float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return default


def _as_positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _req_str(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{key} expects str, got {type(value).__name__}")
    return value


def _opt_str(key: str, value: object) -> str | None:
    if value is None:
        return None
    return _req_str(key, value)


def _req_int(key: str, value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{key} expects int, got {type(value).__name__}")
    return value


def _opt_int(key: str, value: object) -> int | None:
    if value is None:
        return None
    return _req_int(key, value)


def _req_float(key: str, value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{key} expects float, got {type(value).__name__}")
    return float(value)


def _opt_float(key: str, value: object) -> float | None:
    if value is None:
        return None
    return _req_float(key, value)


def _req_bool(key: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{key} expects bool, got {type(value).__name__}")
    return value


def _opt_dict(key: str, value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError(f"{key} expects dict | None, got {type(value).__name__}")
    return {str(k): v for k, v in value.items()}


def _set_core_config_field(cfg: Config, key: str, value: object) -> bool:
    if key == "language":
        cfg.language = _req_str(key, value)
    elif key == "permission_mode":
        cfg.mode = _req_str(key, value)
    elif key == "max_turns":
        cfg.max_turns = _req_int(key, value)
    elif key == "max_query_tokens":
        cfg.max_query_tokens = _req_int(key, value)
    elif key == "compaction_strategy":
        cfg.compaction_strategy = _req_str(key, value)
    elif key == "compact_threshold":
        cfg.compact_threshold = _req_float(key, value)
    elif key == "compact_clear_ratio":
        cfg.compact_clear_ratio = _req_float(key, value)
    elif key == "compact_precompute_ratio":
        cfg.compact_precompute_ratio = _req_float(key, value)
    elif key == "compact_keep_recent":
        cfg.compact_keep_recent = _req_int(key, value)
    elif key == "compact_swap_cap_tokens":
        cfg.compact_swap_cap_tokens = _req_int(key, value)
    elif key == "compact_shard_min_tokens":
        cfg.compact_shard_min_tokens = _req_int(key, value)
    elif key == "compact_user_messages_budget":
        cfg.compact_user_messages_budget = _req_int(key, value)
    else:
        return False
    return True


def _set_feature_config_field(cfg: Config, key: str, value: object) -> bool:
    if key == "auto_memory":
        cfg.auto_memory = _req_bool(key, value)
    elif key == "memory_recall":
        cfg.memory_recall = _req_str(key, value)
    elif key == "memory_select":
        cfg.memory_select = _req_bool(key, value)
    elif key == "memory_extraction":
        cfg.memory_extraction = _req_bool(key, value)
    elif key == "memory_extraction_skip_external":
        cfg.memory_extraction_skip_external = _req_bool(key, value)
    elif key == "repetition_guard":
        cfg.repetition_guard = _req_bool(key, value)
    elif key == "repetition_max_repeats":
        cfg.repetition_max_repeats = _req_int(key, value)
    elif key == "repetition_max_chars":
        cfg.repetition_max_chars = _req_int(key, value)
    elif key == "loop_guard_rules":
        cfg.loop_guard_rules = _req_bool(key, value)
    elif key == "loop_guard_state":
        cfg.loop_guard_state = _req_bool(key, value)
    elif key == "loop_guard_llm":
        cfg.loop_guard_llm = _req_bool(key, value)
    elif key == "browser":
        cfg.browser = _req_bool(key, value)
    elif key == "worktrees":
        cfg.worktrees = _req_bool(key, value)
    elif key == "llm_judges_enabled":
        cfg.llm_judges_enabled = _req_bool(key, value)
    else:
        return False
    return True


def _set_ui_sandbox_config_field(cfg: Config, key: str, value: object) -> bool:
    if key == "sandbox_backend":
        cfg.sandbox_backend = _req_str(key, value)
    elif key == "sandbox_allow_network":
        cfg.sandbox_allow_network = _req_bool(key, value)
    elif key == "sandbox_allowed_domains":
        cfg.sandbox_allowed_domains = _req_str(key, value)
    elif key == "sandbox_docker_image":
        cfg.sandbox_docker_image = _req_str(key, value)
    elif key == "sandbox_wsl_distro":
        cfg.sandbox_wsl_distro = _req_str(key, value)
    elif key == "trace_enabled":
        cfg.trace_enabled = _req_bool(key, value)
    elif key == "trace_dir":
        cfg.trace_dir = _req_str(key, value)
    elif key == "show_turn_telemetry":
        cfg.show_turn_telemetry = _req_bool(key, value)
    elif key == "thinking_display":
        cfg.thinking_display = _req_str(key, value)
    elif key == "thinking_visual":
        cfg.thinking_visual = _req_str(key, value)
    elif key == "spinner_preset":
        cfg.spinner_preset = _req_str(key, value)
    elif key == "spinner_custom_frames":
        cfg.spinner_custom_frames = _req_str(key, value)
    elif key == "spinner_interval_ms":
        cfg.spinner_interval_ms = _req_int(key, value)
    elif key == "spinner_ping_pong":
        cfg.spinner_ping_pong = _req_bool(key, value)
    elif key == "spinner_shimmer":
        cfg.spinner_shimmer = _req_bool(key, value)
    elif key == "prefers_reduced_motion":
        cfg.prefers_reduced_motion = _req_bool(key, value)
    else:
        return False
    return True


def _set_model_config_field(cfg: Config, key: str, value: object) -> bool:
    if key == "model":
        cfg.model = _req_str(key, value)
    elif key == "base_url":
        cfg.base_url = _req_str(key, value)
    elif key == "api_key":
        cfg.api_key = _req_str(key, value)
    elif key == "provider":
        cfg.provider = _req_str(key, value)
    elif key == "context_tokens":
        cfg.context_tokens = _req_int(key, value)
    elif key == "temperature":
        cfg.temperature = _req_float(key, value)
    elif key == "top_p":
        cfg.top_p = _opt_float(key, value)
    elif key == "top_k":
        cfg.top_k = _opt_int(key, value)
    elif key == "min_p":
        cfg.min_p = _opt_float(key, value)
    elif key == "presence_penalty":
        cfg.presence_penalty = _opt_float(key, value)
    elif key == "repetition_penalty":
        cfg.repetition_penalty = _opt_float(key, value)
    elif key == "max_tokens":
        cfg.max_tokens = _opt_int(key, value)
    elif key == "seed":
        cfg.seed = _opt_int(key, value)
    elif key == "extra_body":
        cfg.extra_body = _opt_dict(key, value)
    elif key == "effort":
        cfg.effort = _opt_str(key, value)
    else:
        return False
    return True


def _set_config_field(cfg: Config, key: str, value: object) -> None:
    if (
        _set_core_config_field(cfg, key, value)
        or _set_feature_config_field(cfg, key, value)
        or _set_ui_sandbox_config_field(cfg, key, value)
        or _set_model_config_field(cfg, key, value)
    ):
        return
    raise KeyError(f"Unknown config key: {key!r}")


def _apply_spinner(app: App, cfg: Config) -> None:
    screen = getattr(app.input_layer, "screen", None)
    if screen is not None and hasattr(screen, "set_spinner_spec"):
        screen.set_spinner_spec(spinner_spec_from_config(cfg))
    refresh_screen(app)

def apply_config(app: App, key: str, value: object) -> str:
    cfg, agent, model = app.cfg, app.agent, app.agent.scope.model
    if key == "base_url" and model is not None:
        provider = str(getattr(model, "provider", "") or "")
        if provider:
            cur_url = str(getattr(model, "base_url", "") or "")
            return (f"（這次對話的模型走雲端 provider {provider}，不會在對話中換位址，仍連 {mask_url_password(cur_url)}："
                    "雲端金鑰只送到官方位址，或啟動時 --base-url 指定的位址）")
    if key == "provider":
        return "（下次啟動生效）"
    if cfg is None:
        raise RuntimeError("app.cfg is not initialized")
    _set_config_field(cfg, key, value)
    memory_note = _apply_memory_setting(cfg, agent, key, value)
    if memory_note is not None:
        return memory_note
    if key in _MODEL_ENDPOINT_KEYS:
        _apply_model_endpoint(agent, model, key, value)
    elif key == "temperature" and model is not None and hasattr(model, "temperature"):
        model.temperature = value
    elif key in SAMPLING_ENV_KEYS:
        agent.services.model_pool.set_base_sampling(Sampling.from_config(cfg))
    elif key == "max_turns":
        agent.reconfigure(max_turns=value)
    elif key == "max_query_tokens":
        agent.reconfigure(token_budget=value or "auto")
    elif key in _COMPACTION_KEYS:
        _apply_compaction(cfg, agent, key, value)
    elif key == "language":
        agent.reconfigure(language=value)
    elif key == "permission_mode":
        agent.reconfigure(mode=value, **mode_changes(agent.config.mode, str(value)))
    elif key == "llm_judges_enabled":
        _apply_llm_judges(app, agent, value)
    elif key.startswith("repetition_"):
        _apply_repetition(cfg, agent, model)
    elif key == "show_turn_telemetry":
        enabled = bool(value)
        cfg.show_turn_telemetry = enabled
        if app.renderer is not None:
            app.renderer.show_turn_telemetry = enabled
    elif key == "thinking_display":
        mode_str = str(value)
        cfg.thinking_display = mode_str
        if app.renderer is not None:
            app.renderer.thinking_display = mode_str
    elif key in _SPINNER_KEYS:
        _apply_spinner(app, cfg)
    elif key in _NEXT_START_KEYS:
        return "（下次啟動生效）"
    return ""

def remember_applied(app: App, key: str, value: object) -> None:
    """/config reload applies only the keys a settings file changed: a value written and applied here is not one of them."""
    if app.cfg is not None and isinstance(getattr(app.cfg, "resolved_values", None), dict):
        app.cfg.resolved_values[key] = value

def apply_and_record(app: App, key: str, value: object, scope: str, source: str) -> str:
    old = live_config_value(app, key)
    note = apply_config(app, key, value)
    record_setting(app, scope, key, old, value, source)
    remember_applied(app, key, value)
    return note

def parse_scope(rest: str, default: str = "user") -> tuple[list[str], Scope]:
    try:
        tokens = shlex.split(rest, posix=False)
    except ValueError:
        tokens = rest.split()
    words, scope, it = [], default, iter(tokens)
    for w in it:
        if w == "--scope":
            scope = next(it, "")
        elif w.startswith("--scope="):
            scope = w.split("=", 1)[1]
        else:
            words.append(w)
    return words, _as_scope(scope)

def _config_key(app: App, words: list[str], usage: str) -> str | None:
    if not words:
        app.console.print(Text(usage, style="yellow"))
        return None
    if words[0] not in CONFIG_SPECS:
        app.console.print(Text(f"未知設定鍵 {words[0]}；/config list 查看可調整的設定", style="red"))
        return None
    return words[0]

def profile_default(app: App, key: str) -> object:
    """A model-profile switch with no source gets its value from the running model profile, not the local default."""
    row = PROFILE_REGISTRY[key]
    return row.local if getattr(app.cfg, "model_profile", "local") == "local" else row.frontier

def _scope_text(source: Resolved) -> str:
    """「project」「環境變數 AGENT_MODEL」「—」: where the value in force comes from."""
    if source.generated:
        return "user（自動產生）"
    return source.source if source.source in JSON_SOURCES else "—" if source.source == "default" else describe(source)

def _source_cell(source: Resolved) -> str:
    """The short source label. A Generated Default reads as 「user（自動產生）」."""
    return short_label(source) + ("*" if visible_shadowed(source) else "")

def _config_list(app: App, rest: str = "", *, show_usage: bool = True) -> Result:
    c = app.console
    sources = effective_sources(app)
    accent = current_theme().accent
    rows: list[list[str | Text]] = []
    visible_by_group: dict[str, list[str]] = {g.id: [] for g in CONFIG_GROUPS}
    hidden_keys: list[str] = []
    for key, spec in CONFIG_SPECS.items():
        if key in HIDDEN_CONFIG_UI_KEYS:
            hidden_keys.append(key)
        else:
            visible_by_group.setdefault(spec.group, []).append(key)

    def _entry_row(key: str) -> list[str | Text]:
        spec = CONFIG_SPECS[key]
        mark = Text("重啟", style="yellow") if spec.restart_bound else Text("")
        return [key, spec.format(live_config_value(app, key)), _source_cell(sources[key]),
                Text(spec.description, style="dim"), mark]

    for grp in CONFIG_GROUPS:
        keys = visible_by_group.get(grp.id) or []
        if not keys:
            continue
        rows.append([Text(f"── {grp.title}", style=f"bold {accent}"), Text(""), Text(""),
                     Text(grp.description, style="dim"), Text("")])
        for key in keys:
            rows.append(_entry_row(key))
    if hidden_keys:
        rows.append([Text("── 模型與進階／相容設定", style=f"bold {accent}"), Text(""), Text(""),
                     Text("已移至 /model 或常數的相容設定（隱藏於 /settings）", style="dim"), Text("")])
        for key in hidden_keys:
            rows.append(_entry_row(key))

    subtitle = ("來源由高到低：flag 命令列 > env 環境變數 > local > proj.env 專案 .env > project > user > "
                "user.env ~/.penna/.env > user（自動產生）> pkg.env > —（內建預設）；* ＝ 有較低來源的值被蓋過")
    if show_usage:
        subtitle += "，用 /config get <鍵> 看細節"
    c.print(section(c, f"可調整的設定（{len(CONFIG_SPECS)} 個）",
                    data_table(["設定鍵", "目前值", "來源", "說明", "標記"], rows, align="left", wrap_columns=(3,)),
                    subtitle=subtitle))
    if show_usage:
        c.print(Text(CONFIG_USAGE, style="dim"))
    return Result()

def _config_get(app: App, rest: str) -> Result:
    key = _config_key(app, rest.split(), "用法：/config get <鍵>")
    if key is None:
        return Result(error=True)
    spec = CONFIG_SPECS[key]
    source = effective_sources(app)[key]
    app.console.print(f"{key} = {spec.format(live_config_value(app, key))}（範圍：{_scope_text(source)}）", soft_wrap=True)
    app.console.print(Text(f"  {spec.description}", style="dim"), soft_wrap=True)
    if source.generated:
        app.console.print(Text(f"  user 設定檔裡的 {key} 是 Penna 自動寫的內建預設值，不是你的選擇；"
                               f"/config set {key} <值> --scope user 之後，升級時才不會被新的預設值取代", style="dim"),
                          soft_wrap=True)
    if source.shadowed:
        app.console.print(Text(f"  被蓋過、沒有生效的值：{shadow_summary(source, spec.format)}", style="yellow"),
                          soft_wrap=True)
    return Result()

@dataclass
class ConfigChange:
    message: str
    style: str
    error: bool = False
    changed: bool = False
    value: object = None
    head: str = ""              # 寫入結果的前半句（「已寫入 user：<路徑>」之類），舊的 /settings 用它組自己的訊息
    live: str = ""              # 套用到這次對話時的附註

def change_config(app: App, key: str, raw: object, scope: str = "user", source: str = "/config set") -> ConfigChange:
    try:
        target_scope = _as_scope(scope)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    if is_remote_app(app) and target_scope in ("project", "local"):
        return ConfigChange(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, "red", error=True)
    spec = CONFIG_SPECS[key]
    value: object
    try:
        if key == "base_url":
            value = validate_base_url(str(raw or ""))
        else:
            value = spec.coerce(raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    workdir = app.agent.scope.workdir
    user_only = key in USER_SCOPE_KEYS
    if user_only and target_scope != "user":
        if key == "llm_judges_enabled" and not value:
            pass  # 專案/本機設定允許明確關閉 llm_judges_enabled
        else:
            return ConfigChange(f"{key} 只能寫入使用者設定檔（--scope user），不可設定於 {target_scope}", "red", error=True)
    path = scope_path(app, target_scope)
    try:
        saved = save_setting(key, value, target_scope, workdir, path=path)
    except (ValueError, OSError) as e:                     # 金鑰存不進 ~/.penna/.env（訊息不含金鑰）或設定檔不可寫
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        note = apply_and_record(app, key, value, "session", source)
        return ConfigChange(f"{key} = {spec.format(value)}（無法寫入設定檔，僅本次對話有效：{path}）{note}", "yellow",
                            error=True, changed=True, value=value, head=f"無法寫入設定檔，僅本次對話有效：{path}", live=note)
    blocked = "" if user_only else written_value_notice(effective_sources(app)[key], target_scope,
                                                        lambda _v: spec.format(live_config_value(app, key)))
    if blocked:
        return ConfigChange(f"已寫入 {target_scope}：{path}；{blocked}", "yellow", head=f"已寫入 {target_scope}：{path}")
    note = apply_and_record(app, key, value, target_scope, source)
    where = f"已寫入 {target_scope}：{path}" + ("；金鑰存在 ~/.penna/.env（PENNA_KEY_DEFAULT）" if key == "api_key" else "")
    return ConfigChange(f"{key} = {spec.format(value)}（{where}）{note}", "green",
                        changed=True, value=value, head=where, live=note)

def _config_set(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    if is_remote_app(app) and scope in ("project", "local"):
        c.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
        return Result(error=True)
    key = _config_key(app, words, "用法：/config set <鍵> <值> [--scope user|project|local]")
    if key is None:
        return Result(error=True)
    if len(words) < 2:
        c.print(Text(f"請提供 {key} 的值（空字串請寫 \"\"）", style="yellow"))
        return Result(error=True)
    val_tokens = words[1:]
    raw = " ".join(val_tokens)
    if len(val_tokens) == 1 and len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    ch = change_config(app, key, raw, scope)
    c.print(Text(ch.message, style=ch.style), soft_wrap=True)
    if key in _MOVED_MODEL_CONFIG_KEYS and not ch.error:
        c.print(Text("提示：此參數已移至 /model 的節點設定，這裡只作全域備援。", style="dim"), soft_wrap=True)
    return Result(error=ch.error)

def _config_reset(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    if is_remote_app(app) and scope in ("project", "local"):
        c.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
        return Result(error=True)
    key = _config_key(app, words, "用法：/config reset <鍵> [--scope user|project|local]")
    if key is None:
        return Result(error=True)
    if key in USER_SCOPE_KEYS:
        scope = "user"
    workdir, spec = app.agent.scope.workdir, CONFIG_SPECS[key]
    winner = effective_sources(app)[key].source
    removed = reset_setting(key, scope, workdir)
    kept_in_file = scope == "user" and slot_for_setting(key) is not None       # User 檔保持完整：還原＝寫回內建預設值
    if kept_in_file:
        head = f"已把 {scope} 範圍的 {key} 還原成內建預設值" if removed else f"{scope} 範圍的 {key} 已經是內建預設值"
    else:
        head = f"已從 {scope} 移除 {key}" if removed else f"{scope} 範圍沒有設定 {key}"
    if not removed or winner != scope:
        c.print(Text(f"{head}；目前值維持 {spec.format(live_config_value(app, key))}", style="yellow"),
                soft_wrap=True)
        return Result()
    after = effective_sources(app)[key]
    try:
        value = spec.coerce(profile_default(app, key) if after.source == "default" and key in PROFILE_REGISTRY
                            else after.value)
    except ValueError as e:
        c.print(Text(f"{head}；但回復後的值不合法，目前值維持不變：{e}", style="red"), soft_wrap=True)
        return Result()
    note = apply_and_record(app, key, value, scope, "/config reset")
    c.print(Text(f"{head}；目前值 {spec.format(value)}{note}", style="green"), soft_wrap=True)
    return Result()

_MOVED_MODEL_CONFIG_KEYS: frozenset[str] = frozenset({
    "context_tokens",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "max_tokens",
    "seed",
    "extra_body",
    "effort",
})

HIDDEN_CONFIG_UI_KEYS: frozenset[str] = frozenset({
    "model",
    "base_url",
    "api_key",
    "provider",
    *_MOVED_MODEL_CONFIG_KEYS,
    "memory_select",
    "compact_swap_cap_tokens",
    "compact_shard_min_tokens",
    "compact_user_messages_budget",
})

CONFIG_SLIDERS: dict[str, SliderSpec] = {
    "thinking_display": preset_slider(
        (("hidden", "隱藏"), ("collapsed", "折疊"), ("summary", "摘要"), ("full", "完整")),
        show_bar=True,
    ),
    "compact_threshold": numeric_slider(0.1, 1.0, 0.05),
    "compact_clear_ratio": numeric_slider(0.05, 1.0, 0.05),
    "compact_precompute_ratio": numeric_slider(0.1, 0.95, 0.05),
    "compact_keep_recent": numeric_slider(0, 50, 1, unit=" 輪"),
    "repetition_max_repeats": numeric_slider(2, 100, 1, unit=" 次"),
    "spinner_interval_ms": numeric_slider(60, 500, 20, unit="ms"),
    "max_turns": preset_slider(
        ((10, "10"), (20, "20"), (30, "30"), (50, "50"), (100, "100"), (200, "200")),
        allow_custom=True,
    ),
    "max_query_tokens": preset_slider(
        ((0, "自動"), (32_000, "32k"), (64_000, "64k"), (128_000, "128k"), (256_000, "256k"), (512_000, "512k")),
        allow_custom=True,
    ),
    "repetition_max_chars": preset_slider(
        ((4_000, "4k"), (8_000, "8k"), (16_000, "16k"), (32_000, "32k"), (64_000, "64k"), (128_000, "128k")),
        allow_custom=True,
    ),
    "language": preset_slider(
        (("繁體中文", "繁體中文"), ("English", "English"), ("日本語", "日本語"), ("", "關閉")),
        allow_custom=True,
        show_bar=False,
    ),
}

def config_rows(app: App) -> list[ConfigRow]:
    sources = effective_sources(app)
    group_rank = {g.id: i for i, g in enumerate(CONFIG_GROUPS)}
    rows: list[ConfigRow] = []
    with without_overrides():
        builtin_vals = {
            key: (SETTING_DEFS[key].default() if key in SETTING_DEFS else None)
            for key in CONFIG_SPECS
            if key not in HIDDEN_CONFIG_UI_KEYS
        }
    for key, spec in CONFIG_SPECS.items():
        if key in HIDDEN_CONFIG_UI_KEYS:
            continue
        live = live_config_value(app, key)
        choices = tuple(MODES) if key == "permission_mode" else spec.choices
        slider = CONFIG_SLIDERS.get(key)
        kind = "bool" if spec.kind == "bool" else ("slider" if slider is not None else ("choice" if choices else "text"))
        if spec.secret or live is None:
            raw = ""
        else:
            raw = json.dumps(live, ensure_ascii=False) if spec.kind == "json" else str(live)
        default_shown = spec.format(builtin_vals[key])
        rows.append(ConfigRow(
            key=key, shown=spec.format(live), raw=raw, kind=kind, choices=tuple(choices),
            current=live, scope=_source_cell(sources[key]), description=spec.description,
            secret=spec.secret, hidden=shadow_summary(sources[key], spec.format, with_generated=False),
            slider=slider, group=spec.group, restart_bound=spec.restart_bound,
            default_shown=default_shown,
        ))
    rows.sort(key=lambda r: group_rank.get(r.group, len(CONFIG_GROUPS)))
    return rows

def fmt_constant(spec: Constant, value: int | float) -> str:
    """A constant's value as people read it: 256,000 and 0.72; a float with no fraction reads as an integer."""
    if isinstance(value, float) and not value.is_integer():
        return f"{value:g}"
    return f"{int(value):,}"

def constant_formatter(spec: Constant) -> Callable[[int | float], str]:
    return lambda value: fmt_constant(spec, value)

def _raw_constant(value: int | float) -> str:
    return repr(value) if isinstance(value, float) else str(value)      # 編輯欄預填：不帶千分位，原樣能再解析

def constant_resolutions(app: App) -> tuple[dict[str, Resolved], Settings]:
    """Effective Source and Shadowed Values of every Operational Constant, from the settings files as they are now
    (only the three JSON layers carry constants, Q18), plus the loaded Settings (per-scope values and errors)."""
    remote = is_remote_app(app)
    settings = load_settings(
        app.agent.scope.workdir,
        restrict_project=True if remote else bool(getattr(app.cfg, "restrict_project", False)),
        include_project=not remote,
    )
    out = {name: resolve(name, [Candidate("default", spec.default)] +
                         [Candidate(scope, v, name) for scope, v in settings.constant_layers.get(name, {}).items()])
           for name, spec in CONSTANTS.items()}
    return out, settings

def constant_rows(app: App) -> list[ConstantRow]:
    resolved, settings = constant_resolutions(app)
    rows = []
    for name, spec in CONSTANTS.items():
        if name == "DEFAULT_CONTEXT_WINDOW":
            continue
        r = resolved[name]
        val = _as_number(r.value, spec.default)
        fmt = constant_formatter(spec)
        live = constant(name)
        pending = ""
        if live != val:
            pending = (f"執行中仍是 {fmt(live)}，下次啟動才生效" if spec.restart_bound
                       else f"執行中是 {fmt(live)}；/config reload 可套用")
        errors = settings.constant_errors.get(name, {})
        rows.append(ConstantRow(
            name=name, group=GROUPS[spec.group], shown=fmt(val), raw=_raw_constant(val),
            source=short_label(r) + ("*" if r.shadowed else ""), default=fmt(spec.default),
            bounds=f"{fmt(spec.minimum)} ~ {fmt(spec.maximum)}", restart_bound=spec.restart_bound,
            description=spec.description, kind="int" if spec.kind is int else "float",
            error="；".join(f"{scope} 範圍的值不採用（{msg}）" for scope, msg in errors.items()),
            hidden=shadow_summary(r, fmt), pending=pending, minimum=fmt(spec.minimum), maximum=fmt(spec.maximum)))
    return rows

def _parse_constant_text(spec: Constant, text: str) -> int | float:
    """The text a person typed as the constant's value (thousands separators allowed), checked against the registry."""
    clean = text.strip().replace(",", "").replace("_", "")
    number: int | float
    try:
        number = int(clean)
    except ValueError:
        try:
            number = float(clean)
        except ValueError:
            raise ValueError(f"{spec.name} 必須是{'整數' if spec.kind is int else '數字'}，收到 {text.strip()!r}") from None
    return spec.parse(number)

def _apply_constant(name: str, value: int | float) -> None:
    """Make one constant's new value live without touching the others (an earlier Restart-Bound edit stays pending)."""
    overrides = constant_overrides()
    overrides[name] = value
    set_constant_overrides(overrides)

def change_constant(app: App, name: str, raw: str | None, scope: str = "user", source: str = "settings_panel") -> ConfigChange:
    """Panel edit of one Operational Constant (`raw` None = reset): validate against the registry, write the `constants`
    block of `scope`, apply to this session unless Restart-Bound or shadowed, and say which source wins if it is not
    the one just written."""
    try:
        target_scope = _as_scope(scope)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    if is_remote_app(app) and target_scope in ("project", "local"):
        return ConfigChange(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, "red", error=True)
    spec = CONSTANTS[name]
    fmt = constant_formatter(spec)
    workdir, path = app.agent.scope.workdir, scope_path(app, target_scope)
    before, _ = constant_resolutions(app)
    if raw is None:
        return _reset_constant(app, spec, target_scope, path, before[name], source)
    try:
        value = _parse_constant_text(spec, raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    try:
        saved = save_constant(name, value, target_scope, workdir, path=path)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        return ConfigChange(f"{target_scope} 範圍的設定檔讀不進來或寫不進去，沒有修改：{path}", "red", error=True)
    where = f"已寫入 {target_scope}"                     # 面板的訊息只有一行：路徑不放，重點才不會被截掉
    if target_scope == "project" and getattr(app.cfg, "restrict_project", False):
        return ConfigChange(f"{name} = {fmt(value)}（{where}；專案尚未受信任，這一層的常數不會生效）", "yellow", head=where)
    after, _ = constant_resolutions(app)
    blocked = written_value_notice(after[name], target_scope, fmt)
    if blocked:
        return ConfigChange(f"{name}：{where}；{blocked}", "yellow", head=where)
    record_setting(app, target_scope, name, before[name].value, value, source)
    if spec.restart_bound:
        return ConfigChange(f"{name} = {fmt(value)}（{where}；下次啟動才生效）", "green", changed=True, value=value,
                            head=where, live="下次啟動才生效")
    _apply_constant(name, value)
    return ConfigChange(f"{name} = {fmt(value)}（{where}）", "green", changed=True, value=value, head=where)

def _reset_constant(app: App, spec: Constant, scope: Scope, path: Path, before: Resolved, source: str) -> ConfigChange:
    """Same meaning as /config reset: User Scope gets the built-in default written back, Project and Local lose the key."""
    name = spec.name
    fmt = constant_formatter(spec)
    removed = reset_constant(name, scope, app.agent.scope.workdir, path=path)
    head = (f"已把 {scope} 範圍的 {name} 還原成內建預設值" if scope == "user" else f"已從 {scope} 移除 {name}") if removed \
        else (f"{scope} 範圍的 {name} 已經是內建預設值" if scope == "user" else f"{scope} 範圍沒有設定 {name}")
    after = constant_resolutions(app)[0][name]
    after_val = _as_number(after.value, spec.default)
    if not removed or before.source != scope:
        return ConfigChange(f"{head}；目前值維持 {fmt(after_val)}", "yellow", head=head)
    record_setting(app, scope, name, before.value, after_val, source)
    if spec.restart_bound:
        return ConfigChange(f"{head}；目前值 {fmt(after_val)}（下次啟動才生效）", "green", changed=True,
                            value=after_val, head=head, live="下次啟動才生效")
    _apply_constant(name, after_val)
    return ConfigChange(f"{head}；目前值 {fmt(after_val)}", "green", changed=True, value=after_val, head=head)

async def open_settings(app: App, tab: str) -> bool:
    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None or not can_prompt(app):
        return False
    changes: list[tuple[str, str, object]] = []

    def on_set(key: str, raw: object, scope: str) -> tuple[bool, str, str]:
        ch = change_config(app, key, raw, scope, "settings_panel")
        if ch.changed:
            changes.append((scope, key, ch.value))
        return not ch.error, ch.message, ch.style

    def view(builder: Callable[[App, Console], list[RenderableType]]) -> Callable[[int], list[Fragments]]:
        return lambda width: rich_lines(builder(app, _measure_console(app, width)), width)

    constant_changes: list[tuple[str, str, int | float, bool]] = []

    def on_constant(name: str, raw: str | None, scope: str) -> tuple[bool, str, str]:
        ch = change_constant(app, name, raw, scope)
        if ch.changed:
            constant_changes.append((scope, name, _as_number(ch.value, CONSTANTS[name].default), raw is None))
        return not ch.error, ch.message, ch.style

    panel = SettingsPanel(tab=tab, rows=lambda: config_rows(app), on_set=on_set, constants=lambda: constant_rows(app),
                          on_constant=on_constant, models=build_models_callbacks(app),
                          views={"Status": view(status_view), "Usage": view(usage_view), "Stats": view(stats_view)})
    try:
        opened = await opener(panel)
    finally:
        probe_tasks = [t for t in panel._probe_tasks if isinstance(t, asyncio.Task)]
        panel.close_panel()
        if probe_tasks:
            await asyncio.gather(*probe_tasks, return_exceptions=True)
    if not opened:
        return False
    if changes:
        latest = {(scope, k): v for scope, k, v in changes}
        for scope in UI_SCOPE_CYCLE:
            shown = "、".join(f"{k} = {CONFIG_SPECS[k].format(v)}" for (sc, k), v in latest.items() if sc == scope)
            if shown:
                app.console.print(Text(f"已修改設定（{scope}）：{shown}", style="green"), soft_wrap=True)
    if constant_changes:
        latest_constant = {(scope, name, reset): v for scope, name, v, reset in constant_changes}
        for scope in SCOPES:
            for reset, label, arrow in ((False, "已修改常數", "="), (True, "已還原常數", "→")):
                shown = "、".join(f"{name} {arrow} {fmt_constant(CONSTANTS[name], v)}"
                                 for (sc, name, rs), v in latest_constant.items() if sc == scope and rs == reset)
                if shown:
                    app.console.print(Text(f"{label}（{scope}）：{shown}", style="green"), soft_wrap=True)
    if panel.model_changes:
        for entry in panel.model_changes:
            app.console.print(Text(entry, style="green"), soft_wrap=True)
    return True

def _measure_console(app: App, width: int) -> Console:
    import io

    enc = getattr(app.console, "encoding", None) or "utf-8"
    file = type("EncodedStringIO", (io.StringIO,), {"encoding": enc})()
    return Console(file=file, width=width, force_terminal=True, highlight=False)

def _reload_constants_report(
    constants_before: dict[str, int | float],
    file_constants: dict[str, int | float],
) -> list[str]:
    report: list[str] = []
    for name, cspec in CONSTANTS.items():
        now = constant(name)
        if now != constants_before[name]:
            report.append(f"常數 {name}：{constants_before[name]} → {now}")
        if cspec.restart_bound:
            wanted = file_constants.get(name, cspec.default)
            if wanted != now:
                report.append(f"常數 {name}：檔案裡是 {wanted}，執行中仍是 {now}（下次啟動才生效，這次沒有套用）")
    return report


def _config_reload(app: App, rest: str) -> Result:
    """Re-read the settings files and apply what a hand edit changed (no file watcher, Q19). Only keys whose value in
    force changed because of the files are applied: a session-only switch (/language, Shift+Tab) stays as it is."""
    c, cfg = app.console, app.cfg
    constants_before = {name: constant(name) for name in CONSTANTS}
    remote = is_remote_app(app)
    settings = load_settings(
        app.agent.scope.workdir,
        restrict_project=True if remote else bool(getattr(cfg, "restrict_project", False)),
        include_project=not remote,
    )
    for err in settings.errors:
        c.print(Text(f"設定檔讀取失敗：{err}", style="red"), soft_wrap=True)
    if settings.unreadable:         # 讀不進來的檔案會讓它那一層的值全部消失：套用的話會把目前的設定退回較低層
        c.print(Text("有設定檔讀不進來（見上方），這次沒有套用任何變動；修好後再 /config reload", style="red"), soft_wrap=True)
        return Result(error=True)
    live_overrides = constant_overrides()
    applied = {n: v for n, v in settings.constants.items() if not CONSTANTS[n].restart_bound}
    applied.update({n: v for n, v in live_overrides.items() if n in CONSTANTS and CONSTANTS[n].restart_bound})
    set_constant_overrides(applied)         # 重啟才生效的常數維持執行中的值；檔案裡的新值只報告，不套用
    resolved = resolve_config_settings(getattr(cfg, "source_inputs", None) or SourceInputs(), settings.layers,
                                       settings.generated_settings())
    old_global_conc = cfg.max_concurrent_model_calls if cfg is not None else None
    raw_global_conc: object = (
        resolved["max_concurrent_model_calls"].value
        if "max_concurrent_model_calls" in resolved
        else old_global_conc
    )
    new_global_conc = _as_positive_int(raw_global_conc)
    if cfg is not None:
        cfg.max_concurrent_model_calls = new_global_conc
    remembered = getattr(cfg, "resolved_values", None)
    if not isinstance(remembered, dict):
        remembered = {}
    lines: list[str] = []
    for key, spec in CONFIG_SPECS.items():
        new = resolved[key].value
        old = live_config_value(app, key)
        if remembered.get(key, old) == new:
            remembered[key] = new
            continue
        if settings.nodes and key in ("base_url", "model", "api_key") and resolved[key].source == "default":
            remembered[key] = new
            continue
        try:
            note = apply_config(app, key, new)
        except (ValueError, TypeError, AttributeError) as e:
            lines.append(f"{key}：新值 {spec.format(new)} 套用失敗（{e}）")
            continue
        record_setting(app, resolved[key].source if resolved[key].source in JSON_SOURCES else "session", key, old, new,
                       "/config reload")
        remembered[key] = new
        lines.append(f"{key}：{spec.format(old)} → {spec.format(new)}{note}")
    if cfg is not None:
        cfg.resolved_values = remembered
    lines.extend(_reload_constants_report(constants_before, settings.constants))

    new_fg_sub = int_constant("MAX_CONCURRENT_SUBAGENTS")
    new_bg_tasks = int_constant("MAX_BACKGROUND_TASKS")
    new_bg_explicit = "MAX_BACKGROUND_TASKS" in constant_overrides()
    if hasattr(app.agent, "reconfigure"):
        app.agent.reconfigure(
            max_concurrent_subagents=new_fg_sub,
            max_background_tasks=new_bg_tasks,
            max_background_tasks_explicit=new_bg_explicit,
        )

    pool = getattr(getattr(app.agent, "services", None), "model_pool", None)
    node_changes: list[str] = []
    if pool is not None and hasattr(pool, "reload_from_settings"):
        gc_arg = (new_global_conc or 0) if new_global_conc != old_global_conc else None
        node_changes = pool.reload_from_settings(settings, global_concurrency=gc_arg, cfg=cfg)
        lines.extend(node_changes)

    concurrency_changed = (
        constant("MAX_CONCURRENT_SUBAGENTS") != constants_before["MAX_CONCURRENT_SUBAGENTS"]
        or constant("MAX_BACKGROUND_TASKS") != constants_before["MAX_BACKGROUND_TASKS"]
        or new_global_conc != old_global_conc
    )
    if node_changes or concurrency_changed:
        sync_agent_models(app, "/config reload")
    if lines:
        c.print(Text("已重新讀取設定檔，有變動的項目：", style="green"))
        for line in lines:
            c.print(Text(f"  {line}", style="green"), soft_wrap=True)
    else:
        c.print(Text("已重新讀取設定檔，沒有需要套用的變動", style="green"))
    c.print(Text("hooks、MCP 伺服器、權限規則與 skillPaths 不會在這裡重讀，改了要重新啟動 penna", style="dim"), soft_wrap=True)
    return Result(error=bool(settings.errors))

_CONFIG_SUBCOMMANDS: dict[str, Callable[[App, str], Result]] = {
    "list": _config_list, "get": _config_get, "set": _config_set, "reset": _config_reset, "reload": _config_reload,
}

def run_config_subcommand(sub: str, rest: str, app: App) -> Result | None:
    handler = _CONFIG_SUBCOMMANDS.get(sub.lower())
    return handler(app, rest) if handler is not None else None

@command("/settings", "",
         "開啟 Settings 頁，用方向鍵選設定、Enter 修改（別名 /config）", "config", aliases=("/config",))
async def cmd_settings(app: App, args: str) -> Result | None:
    raw = args.strip()
    path = scope_path(app, MODEL_SCOPE_DEFAULT)
    if not raw and await open_settings(app, "Config"):
        return Result()
    if not raw:
        cfg = app.cfg
        if cfg is None:
            return _config_list(app, show_usage=False)
        rows = [
            ("端點位址", mask_url_password(cfg.base_url)),
            ("API Key", CONFIG_SPECS["api_key"].format((cfg.api_key or "").strip())),
            ("模型", getattr(app.agent.scope.model, "name", "") or cfg.model or "(未設定)"),
            ("上下文視窗", f"{effective_window(app.agent, cfg):,} tokens"),
            ("寫入位置（預設 user）", str(path)),
        ]
        app.console.print(section(app.console, "模型與端點設定", kv_table(rows)))
        app.console.print(Text("於互動終端執行 /settings 可用面板調整；金鑰只寫進 ~/.penna/.env。", style="dim"))
        return _config_list(app, show_usage=False)

    sub, _, val = raw.partition(" ")
    sub_l = sub.lower()
    handler = _CONFIG_SUBCOMMANDS.get(sub_l)
    if handler is not None:
        return handler(app, val)
    if is_remote_app(app) and (sub_l == "--scope" or sub_l.startswith("--scope=")):
        try:
            _, parsed_scope = parse_scope(raw, MODEL_SCOPE_DEFAULT)
        except ValueError as e:
            app.console.print(Text(str(e), style="red"))
            return Result(error=True)
        if parsed_scope in ("project", "local"):
            app.console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
            return Result(error=True)
    try:
        words, scope = parse_scope(val, MODEL_SCOPE_DEFAULT)
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result(error=True)
    if is_remote_app(app) and scope in ("project", "local"):
        app.console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
        return Result(error=True)
    val = " ".join(words).strip()
    if not val:
        app.console.print(Text(f"請提供 {sub} 的值，例如：/settings ip 127.0.0.1:8080", style="yellow"))
        return Result(error=True)
    key = _LEGACY_KEYS.get(sub_l)
    if key is None:
        app.console.print(Text(f"未知設定項目 {sub}；支援 ip、api-key、model，或 /config set <鍵> <值>", style="red"))
        return Result(error=True)
    ch = change_config(app, key, val, scope, "/settings")
    if not ch.changed:                      # 值不合格、金鑰存不進 .env，或高一層的來源優先（只寫了檔）
        app.console.print(Text(ch.message, style=ch.style), soft_wrap=True)
        return Result(error=ch.error)
    shown = CONFIG_SPECS[key].format(ch.value)
    if ch.live:
        app.console.print(Text(f"{key} = {shown} （{ch.head}）{ch.live}", style="yellow"), soft_wrap=True)
        return None
    app.console.print(Text(f"{_LEGACY_MESSAGES[key].format(shown)} （{ch.head}）", style="green"), soft_wrap=True)
    return None
