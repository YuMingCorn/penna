from __future__ import annotations

from typing import TYPE_CHECKING
import json
import shlex

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from rich.console import Console
from rich.text import Text
from ...config.defaults import (
    CONSTANTS,
    Constant,
    GROUPS,
    constant,
    constant_overrides,
    int_constant,
    set_constant_overrides,
)
from ...config.primitives import env_str
from ...config.sources import (
    JSON_SOURCES,
    Candidate,
    Resolved,
    resolve,
    SourceInputs,
    describe,
    shadow_summary,
    short_label,
    visible_shadowed,
    written_value_notice,
)
from ...context.config import (
    CONFIG_FIELD,
    CONFIG_SPECS,
    PROFILE_REGISTRY,
    SAMPLING_ENV_KEYS,
    USER_SCOPE_KEYS,
    compaction_for,
    config_value,
    mask_url_password,
    profile_guards,
    resolve_config_settings,
)
from ...context.settings import (
    SCOPES,
    load_settings,
    reset_constant,
    reset_setting,
    save_constant,
    save_setting,
)
from ...context.user_file import slot_for_setting
from ...permission.modes import MODES
from ...cli.render import data_table, kv_table, safe, section
from ..slider import SliderSpec, numeric_slider, preset_slider

from .registry import (
    App,
    MODEL_SCOPE_DEFAULT,
    Result,
    _ask,
    _can_prompt,
    _scope_path,
    command,
    mode_changes,
    record_setting,
    repetition_config,
)

if TYPE_CHECKING:
    from ...cli.panel import ConfigRow, ConstantRow


@command("/theme", "[名稱]", "檢視或切換 TUI 配色主題（nebula / sunset / forest / sakura；存到使用者設定）", "config")
async def cmd_theme(app: App, args: str) -> Result | None:
    from ..quill import quill
    from ..theme import THEMES, current_theme, list_themes, set_theme

    name = args.strip().lower()
    if not name and _can_prompt(app):
        from ..input_layer import Choice

        start = current_theme()
        choices = [Choice(th.name, th.name, th.label, value=th.name) for th in list_themes()]

        def preview(choice: Choice) -> None:
            set_theme(choice.resolved_value())          # 上下移動就換顏色；Esc 時換回 start
            refresh_screen(app)

        name = await _ask(app.input_layer.ask_choice, "選擇 TUI 主題：", choices, default=start.name,
                          on_highlight=preview)
        if not name:
            set_theme(start.name)
            refresh_screen(app)
            return Result()
    if not name:
        cur = current_theme()
        app.console.print(Text(f"目前主題：{cur.name}（{cur.label}）", style=f"bold {cur.accent}"))
        for th in list_themes():
            mark = safe(app.console, "● ") if th.name == cur.name else safe(app.console, "○ ")
            row = Text()
            row.append("  " + mark, style=th.accent if th.name == cur.name else "dim")
            row.append(f"{th.name:<8}", style=f"bold {th.accent}" if th.name == cur.name else th.accent)
            for col in th.brand_colors:
                row.append(safe(app.console, "█"), style=col)
            row.append(f"  {th.label}", style="dim")
            app.console.print(row)
        app.console.print(Text("用 /theme <名稱> 切換並存到使用者設定（~/.penna/settings.json）；"
                               "環境變數 PENNA_THEME 優先。", style="dim"))
        return Result()
    if name not in THEMES:
        names = " / ".join(t.name for t in list_themes())
        app.console.print(Text(f"未知主題：{name}。可用主題：{names}", style="yellow"))
        return Result(error=True)
    ch = change_config(app, "theme", name, "user", "/theme")
    if ch.error:
        app.console.print(Text(ch.message, style="red"), soft_wrap=True)
        return Result(error=True)
    th = current_theme()
    app.console.print(quill(app.console.encoding, ascii_style=f"bold {th.accent}"))
    app.console.print(Text(f"已切換 TUI 主題為 {th.name}（{th.label}）", style=f"bold {th.accent}"))
    app.console.print(Text(ch.message, style="dim" if ch.style == "green" else ch.style), soft_wrap=True)
    return Result()

_LIVE_VALUES: dict[str, Callable[[App], Any]] = {
    "model": lambda app: getattr(app.agent.scope.model, "name", "") or config_value(app.cfg, "model"),
    "effort": lambda app: config_value(app.cfg, "effort"),
    "permission_mode": lambda app: app.agent.config.mode,
    "language": lambda app: app.agent.config.language,
    "max_turns": lambda app: app.agent.config.max_turns,
    "theme": lambda app: _current_theme_name(),
}

def _current_theme_name() -> str:
    from ..theme import current_theme
    return current_theme().name

def refresh_screen(app: App) -> None:
    """換了主題之類只影響畫面的設定：全螢幕的狀態列、分隔線、提示馬上用新的顏色重畫（行內模式下一次輸出就是新的）。"""
    screen = getattr(app.input_layer, "screen", None)
    if screen is None:
        return
    screen.invalidate_status()
    screen.app.invalidate()

_NEXT_START_KEYS = ("browser", "worktrees", "classifier_model", "provider")

_LEGACY_KEYS = {"ip": "base_url", "host": "base_url", "url": "base_url", "base_url": "base_url",
                "base-url": "base_url", "endpoint": "base_url",
                "api-key": "api_key", "api_key": "api_key", "apikey": "api_key", "key": "api_key",
                "model": "model"}

_LEGACY_MESSAGES = {"base_url": "端點位址已切換為 {}", "api_key": "API Key 已更新為 {}", "model": "模型已切換為 {}"}

CONFIG_USAGE = ("用法：/config list | /config get <鍵> | /config set <鍵> <值> [--scope user|project|local] | "
                "/config reset <鍵> [--scope user|project|local]（預設 user；寫專案檔用 --scope local|project；空字串寫 \"\"）| "
                "/config reload（重新讀設定檔：手動改過 JSON 後用）")

def live_config_value(app: App, key: str) -> Any:
    getter = _LIVE_VALUES.get(key)
    return getter(app) if getter is not None else config_value(app.cfg, key)

def apply_config(app: App, key: str, value: Any) -> str:
    cfg, agent, model = app.cfg, app.agent, app.agent.scope.model
    if key == "base_url" and getattr(model, "provider", ""):
        return (f"（這次對話的模型走雲端 provider {model.provider}，不會在對話中換位址，仍連 {mask_url_password(model.base_url)}："
                "雲端金鑰只送到官方位址，或啟動時 --base-url 指定的位址）")
    if key == "provider":
        return "（下次啟動生效）"
    if key == "theme":
        from ..theme import DEFAULT_THEME, set_theme

        if cfg is not None:
            cfg.theme = value
        set_theme(value or DEFAULT_THEME)
        refresh_screen(app)
        return "" if not env_str("PENNA_THEME") else "（PENNA_THEME 有設：下次啟動仍以環境變數為準）"
    setattr(cfg, CONFIG_FIELD.get(key, key), value)
    if key in PROFILE_REGISTRY:
        agent.reconfigure(guards=profile_guards(cfg))
        if key == "memory_select":
            cfg.memory_recall = "llm" if value else "index_only"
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
    if key in ("model", "base_url", "api_key"):
        if hasattr(model, "reconfigure"):
            model.reconfigure(**{key: value})
            if key == "api_key":
                agent.services.child_env.register_credential(str(value))
            if key == "base_url":
                agent.services.model_pool.wire()
        elif key == "model" and model is not None:
            model.name = value
    elif key == "temperature" and hasattr(model, "temperature"):
        model.temperature = value
    elif key in SAMPLING_ENV_KEYS:
        from ...model.sampling import Sampling

        base = Sampling.from_config(cfg)
        agent.services.model_pool.set_base_sampling(base)
    elif key == "max_turns":
        agent.reconfigure(max_turns=value)
    elif key == "max_query_tokens":
        agent.reconfigure(token_budget=value or "auto")
    elif key in ("context_tokens", "compact_keep_recent", "compact_threshold",
                 "compact_clear_ratio", "compaction_strategy", "compact_precompute_ratio",
                 "compact_swap_cap_tokens", "compact_shard_min_tokens", "compact_user_messages_budget"):
        if key == "context_tokens":
            cfg.context_explicit = value != int_constant("DEFAULT_CONTEXT_WINDOW")
            agent.services.model_pool.set_window_setting(value if cfg.context_explicit else None)
        agent.reconfigure(compaction=compaction_for(cfg))
    elif key == "language":
        agent.reconfigure(language=value)
    elif key == "permission_mode":
        agent.reconfigure(mode=value, **mode_changes(agent.config.mode, value))
    elif key == "llm_judges_enabled":
        enabled = bool(value)
        agent.reconfigure(llm_judges_enabled=enabled)
        hooks_mgr = getattr(agent.services, "hooks", None)
        if hooks_mgr is not None:
            hooks_mgr.prompt_hooks_enabled = enabled
            if not enabled:
                hooks_mgr.prompt_runner = None
            elif getattr(getattr(agent, "scope", None), "tools", None) is not None:
                from ...runtime.loop import install_hook_runners
                install_hook_runners(agent)
        if getattr(getattr(agent, "scope", None), "tools", None) is not None:
            from .model_cmd import _sync_agent_models

            _sync_agent_models(app, "llm_judges_enabled changed")
    elif key.startswith("repetition_"):
        pool = agent.services.model_pool
        pool.set_repetition_config(repetition_config(cfg, pool.repetition_config))
        if hasattr(model, "repetition_config"):
            model.repetition_config = repetition_config(cfg, model.repetition_config)
    elif key == "show_turn_telemetry":
        enabled = bool(value)
        cfg.show_turn_telemetry = enabled
        if app.renderer is not None:
            setattr(app.renderer, "show_turn_telemetry", enabled)
    elif key == "thinking_display":
        mode = str(value)
        cfg.thinking_display = mode
        if app.renderer is not None:
            setattr(app.renderer, "thinking_display", mode)
    elif key in ("thinking_visual", "spinner_preset", "spinner_custom_frames",
                 "spinner_interval_ms", "spinner_ping_pong", "spinner_shimmer",
                 "prefers_reduced_motion"):
        from ..spinner import spinner_spec_from_config

        screen = getattr(app.input_layer, "screen", None)
        if screen is not None and hasattr(screen, "set_spinner_spec"):
            screen.set_spinner_spec(spinner_spec_from_config(cfg))
        refresh_screen(app)
    elif key in _NEXT_START_KEYS:
        return "（下次啟動生效）"
    return ""

def remember_applied(app: App, key: str, value: Any) -> None:
    """/config reload applies only the keys a settings file changed: a value written and applied here is not one of them."""
    if isinstance(getattr(app.cfg, "resolved_values", None), dict):
        app.cfg.resolved_values[key] = value

def _apply_and_record(app: App, key: str, value: Any, scope: str, source: str) -> str:
    old = live_config_value(app, key)
    note = apply_config(app, key, value)
    record_setting(app, scope, key, old, value, source)
    remember_applied(app, key, value)
    return note

def _parse_scope(rest: str, default: str = "user") -> tuple[list[str], str]:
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
    if scope not in SCOPES:
        raise ValueError(f"未知範圍 {scope!r}；可用 {', '.join(SCOPES)}")
    return words, scope

def _config_key(app: App, words: list[str], usage: str) -> str | None:
    if not words:
        app.console.print(Text(usage, style="yellow"))
        return None
    if words[0] not in CONFIG_SPECS:
        app.console.print(Text(f"未知設定鍵 {words[0]}；/config list 查看可調整的設定", style="red"))
        return None
    return words[0]

def effective_sources(app: App) -> dict[str, Resolved]:
    """Effective Source and Shadowed Values of every setting, from the sources captured at startup plus the settings
    files as they are now (so a just-written value shows up)."""
    inputs = getattr(app.cfg, "source_inputs", None) or SourceInputs()
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return resolve_config_settings(inputs, settings.layers, settings.generated_settings())

def profile_default(app: App, key: str) -> Any:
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

def _config_list(app: App, rest: str = "") -> Result:
    c = app.console
    sources = effective_sources(app)
    rows = [[key, spec.format(live_config_value(app, key)), _source_cell(sources[key]),
             Text(spec.description, style="dim")] for key, spec in CONFIG_SPECS.items()]
    c.print(section(c, f"可調整的設定（{len(rows)} 個）",
                    data_table(["設定鍵", "目前值", "來源", "說明"], rows, align="left", wrap_columns=(3,)),
                    subtitle="來源由高到低：flag 命令列 > env 環境變數 > local > proj.env 專案 .env > project > user > "
                             "user.env ~/.penna/.env > user（自動產生）> pkg.env > —（內建預設）；* ＝ 有較低來源的值被蓋過，"
                             "用 /config get <鍵> 看細節"))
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
    value: Any = None
    head: str = ""              # 寫入結果的前半句（「已寫入 user：<路徑>」之類），舊的 /settings 用它組自己的訊息
    live: str = ""              # 套用到這次對話時的附註

def change_config(app: App, key: str, raw: Any, scope: str = "user", source: str = "/config set") -> ConfigChange:
    spec = CONFIG_SPECS[key]
    try:
        if key == "base_url":
            from ..app import validate_base_url

            value = validate_base_url(str(raw or ""))
        else:
            value = spec.coerce(raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    workdir = app.agent.scope.workdir
    user_only = key in USER_SCOPE_KEYS
    if user_only and scope != "user":
        if key == "llm_judges_enabled" and not value:
            pass  # 專案/本機設定允許明確關閉 llm_judges_enabled
        else:
            return ConfigChange(f"{key} 只能寫入使用者設定檔（--scope user），不可設定於 {scope}", "red", error=True)
    path = _scope_path(app, scope)
    try:
        saved = save_setting(key, value, scope, workdir, path=path)
    except (ValueError, OSError) as e:                     # 金鑰存不進 ~/.penna/.env（訊息不含金鑰）或設定檔不可寫
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        note = _apply_and_record(app, key, value, "session", source)
        return ConfigChange(f"{key} = {spec.format(value)}（無法寫入設定檔，僅本次對話有效：{path}）{note}", "yellow",
                            error=True, changed=True, value=value, head=f"無法寫入設定檔，僅本次對話有效：{path}", live=note)
    blocked = "" if user_only else written_value_notice(effective_sources(app)[key], scope,
                                                        lambda _v: spec.format(live_config_value(app, key)))
    if blocked:
        return ConfigChange(f"已寫入 {scope}：{path}；{blocked}", "yellow", head=f"已寫入 {scope}：{path}")
    note = _apply_and_record(app, key, value, scope, source)
    where = f"已寫入 {scope}：{path}" + ("；金鑰存在 ~/.penna/.env（PENNA_KEY_DEFAULT）" if key == "api_key" else "")
    return ConfigChange(f"{key} = {spec.format(value)}（{where}）{note}", "green",
                        changed=True, value=value, head=where, live=note)

def _config_set(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = _parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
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
        words, scope = _parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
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
    note = _apply_and_record(app, key, value, scope, "/config reset")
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
    "classifier_model",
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
    from ..panel import ConfigRow

    sources = effective_sources(app)
    rows = []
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
        rows.append(ConfigRow(key=key, shown=spec.format(live), raw=raw, kind=kind, choices=tuple(choices),
                              current=live, scope=_source_cell(sources[key]), description=spec.description,
                              secret=spec.secret, hidden=shadow_summary(sources[key], spec.format, with_generated=False),
                              slider=slider))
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

def constant_resolutions(app: App) -> tuple[dict[str, Resolved], Any]:
    """Effective Source and Shadowed Values of every Operational Constant, from the settings files as they are now
    (only the three JSON layers carry constants, Q18), plus the loaded Settings (per-scope values and errors)."""
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    out = {name: resolve(name, [Candidate("default", spec.default)] +
                         [Candidate(scope, v, name) for scope, v in settings.constant_layers.get(name, {}).items()])
           for name, spec in CONSTANTS.items()}
    return out, settings

def constant_rows(app: App) -> list[ConstantRow]:
    from ..panel import ConstantRow

    resolved, settings = constant_resolutions(app)
    rows = []
    for name, spec in CONSTANTS.items():
        r = resolved[name]
        fmt = constant_formatter(spec)
        live = constant(name)
        pending = ""
        if live != r.value:
            pending = (f"執行中仍是 {fmt(live)}，下次啟動才生效" if spec.restart_bound
                       else f"執行中是 {fmt(live)}；/config reload 可套用")
        errors = settings.constant_errors.get(name, {})
        rows.append(ConstantRow(
            name=name, group=GROUPS[spec.group], shown=fmt(r.value), raw=_raw_constant(r.value),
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
    spec = CONSTANTS[name]
    fmt = constant_formatter(spec)
    workdir, path = app.agent.scope.workdir, _scope_path(app, scope)
    before, _ = constant_resolutions(app)
    if raw is None:
        return _reset_constant(app, spec, scope, path, before[name], source)
    try:
        value = _parse_constant_text(spec, raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    try:
        saved = save_constant(name, value, scope, workdir, path=path)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        return ConfigChange(f"{scope} 範圍的設定檔讀不進來或寫不進去，沒有修改：{path}", "red", error=True)
    where = f"已寫入 {scope}"                     # 面板的訊息只有一行：路徑不放，重點才不會被截掉
    if scope == "project" and getattr(app.cfg, "restrict_project", False):
        return ConfigChange(f"{name} = {fmt(value)}（{where}；專案尚未受信任，這一層的常數不會生效）", "yellow", head=where)
    after, _ = constant_resolutions(app)
    blocked = written_value_notice(after[name], scope, fmt)
    if blocked:
        return ConfigChange(f"{name}：{where}；{blocked}", "yellow", head=where)
    record_setting(app, scope, name, before[name].value, value, source)
    if spec.restart_bound:
        return ConfigChange(f"{name} = {fmt(value)}（{where}；下次啟動才生效）", "green", changed=True, value=value,
                            head=where, live="下次啟動才生效")
    _apply_constant(name, value)
    return ConfigChange(f"{name} = {fmt(value)}（{where}）", "green", changed=True, value=value, head=where)

def _reset_constant(app: App, spec: Constant, scope: str, path: Path, before: Resolved, source: str) -> ConfigChange:
    """Same meaning as /config reset: User Scope gets the built-in default written back, Project and Local lose the key."""
    name = spec.name
    fmt = constant_formatter(spec)
    removed = reset_constant(name, scope, app.agent.scope.workdir, path=path)
    head = (f"已把 {scope} 範圍的 {name} 還原成內建預設值" if scope == "user" else f"已從 {scope} 移除 {name}") if removed \
        else (f"{scope} 範圍的 {name} 已經是內建預設值" if scope == "user" else f"{scope} 範圍沒有設定 {name}")
    after = constant_resolutions(app)[0][name]
    if not removed or before.source != scope:
        return ConfigChange(f"{head}；目前值維持 {fmt(after.value)}", "yellow", head=head)
    record_setting(app, scope, name, before.value, after.value, source)
    if spec.restart_bound:
        return ConfigChange(f"{head}；目前值 {fmt(after.value)}（下次啟動才生效）", "green", changed=True,
                            value=after.value, head=head, live="下次啟動才生效")
    _apply_constant(name, after.value)
    return ConfigChange(f"{head}；目前值 {fmt(after.value)}", "green", changed=True, value=after.value, head=head)

async def open_settings(app: App, tab: str) -> bool:
    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None or not _can_prompt(app):
        return False
    from ..panel import SettingsPanel, rich_lines
    from ..views import stats_view, status_view, usage_view

    changes: list[tuple[str, Any]] = []

    def on_set(key: str, raw: Any) -> tuple[bool, str, str]:
        ch = change_config(app, key, raw, "user", "settings_panel")
        if ch.changed:
            changes.append((key, ch.value))
        return not ch.error, ch.message, ch.style

    def view(builder):
        return lambda width: rich_lines(builder(app, _measure_console(app, width)), width)

    constant_changes: list[tuple[str, str, Any, bool]] = []

    def on_constant(name: str, raw: str | None, scope: str) -> tuple[bool, str, str]:
        ch = change_constant(app, name, raw, scope)
        if ch.changed:
            constant_changes.append((scope, name, ch.value, raw is None))
        return not ch.error, ch.message, ch.style

    from .model_cmd import _build_models_callbacks

    panel = SettingsPanel(tab=tab, rows=lambda: config_rows(app), on_set=on_set, constants=lambda: constant_rows(app),
                          on_constant=on_constant, models=_build_models_callbacks(app),
                          views={"Status": view(status_view), "Usage": view(usage_view), "Stats": view(stats_view)})
    if not await opener(panel):
        return False
    if changes:
        latest = {k: v for k, v in changes}
        shown = "、".join(f"{k} = {CONFIG_SPECS[k].format(v)}" for k, v in latest.items())
        app.console.print(Text(f"已修改設定（user）：{shown}", style="green"), soft_wrap=True)
    if constant_changes:
        latest_constant = {(scope, name, reset): v for scope, name, v, reset in constant_changes}
        for scope in SCOPES:
            for reset, label, arrow in ((False, "已修改常數", "="), (True, "已還原常數", "→")):
                shown = "、".join(f"{name} {arrow} {fmt_constant(CONSTANTS[name], v)}"
                                 for (sc, name, rs), v in latest_constant.items() if sc == scope and rs == reset)
                if shown:
                    app.console.print(Text(f"{label}（{scope}）：{shown}", style="green"), soft_wrap=True)
    return True

def _measure_console(app: App, width: int) -> Console:
    import io

    enc = getattr(app.console, "encoding", None) or "utf-8"
    file = type("EncodedStringIO", (io.StringIO,), {"encoding": enc})()
    return Console(file=file, width=width, force_terminal=True, highlight=False)

def _config_reload(app: App, rest: str) -> Result:
    """Re-read the settings files and apply what a hand edit changed (no file watcher, Q19). Only keys whose value in
    force changed because of the files are applied: a session-only switch (/language, Shift+Tab) stays as it is."""
    c, cfg = app.console, app.cfg
    constants_before = {name: constant(name) for name in CONSTANTS}
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(cfg, "restrict_project", False)))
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
    old_global_conc = getattr(cfg, "max_concurrent_model_calls", None) if cfg is not None else None
    new_global_conc = (
        (resolved["max_concurrent_model_calls"].value or None)
        if "max_concurrent_model_calls" in resolved
        else old_global_conc
    )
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
    for name, spec in CONSTANTS.items():
        now = constant(name)
        if now != constants_before[name]:
            lines.append(f"常數 {name}：{constants_before[name]} → {now}")
        if spec.restart_bound:
            wanted = settings.constants.get(name, spec.default)
            if wanted != now:
                lines.append(f"常數 {name}：檔案裡是 {wanted}，執行中仍是 {now}（下次啟動才生效，這次沒有套用）")

    new_fg_sub = int_constant("MAX_CONCURRENT_SUBAGENTS")
    new_bg_tasks = int_constant("MAX_BACKGROUND_TASKS")
    new_bg_explicit = "MAX_BACKGROUND_TASKS" in constant_overrides()
    if cfg is not None:
        cfg.max_concurrent_subagents = new_fg_sub
        cfg.max_background_tasks = new_bg_tasks
        cfg.max_background_tasks_explicit = new_bg_explicit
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
        from .model_cmd import _sync_agent_models

        _sync_agent_models(app, "/config reload")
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

@command("/settings", "[list|get|set|reset|reload] …",
         "開啟 Settings 頁，用方向鍵選設定、Enter 修改；也可用 list/get/set/reset/reload 子指令（別名 /config）", "config", aliases=("/config",))
async def cmd_settings(app: App, args: str) -> Result | None:
    raw = args.strip()
    path = _scope_path(app, MODEL_SCOPE_DEFAULT)
    if not raw and await open_settings(app, "Config"):
        return Result()
    if not raw:
        from ..views import effective_window

        clf = app.agent.services.permissions.classifier
        clf_desc = ("self（共用主模型）" if clf is not None and app.agent.scope.model is not None and clf.model is app.agent.scope.model
                    else (getattr(clf.model, "name", "custom") if clf is not None else "未掛載"))
        rows = [
            ("端點位址", mask_url_password(app.cfg.base_url)),
            ("API Key", CONFIG_SPECS["api_key"].format((app.cfg.api_key or "").strip())),
            ("模型", getattr(app.agent.scope.model, "name", "") or app.cfg.model or "(未設定)"),
            ("上下文視窗", f"{effective_window(app.agent, app.cfg):,} tokens"),
            ("分類器", clf_desc),
            ("寫入位置（預設 user）", str(path)),
        ]
        app.console.print(section(app.console, "模型與端點設定", kv_table(rows)))
        app.console.print(Text("用法：/settings ip <主機:埠或網址> | /settings api-key <金鑰> | /settings model <名稱>"
                               "（都可加 --scope user|project|local，預設 user；金鑰只寫進 ~/.penna/.env）", style="dim"))
        return _config_list(app)

    sub, _, val = raw.partition(" ")
    sub_l = sub.lower()
    handler = _CONFIG_SUBCOMMANDS.get(sub_l)
    if handler is not None:
        return handler(app, val)
    try:
        words, scope = _parse_scope(val, MODEL_SCOPE_DEFAULT)
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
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
