"""Layered user, project, and local settings loading, validation, and atomic persistence."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from penna.config.defaults import CONSTANTS
from penna.config.modes import MODE_ALIASES, UNPROMPTED_MODES
from penna.config.primitives import (
    env_str,
    mask_api_key,
    mask_url_password,
    normalize_base_url,
    penna_home,
    project_dir,
)
from penna.config.rules import parse_rule
from penna.config.specs import CONFIG_SPECS, mask_extra_body
from penna.context.config import (
    USER_SCOPE_KEYS,
    WebSearchSettings,
    activate_user_env_var,
    node_key_env_name,
    set_user_env_var,
)
from penna.context.plugins.models import valid_plugin_prefix
from penna.context.session_mode import (
    TrustDowngradeInfo,
    compute_trust_downgrade,
    replayed_permission_mode,
    resolve_replayed_permission_mode,
)
from penna.context.user_file import (
    builtin_defaults,
    constant_names,
    generated_slots,
    read_baseline,
    read_json,
    record_explicit,
    record_generated,
    setting_keys,
    slot_for_setting,
)
from penna.utils.file_lock import file_lock
from penna.utils.project_paths import user_project_dir
from penna.utils.temp_files import sibling_temp

Scope = Literal["user", "project", "local"]
SCOPES: tuple[Scope, ...] = ("user", "project", "local")
_JsonDict = dict[str, object]
_JsonMapping = Mapping[str, object]
_ScopePaths = Mapping[Scope, Path] | Mapping[str, Path]
logger = logging.getLogger(__name__)
UNTRUSTED_SCOPES: tuple[str, ...] = ("project", "local")
_MODEL_BLOCK_KEYS = {"model": ("name", "model"), "base_url": ("base_url", "baseUrl", "url", "ip", "host", "port"),
                     "api_key": ("api_key", "apiKey", "api_key_env"), "context_tokens": ("context_tokens", "contextTokens"),
                     "provider": ("provider",)}


def local_settings_path(workdir: Path, home: Path | None = None) -> Path:
    return user_project_dir(workdir, home=home) / "settings.local.json"


def legacy_local_settings_path(workdir: Path) -> Path:
    return project_dir(workdir) / "settings.local.json"


def settings_files(workdir: Path, home: Path | None = None) -> list[Path]:
    return [penna_home(home) / "settings.json",
            project_dir(workdir) / "settings.json",
            local_settings_path(workdir, home)]


def settings_path_for_scope(scope: Scope, workdir: Path, home: Path | None = None) -> Path:
    if scope not in SCOPES:
        raise ValueError(f"未知範圍 {scope!r}；可用 {', '.join(SCOPES)}")
    return settings_files(Path(workdir), home)[SCOPES.index(scope)]


@dataclass
class ModelSettings:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    context_tokens: int = 0
    provider: str = ""


def _get_model_field(m: ModelSettings, key: str) -> str | int:
    fields: dict[str, str | int] = {
        "base_url": m.base_url, "api_key": m.api_key, "model": m.model,
        "context_tokens": m.context_tokens, "provider": m.provider,
    }
    return fields[key]


@dataclass(frozen=True)
class RiskItem:
    kind: Literal["mcp", "hook", "endpoint", "permission", "agent", "skill", "plugins", "constants"]
    detail: str
    source: str


@dataclass
class Settings:
    allow: list[str] = field(default_factory=list)
    ask: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    rule_sources: dict[str, list[str]] = field(default_factory=lambda: {"allow": [], "ask": [], "deny": []})
    default_mode: str | None = None
    model: ModelSettings = field(default_factory=ModelSettings)
    web_search: WebSearchSettings = field(default_factory=WebSearchSettings)
    nodes: dict[str, _JsonDict] = field(default_factory=dict)
    routing: dict[str, str] = field(default_factory=dict)
    fallback_order: list[str] = field(default_factory=list)
    role_sampling: dict[str, _JsonDict] = field(default_factory=dict)
    skill_paths: list[Path] = field(default_factory=list)
    plugin_paths: tuple[str, ...] = ()
    disabled_plugins: tuple[str, ...] = ()
    approved_plugin_exec: tuple[str, ...] = ()
    post_edit_checks: list[tuple[str, object]] = field(default_factory=list)
    mcp_servers: dict[str, _JsonDict] = field(default_factory=dict)
    hooks: list[tuple[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)                     # 讀不進來的設定檔（JSON 壞了、格式不對）；/config reload 遇到就不套用任何變動
    config: _JsonDict = field(default_factory=dict)
    config_scopes: dict[str, str] = field(default_factory=dict)
    skipped: list[RiskItem] = field(default_factory=list)
    auto_memory_directory: str = ""         # 專案層記憶資料夾的位置（名稱沿用舊版）
    llm_judges_enabled: bool = False        # 機率式 LLM 裁判（prompt hook）：僅使用者層可開啟，專案層只能關閉
    constants: dict[str, int | float] = field(default_factory=dict)         # Operational Constant 的生效覆寫值
    constant_scopes: dict[str, str] = field(default_factory=dict)           # 每個覆寫值來自哪一層
    constant_layers: dict[str, dict[str, int | float]] = field(default_factory=dict)   # 常數名稱 → {範圍: 該範圍寫的合格值}（不含自動產生的預設值）
    constant_errors: dict[str, dict[str, str]] = field(default_factory=dict)           # 常數名稱 → {範圍: 該範圍的值為什麼不採用}
    layers: dict[str, _JsonDict] = field(default_factory=dict)              # 每一層自己寫的設定值（設定鍵 → 值），供來源解析
    generated: frozenset[str] = frozenset()                                 # User 檔裡仍是自動產生預設值的欄位（block.name），見 user_file
    node_layers: dict[str, dict[str, _JsonDict]] = field(default_factory=dict)    # 節點名稱 → {範圍: 該範圍寫的節點設定}；最高範圍的那份生效
    routing_layers: dict[str, dict[str, str]] = field(default_factory=dict)  # 角色 → {範圍: 該範圍分流到的節點}

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, restrict_project: bool = False,
             *, include_project: bool = True) -> Settings:
        return load_settings(workdir, home=home, restrict_project=restrict_project, include_project=include_project)

    def generated_settings(self) -> frozenset[str]:
        """The /config keys whose User Scope value is a Generated Default (the resolver reads them as the default)."""
        return setting_keys(self.generated)

    def saved_value(self, key: str) -> object:
        if key == "permission_mode" and self.default_mode:
            return self.default_mode        # 只有生效的那一層的 defaultMode 會留著（同層也比 config 區塊優先）
        if key in self.config:
            return self.config[key]
        if key in _MODEL_BLOCK_KEYS:
            return _get_model_field(self.model, key) or None
        if key == "permission_mode":
            return self.default_mode
        return None

    def trust_downgrade(self, *, restricted: bool, clamped_session_mode: str | None = None) -> TrustDowngradeInfo:
        """Return whether untrusted restriction stripped project allow rules or clamped modes."""
        return compute_trust_downgrade(self.skipped, restricted=restricted, clamped_session_mode=clamped_session_mode)

    def resolve_startup_mode(
        self, configured_mode: str, wal_path: Path | None, *,
        restricted: bool, replay: bool, explicit_override: bool = False,
    ) -> tuple[str, str | None]:
        """Resolve effective startup permission mode from config and optional WAL replay."""
        replayed = replayed_permission_mode(wal_path) if replay else None
        return resolve_replayed_permission_mode(
            configured_mode, replayed_mode=replayed, restricted=restricted, explicit_override=explicit_override,
        )


_DEPRECATED_IGNORED_CONFIG_KEYS: frozenset[str] = frozenset({"theme"})
_LEGACY_CLASSIFIER_CONFIG_KEYS: frozenset[str] = frozenset({
    "classifier_model", "classifier_two_stage", "classifier_timeout", "classifier_fail_limit", "classifier_retry_after",
})


def _read_config_block(s: Settings, block: object, path: Path, scope: str) -> None:
    if block is None:
        return
    if not isinstance(block, dict):
        s.errors.append(f"{path}: config 區塊必須是物件")
        return
    for key, raw in block.items():
        if key in _DEPRECATED_IGNORED_CONFIG_KEYS:
            continue
        if key in _LEGACY_CLASSIFIER_CONFIG_KEYS:
            logger.warning("%s: 設定鍵 %s 已廢棄，已忽略", path, key)
            continue
        spec = CONFIG_SPECS.get(key)
        if spec is None:
            s.errors.append(f"{path}: 未知設定鍵 {key}")
            continue
        try:
            coerced = spec.coerce(raw)
        except ValueError as e:
            s.errors.append(f"{path}: {e}")
            continue
        if key == "llm_judges_enabled":
            if scope in UNTRUSTED_SCOPES and coerced:
                s.errors.append(f"{path}: llm_judges_enabled 只能在使用者設定檔開啟，專案設定只能關閉；已忽略")
                continue
            s.llm_judges_enabled = bool(coerced)
        elif key in USER_SCOPE_KEYS and scope in UNTRUSTED_SCOPES:
            s.errors.append(f"{path}: {key} 只能在使用者設定檔設定；已忽略")
            continue
        s.config[key] = coerced
        if key == "permission_mode" and s.config_scopes.get(key) != scope:
            s.default_mode = None       # 較低層的 permissions.defaultMode 不再生效；同一層仍是 defaultMode 優先
        s.config_scopes[key] = scope
        if key == "permission_mode":
            s.layers.setdefault(scope, {}).setdefault(key, s.config[key])     # 同一層的 defaultMode 已先寫入，優先
        else:
            s.layers.setdefault(scope, {})[key] = s.config[key]


def _endpoint_from_dict(d: _JsonMapping, problems: list[str]) -> str:
    """The endpoint a settings block names. A separate `port` goes into a URL that has none; one that disagrees with
    the port in the URL is a problem (added to `problems`) and the URL's port wins."""
    raw = str(d.get("base_url") or d.get("baseUrl") or d.get("url") or d.get("ip") or d.get("host") or "").strip()
    if not raw:
        return ""
    port = d.get("port")
    if port:
        try:
            parts = urlsplit(raw if "://" in raw else f"http://{raw}")
            want, have = int(str(port).strip()), parts.port
        except ValueError:
            problems.append(f"port {port!r} 或 base_url 裡的埠不是有效的埠號，port 已忽略")
        else:
            if have is None:
                raw = parts._replace(netloc=f"{parts.netloc.rstrip(':')}:{want}").geturl()
            elif have != want:
                problems.append(f"port {want} 與 base_url 裡的埠 {have} 不一致，採用 base_url 裡的 {have}")
    try:
        return normalize_base_url(raw)
    except ValueError as e:
        problems.append(str(e))
        return ""


def _merge_mcp_servers(s: Settings, raw: object) -> None:
    if isinstance(raw, dict):
        for sname, scfg in raw.items():
            if isinstance(scfg, dict):
                s.mcp_servers[str(sname).strip()] = dict(scfg)


def _read_constants_block(s: Settings, block: object, path: Path, scope: str, skip: frozenset[str] = frozenset()) -> None:
    """constants 區塊：每個鍵驗證型別與上下限；不合格的略過並記警告，生效值維持較低層（或內建預設）。
    skip：自動產生的預設值（等於內建預設值，不當成覆寫）。"""
    if block is None:
        return
    if not isinstance(block, dict):
        s.errors.append(f"{path}: constants 區塊必須是物件")
        return
    for name, raw in block.items():
        if name in skip:
            continue
        spec = CONSTANTS.get(name)
        if spec is None:
            s.errors.append(f"{path}: 未知常數 {name}")
            continue
        try:
            value = spec.parse(raw)
        except ValueError as e:
            s.errors.append(f"{path}: constants.{e}；已忽略")
            s.constant_errors.setdefault(name, {})[scope] = str(e)
            continue
        s.constants[name] = value
        s.constant_scopes[name] = scope
        s.constant_layers.setdefault(name, {})[scope] = value


def _read_memory_directory(s: Settings, raw: object, path: Path, scope: str, key: str) -> None:
    if scope in UNTRUSTED_SCOPES:
        s.errors.append(f"{path}: {key} 只在使用者的設定檔有效，專案設定檔裡的這一項已忽略")
    elif isinstance(raw, str) and raw.strip():
        s.auto_memory_directory = raw.strip()
    elif raw == "":
        pass        # 完整的 User 檔把它寫成空字串：用預設位置
    else:
        s.errors.append(f"{path}: {key} 必須是路徑字串")


def _read_user_plugin_list(
    s: Settings, raw: object, path: Path, scope: str, key: str, *, casefold_dedup: bool = False,
) -> tuple[str, ...] | None:
    if scope in UNTRUSTED_SCOPES:
        s.errors.append(f"{path}: {key} 只在使用者的設定檔有效，{scope} 設定檔裡的這一項已忽略")
        return None
    if not isinstance(raw, list):
        s.errors.append(f"{path}: {key} 必須是字串清單")
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            s.errors.append(f"{path}: {key} 裡有無效項目 {item!r}，已略過")
            continue
        val = item.strip()
        dedup_key = val.casefold() if casefold_dedup else val
        if dedup_key not in seen:
            seen.add(dedup_key)
            out.append(val)
    return tuple(out)


def _set_model_field(s: Settings, key: str, value: str | int, scope: str) -> None:
    """層由低到高讀（user、project、local）。這層 model 區塊寫的鍵蓋過較低層 config 區塊的同名鍵；
    同一層 config 區塊比 model 區塊晚讀，所以同層仍是 config 區塊優先。"""
    if key == "base_url":
        s.model.base_url = str(value)
    elif key == "api_key":
        s.model.api_key = str(value)
    elif key == "model":
        s.model.model = str(value)
    elif key == "context_tokens":
        s.model.context_tokens = int(value)
    elif key == "provider":
        s.model.provider = str(value)
    else:
        raise KeyError(key)
    s.config.pop(key, None)
    s.config_scopes[key] = scope
    s.layers.setdefault(scope, {})[key] = value


def _read_permissions_section(s: Settings, data: _JsonMapping, scope: str) -> None:
    perms = data.get("permissions") or {}
    if not isinstance(perms, dict):
        raise SettingsFormatError("permissions 必須是 JSON 物件")
    validated: dict[str, list[str]] = {}
    for key in ("allow", "ask", "deny"):
        rules = perms.get(key) or []
        if not isinstance(rules, list):
            raise SettingsFormatError(f"permissions.{key} 必須是規則清單")
        parsed_rules: list[str] = []
        for rule in rules:
            if not isinstance(rule, str):
                raise SettingsFormatError(f"permissions.{key} 裡的 {rule!r} 必須是字串規則")
            try:
                parse_rule(rule)
            except ValueError as e:
                raise SettingsFormatError(f"permissions.{key} 裡的 {rule!r} 不是有效的規則（{e}）") from e
            parsed_rules.append(rule)
        validated[key] = parsed_rules
    perm_lists: dict[str, list[str]] = {"allow": s.allow, "ask": s.ask, "deny": s.deny}
    for key, parsed_rules in validated.items():
        perm_lists[key].extend(parsed_rules)
        s.rule_sources[key].extend([scope] * len(parsed_rules))
    if perms.get("defaultMode"):
        s.default_mode = str(perms["defaultMode"])
        s.config.pop("permission_mode", None)       # 較低層 config 區塊的 permission_mode 不再生效
        s.config_scopes["permission_mode"] = scope
        s.layers.setdefault(scope, {})["permission_mode"] = s.default_mode


def _read_paths_and_plugins_section(s: Settings, data: _JsonMapping, path: Path, scope: str, workdir: Path) -> None:
    if "userMemoryDirectory" in data:
        s.errors.append(
            f"{path}: userMemoryDirectory 已移除（Penna 僅支援單一專案範圍記憶，請改用 autoMemoryDirectory）；已忽略"
        )
    if "autoMemoryDirectory" in data:
        _read_memory_directory(s, data["autoMemoryDirectory"], path, scope, "autoMemoryDirectory")
    if "pluginPaths" in data:
        parsed = _read_user_plugin_list(s, data["pluginPaths"], path, scope, "pluginPaths", casefold_dedup=False)
        if parsed is not None:
            s.plugin_paths = parsed
    if "disabledPlugins" in data:
        parsed = _read_user_plugin_list(s, data["disabledPlugins"], path, scope, "disabledPlugins", casefold_dedup=True)
        if parsed is not None:
            s.disabled_plugins = parsed
    if "approvedPluginExec" in data:
        parsed = _read_user_plugin_list(
            s, data["approvedPluginExec"], path, scope, "approvedPluginExec", casefold_dedup=True,
        )
        if parsed is not None:
            s.approved_plugin_exec = parsed
    raw_skill_paths = data.get("skillPaths")
    if isinstance(raw_skill_paths, list):
        for raw in raw_skill_paths:
            p = Path(str(raw).strip()).expanduser()
            p = p if p.is_absolute() else Path(workdir) / p
            if str(raw).strip() and p not in s.skill_paths:
                s.skill_paths.append(p)
    elif raw_skill_paths is not None:
        s.errors.append(f"{path}: skillPaths 必須是路徑清單")


def _read_model_section(s: Settings, data: _JsonMapping, path: Path, scope: str) -> None:
    raw_model = data.get("model")
    if raw_model is not None and not isinstance(raw_model, (dict, str)):
        s.errors.append(f"{path}: model 必須是 JSON 物件或模型名稱字串")
    model_block: _JsonMapping = raw_model if isinstance(raw_model, dict) else {}
    for src in (data, model_block):
        problems: list[str] = []
        ep = _endpoint_from_dict(src, problems)
        s.errors.extend(f"{path}: {m}" for m in problems)
        if ep:
            _set_model_field(s, "base_url", ep, scope)
        api_key = str(src.get("api_key") or src.get("apiKey") or "").strip()
        if api_key:
            _set_model_field(s, "api_key", api_key, scope)
        key_env = str(src.get("api_key_env") or "").strip() if src is model_block else ""
        if key_env:                         # Q21：金鑰在 ~/.penna/.env 的變數裡；讀出來照一般的 api_key 排順位
            from_env = env_str(key_env)
            if from_env:
                _set_model_field(s, "api_key", from_env, scope)
            else:
                s.errors.append(f"{path}: model.api_key_env 指到的環境變數 {key_env} 沒有設定")
        ctx_tok = src.get("context_tokens") or src.get("contextTokens")
        if isinstance(ctx_tok, int) and not isinstance(ctx_tok, bool) and ctx_tok > 0:
            _set_model_field(s, "context_tokens", ctx_tok, scope)
    m_name = model_block.get("name") or model_block.get("model") or (raw_model if isinstance(raw_model, str) else "")
    if str(m_name or "").strip():
        _set_model_field(s, "model", str(m_name).strip(), scope)
    if str(model_block.get("provider") or "").strip():
        _set_model_field(s, "provider", str(model_block["provider"]).strip().lower(), scope)


def _read_models_pool_section(s: Settings, data: _JsonMapping, path: Path, scope: str) -> None:
    raw_models = data.get("models")
    if raw_models is not None and not isinstance(raw_models, dict):
        s.errors.append(f"{path}: models 必須是 JSON 物件")
    models_block = raw_models if isinstance(raw_models, dict) else {}
    raw_nodes = models_block.get("nodes")
    if isinstance(raw_nodes, dict):
        for nname, ncfg in raw_nodes.items():
            if isinstance(ncfg, dict):
                node_copy: _JsonDict = {str(k): v for k, v in ncfg.items()}
                s.nodes[str(nname).strip()] = node_copy
                s.node_layers.setdefault(str(nname).strip(), {})[scope] = dict(node_copy)
    raw_routing = models_block.get("routing")
    if isinstance(raw_routing, dict):
        for rname, target in raw_routing.items():
            role_key = str(rname).strip()
            if role_key == "classifier":
                logger.warning("%s: models.routing.classifier 已廢棄，已忽略", path)
                continue
            if str(target or "").strip():
                s.routing[role_key] = str(target).strip()
                s.routing_layers.setdefault(role_key, {})[scope] = str(target).strip()
    raw_sampling = models_block.get("sampling")
    if isinstance(raw_sampling, dict):
        for rname, params in raw_sampling.items():
            if isinstance(params, dict):
                s.role_sampling.setdefault(str(rname).strip(), {}).update({str(k): v for k, v in params.items()})
    raw_fb = models_block.get("fallback_order")
    if isinstance(raw_fb, list):
        s.fallback_order = [str(x).strip() for x in raw_fb if str(x or "").strip()]


def _read_web_search_section(s: Settings, data: _JsonMapping, path: Path, scope: str) -> None:
    if "webSearch" not in data or data["webSearch"] is None:
        return
    if scope in UNTRUSTED_SCOPES:
        s.errors.append(f"{path}: webSearch 只能在使用者設定檔設定，{scope} 設定檔裡的這一項已忽略")
        return
    block = data["webSearch"]
    if not isinstance(block, dict):
        s.errors.append(f"{path}: webSearch 必須是 JSON 物件")
        return
    provider = str(block.get("provider") or "").strip().lower()
    base_url = str(block.get("base_url") or block.get("baseUrl") or block.get("url") or block.get("endpoint") or "").strip()
    api_key = str(block.get("api_key") or block.get("apiKey") or "").strip()
    api_key_env = str(block.get("api_key_env") or block.get("apiKeyEnv") or "").strip()
    raw_timeout = block.get("timeout_s", block.get("timeoutS", block.get("timeout", 15.0)))
    timeout_s = 15.0
    if raw_timeout is not None and raw_timeout != "":
        parsed_timeout: float | None = None
        if not isinstance(raw_timeout, bool) and isinstance(raw_timeout, (int, float, str)):
            try:
                parsed_timeout = float(raw_timeout)
            except ValueError:
                parsed_timeout = None
        if parsed_timeout is None:
            s.errors.append(f"{path}: webSearch.timeout_s 必須是數字")
        elif parsed_timeout > 0:
            timeout_s = parsed_timeout
        else:
            s.errors.append(f"{path}: webSearch.timeout_s 必須大於 0")
    s.web_search = WebSearchSettings(
        provider=provider, base_url=base_url, api_key=api_key, api_key_env=api_key_env, timeout_s=timeout_s,
    )


def _read_layer(s: Settings, data: _JsonMapping, path: Path, scope: str, workdir: Path) -> None:
    _read_permissions_section(s, data, scope)
    raw_hooks = data.get("hooks")
    if raw_hooks is not None:
        if isinstance(raw_hooks, dict):
            if raw_hooks:
                s.hooks.append((str(path), raw_hooks))
        else:
            s.errors.append(f"{path}: hooks 必須是 JSON 物件")
    if "postEditChecks" in data and data["postEditChecks"] is not None:
        if isinstance(data["postEditChecks"], list):
            s.post_edit_checks.append((str(path), data["postEditChecks"]))
        else:
            s.errors.append(f"{path}: postEditChecks 必須是清單")
    _read_paths_and_plugins_section(s, data, path, scope, workdir)
    _read_model_section(s, data, path, scope)
    _read_web_search_section(s, data, path, scope)
    _read_config_block(s, data.get("config"), path, scope)
    for legacy_key in _LEGACY_CLASSIFIER_CONFIG_KEYS:
        if legacy_key in data:
            logger.warning("%s: 設定鍵 %s 已廢棄，已忽略", path, legacy_key)
    if "llmJudgesEnabled" in data:
        raw_judge = data["llmJudgesEnabled"]
        if isinstance(raw_judge, bool):
            if scope in UNTRUSTED_SCOPES and raw_judge:
                s.errors.append(f"{path}: llmJudgesEnabled 只能在使用者設定檔開啟，專案設定只能關閉；已忽略")
            else:
                s.llm_judges_enabled = raw_judge
                s.config["llm_judges_enabled"] = raw_judge
                s.config_scopes["llm_judges_enabled"] = scope
                s.layers.setdefault(scope, {})["llm_judges_enabled"] = raw_judge
        else:
            s.errors.append(f"{path}: llmJudgesEnabled 必須是布林值")
    _read_models_pool_section(s, data, path, scope)
    for mcp_key in ("mcpServers", "mcp_servers"):
        if mcp_key in data and data[mcp_key] is not None and not isinstance(data[mcp_key], dict):
            s.errors.append(f"{path}: {mcp_key} 必須是 JSON 物件")
    _merge_mcp_servers(s, data.get("mcpServers") or data.get("mcp_servers"))


class SettingsFormatError(ValueError):
    pass


_read_json = read_json


_URL_KEYS = ("base_url", "baseUrl", "url", "ip", "host")
_KEY_KEYS = ("api_key", "apiKey", "api_key_env")
_NAME_KEYS = ("name", "model")
_CONFIG_ENDPOINT_KEYS = ("base_url", "api_key", "model", "provider", "extra_body")
DETAIL_MAX_CHARS = 120


def clean_detail(text: str) -> str:
    one = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", mask_url_password(text)).split())
    return one if len(one) <= DETAIL_MAX_CHARS else one[:DETAIL_MAX_CHARS - 1] + "…"


def _mcp_start(cfg: _JsonMapping) -> str:
    if cfg.get("disabled"):
        return ""
    command, url = str(cfg.get("command") or "").strip(), str(cfg.get("url") or "").strip()
    if command:
        raw_args = cfg.get("args")
        args = raw_args if isinstance(raw_args, list) else []
        return " ".join([command, *(str(a) for a in args)])
    return url


def _mcp_items(servers: object, source: str) -> list[RiskItem]:
    return [RiskItem("mcp", clean_detail(f"{name}：{start}"), source)
            for name, cfg in (servers.items() if isinstance(servers, dict) else [])
            if isinstance(cfg, dict) and (start := _mcp_start(cfg))]


def _strip_all_hooks_record_risky(hooks: object, source: str, items: list[RiskItem]) -> _JsonDict:
    if not isinstance(hooks, dict):
        return {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                continue
            for h in entries:
                if not isinstance(h, dict):
                    continue
                kind = str(h.get("type") or "command")
                if kind == "prompt" and str(h.get("prompt") or "").strip():
                    items.append(RiskItem("hook", clean_detail(f"{event}（prompt）：{h['prompt']}"), source))
                elif kind == "command" and str(h.get("command") or "").strip():
                    items.append(RiskItem("hook", clean_detail(f"{event}：{h['command']}"), source))
                elif kind == "http" and str(h.get("url") or "").strip():
                    items.append(RiskItem("hook", clean_detail(f"{event}：把事件內容送到 {h['url']}"), source))
    return {}


def _strip_endpoint(block: _JsonMapping, source: str, items: list[RiskItem],
                    keys: tuple[str, ...]) -> _JsonDict:
    out: _JsonDict = dict(block)
    for key in keys:
        value = out.pop(key, None)
        if not value:
            continue
        shown = (
            "api_key（值不顯示）"
            if key in _KEY_KEYS
            else f"{key}={mask_extra_body(value) if key == 'extra_body' else value}"
        )
        items.append(RiskItem("endpoint", clean_detail(shown), source))
    return out


def _is_unprompted_mode(value: object) -> bool:
    if value is None:
        return False
    mode = str(value).strip()
    return MODE_ALIASES.get(mode, mode) in UNPROMPTED_MODES


def _strip_unprompted_mode(data: _JsonMapping, source: str, items: list[RiskItem]) -> _JsonDict:
    out: _JsonDict = dict(data)
    for block_name, key in (("permissions", "defaultMode"), ("config", "permission_mode")):
        block = out.get(block_name)
        if isinstance(block, dict) and _is_unprompted_mode(block.get(key)):
            items.append(RiskItem("permission", clean_detail(f"{block_name}.{key}={block[key]}"), source))
            out[block_name] = {k: v for k, v in block.items() if k != key}
    return out


def _strip_project_allow(data: _JsonDict, source: str, items: list[RiskItem]) -> _JsonDict:
    perms = data.get("permissions")
    if not isinstance(perms, dict) or not perms.get("allow"):
        return data
    allow = perms["allow"]
    for rule in allow if isinstance(allow, list) else [allow]:
        items.append(RiskItem("permission", clean_detail(f"permissions.allow={rule}"), source))
    return {**data, "permissions": {k: v for k, v in perms.items() if k != "allow"}}


def _strip_project_risks(data: _JsonMapping, path: Path) -> tuple[_JsonDict, list[RiskItem]]:
    source = str(path)
    items: list[RiskItem] = []
    safe: _JsonDict = dict(data)
    if "hooks" in safe:
        safe["hooks"] = _strip_all_hooks_record_risky(safe["hooks"], source, items)
    if isinstance(raw_skill_paths := safe.pop("skillPaths", None), list):
        for raw_sp in raw_skill_paths:
            if str(raw_sp or "").strip():
                items.append(RiskItem("skill", clean_detail(f"skillPaths={raw_sp}"), source))
    if isinstance(checks := safe.pop("postEditChecks", None), list):
        items.extend(RiskItem("hook", clean_detail(f"編輯檔案後執行：{c['command']}"), source)
                     for c in checks if isinstance(c, dict) and str(c.get("command") or "").strip())
    for key in ("mcpServers", "mcp_servers"):
        items.extend(_mcp_items(safe.pop(key, None), source))
    safe.pop("port", None)
    if "webSearch" in safe:
        safe.pop("webSearch")
        items.append(RiskItem("endpoint", clean_detail("webSearch（僅使用者設定檔可設定）"), source))
    safe = _strip_endpoint(safe, source, items, (*_URL_KEYS, *_KEY_KEYS))
    raw_model = safe.get("model")
    if isinstance(raw_model, str):
        if raw_model.strip():
            items.append(RiskItem("endpoint", clean_detail(f"model={raw_model}"), source))
        del safe["model"]
    elif isinstance(raw_model, dict):
        block: _JsonDict = {str(k): v for k, v in raw_model.items()}
        block.pop("port", None)
        safe["model"] = _strip_endpoint(block, source, items, (*_URL_KEYS, *_KEY_KEYS, *_NAME_KEYS, "provider"))
    raw_config = safe.get("config")
    if isinstance(raw_config, dict):
        safe["config"] = _strip_endpoint(
            {str(k): v for k, v in raw_config.items()}, source, items, _CONFIG_ENDPOINT_KEYS,
        )
    raw_models = safe.get("models")
    if isinstance(raw_models, dict):
        models: _JsonDict = {str(k): v for k, v in raw_models.items()}
        nodes = models.pop("nodes", None)
        for name, node in (nodes.items() if isinstance(nodes, dict) else []):
            if isinstance(node, dict) and node:
                detail = next((str(node[k]) for k in ("base_url", "url", "ip", "provider", "model") if node.get(k)), "custom")
                items.append(RiskItem("endpoint", clean_detail(f"models.nodes.{name}：{detail}"), source))
        models.pop("routing", None)
        models.pop("fallback_order", None)
        sampling = models.pop("sampling", None)
        if isinstance(sampling, dict) and sampling:
            items.append(RiskItem("endpoint", clean_detail("models.sampling"), source))
        safe["models"] = models
    return _strip_unprompted_mode(_strip_project_allow(safe, source, items), source, items), items


def load_settings(workdir: Path, home: Path | None = None, restrict_project: bool = False,
                  *, include_project: bool = True) -> Settings:
    s = Settings()
    read: set[str] = set()
    scoped_paths: list[tuple[Scope, Path, bool]] = (
        [
            ("user", penna_home(home) / "settings.json", True),
            ("project", project_dir(workdir) / "settings.json", not restrict_project),
            ("local", legacy_local_settings_path(workdir), not restrict_project),
            ("local", local_settings_path(workdir, home), True),
        ]
        if include_project
        else [("user", penna_home(home) / "settings.json", True)]
    )
    for scope, path, trusted in scoped_paths:
        if not path.is_file():
            continue
        same_file = os.path.normcase(os.path.realpath(path))
        if same_file in read:
            continue                # 工作目錄就是家目錄時，專案層的 .penna/settings.json 與使用者層是同一個檔案：只讀一次
        read.add(same_file)
        try:
            data = _read_json(path)
            if not isinstance(data, dict):
                raise SettingsFormatError("設定檔必須是 JSON 物件")
            skipped: list[RiskItem] = []
            generated = generated_slots(data, read_baseline(path.parent)) if scope == "user" else frozenset()
            if "llmJudgesEnabled" in data:
                generated = generated - {"config.llm_judges_enabled"}
            raw_constants = data.get("constants")
            if not trusted:
                data, skipped = _strip_project_risks(data, path)
            _read_layer(s, data, path, scope, Path(workdir))
            if not trusted and raw_constants is not None:
                skipped.append(RiskItem("constants", clean_detail("constants"), str(path)))
                s.errors.append(f"{path}: 專案尚未受信任，constants 區塊已忽略")
            else:
                _read_constants_block(s, raw_constants, path, scope, constant_names(generated))
            s.generated |= generated
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, SettingsFormatError, RecursionError, ValueError) as e:
            if isinstance(e, RecursionError):
                e = SettingsFormatError("JSON 巢狀層數太深")
            s.errors.append(f"{path}: {e}")
            s.unreadable.append(str(path))
            continue
        s.skipped.extend(skipped)
    if include_project:
        mcp_file = project_dir(workdir) / "mcp.json"
        if mcp_file.is_file():
            try:
                mdata = _read_json(mcp_file)
                raw_mcp = mdata.get("mcpServers") if isinstance(mdata, dict) else None
                if raw_mcp is None and isinstance(mdata, dict):
                    raw_mcp = mdata
                if restrict_project:
                    s.skipped.extend(_mcp_items(raw_mcp, str(mcp_file)))
                else:
                    _merge_mcp_servers(s, raw_mcp)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as e:
                if isinstance(e, RecursionError):
                    e = SettingsFormatError("JSON 巢狀層數太深")
                s.errors.append(f"{mcp_file}: {e}")
    return s


LOCAL_SETTINGS_LOCK_SECONDS = 10


_DICT_TOP_LEVEL_KEYS = ("config", "constants", "hooks", "models", "mcpServers", "mcp_servers", "webSearch")
_LIST_TOP_LEVEL_KEYS = ("postEditChecks", "skillPaths", "pluginPaths", "disabledPlugins", "approvedPluginExec")
_STR_TOP_LEVEL_KEYS = ("autoMemoryDirectory",)


def _validate_settings_schema(data: _JsonMapping, path: Path) -> None:
    if "userMemoryDirectory" in data:
        raise SettingsFormatError(
            f"{path}: userMemoryDirectory 已移除（Penna 僅支援單一專案範圍記憶，請改用 autoMemoryDirectory）"
        )
    perms = data.get("permissions")
    if perms is not None:
        if not isinstance(perms, dict):
            raise SettingsFormatError(f"{path}: permissions 必須是 JSON 物件")
        for key in ("allow", "ask", "deny"):
            val = perms.get(key)
            if val is not None:
                if not isinstance(val, list) or any(not isinstance(item, str) for item in val):
                    raise SettingsFormatError(f"{path}: permissions.{key} 必須是字串清單")
        default_mode = perms.get("defaultMode")
        if default_mode is not None and not isinstance(default_mode, str):
            raise SettingsFormatError(f"{path}: permissions.defaultMode 必須是字串")
    for key in _DICT_TOP_LEVEL_KEYS:
        val = data.get(key)
        if val is not None and not isinstance(val, dict):
            raise SettingsFormatError(f"{path}: {key} 必須是 JSON 物件")
    for key in _LIST_TOP_LEVEL_KEYS:
        val = data.get(key)
        if val is not None and not isinstance(val, list):
            raise SettingsFormatError(f"{path}: {key} 必須是清單")
    for key in _STR_TOP_LEVEL_KEYS:
        val = data.get(key)
        if val is not None and not isinstance(val, str):
            raise SettingsFormatError(f"{path}: {key} 必須是字串")
    model = data.get("model")
    if model is not None and not isinstance(model, (dict, str)):
        raise SettingsFormatError(f"{path}: model 必須是 JSON 物件或字串")
    models = data.get("models")
    if isinstance(models, dict):
        for subkey in ("nodes", "routing", "sampling"):
            subval = models.get(subkey)
            if subval is not None and not isinstance(subval, dict):
                raise SettingsFormatError(f"{path}: models.{subkey} 必須是 JSON 物件")
        fb = models.get("fallback_order")
        if fb is not None and not isinstance(fb, list):
            raise SettingsFormatError(f"{path}: models.fallback_order 必須是清單")
    judges = data.get("llmJudgesEnabled")
    if judges is not None and not isinstance(judges, bool):
        raise SettingsFormatError(f"{path}: llmJudgesEnabled 必須是布林值")


def _read_strict_settings_dict(path: Path) -> _JsonDict:
    try:
        data = _read_json(path)
    except RecursionError as exc:
        raise SettingsFormatError(f"{path}: JSON 巢狀層數太深") from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise SettingsFormatError(f"{path}: 不是有效的 JSON 設定檔（{exc}）") from exc
    if not isinstance(data, dict):
        raise SettingsFormatError(f"{path}: 設定檔根節點必須是 JSON 物件")
    _validate_settings_schema(data, path)
    return data


def _write_local_json(path: Path, mutate: Callable[[_JsonDict], bool],
                      after: Callable[[], None] | None = None,
                      *, strict_existing: bool = False) -> bool:
    """Locked read-modify-write of one settings file. `after` runs inside the lock once the file was written (the
    User file uses it to update its baseline)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path.with_name(f"{path.name}.lock"), LOCAL_SETTINGS_LOCK_SECONDS):
            return _mutate_json_file(path, mutate, after, strict_existing=strict_existing)
    except OSError:
        return False


def _mutate_json_file(path: Path, mutate: Callable[[_JsonDict], bool],
                      after: Callable[[], None] | None = None,
                      *, strict_existing: bool = False) -> bool:
    data: _JsonDict = {}
    if path.is_file():
        if strict_existing:
            data = _read_strict_settings_dict(path)
        else:
            try:
                parsed = _read_json(path)
            except (OSError, ValueError, RecursionError):
                return False
            if not isinstance(parsed, dict):
                return False
            data = parsed
    if not mutate(data):
        return True
    _replace_with_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    if after is not None:
        try:
            after()
        except OSError:
            pass            # 檔案已寫好；基準檔沒更新時，下次啟動的同步會補上
    return True


def _replace_with_bytes(path: Path, raw: bytes) -> None:
    tmp = sibling_temp(path.parent, ".tmp")
    replaced = False
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            tmp.unlink(missing_ok=True)


def _replace_with_text(path: Path, text: str) -> None:
    _replace_with_bytes(path, text.encode("utf-8"))


def _dict_block(data: _JsonDict, name: str) -> _JsonDict:
    block = data.get(name)
    if not isinstance(block, dict):
        block = {}
        data[name] = block
    return block


def add_local_allow(path: Path, rules: list[str]) -> bool:
    def _mutate(data: _JsonDict) -> bool:
        perms = _dict_block(data, "permissions")
        raw_allow = perms.get("allow")
        if isinstance(raw_allow, list):
            allow = raw_allow
        else:
            allow = []
            perms["allow"] = allow
        added = [r for r in rules if r not in allow]
        if not added:
            return False
        allow.extend(added)
        return True
    return _write_local_json(path, _mutate)


def save_local_model_settings(path: Path, *, base_url: str | None = None,
                              model: str | None = None, context_tokens: int | None = None,
                              provider: str | None = None, after: Callable[[], None] | None = None,
                              strict_existing: bool = False) -> bool:
    normalized_url = normalize_base_url(base_url) if base_url is not None else None

    def _mutate(data: _JsonDict) -> bool:
        raw_block = data.get("model")
        block: _JsonDict
        if isinstance(raw_block, dict):
            block = raw_block
        else:
            block = {"name": raw_block} if isinstance(raw_block, str) and raw_block else {}
            data["model"] = block
        changed: list[str] = []
        if normalized_url is not None:
            block["base_url"] = normalized_url
            changed.append("base_url")
        if model is not None:
            block["name"] = model.strip()
            changed.append("model")
        if context_tokens is not None and context_tokens > 0:
            block["context_tokens"] = int(context_tokens)
            changed.append("context_tokens")
        if provider is not None:
            block["provider"] = provider.strip().lower()
            changed.append("provider")
        config = data.get("config")
        if isinstance(config, dict):
            for key in changed:                 # 同一個檔案的 config 區塊讀得比 model 區塊晚，會蓋過剛寫的值：把同名鍵拿掉
                config.pop(key, None)
            if not config:
                del data["config"]
        return bool(changed)
    return _write_local_json(path, _mutate, after, strict_existing=strict_existing)


def save_local_node(path: Path, name: str, node_dict: _JsonMapping) -> bool:
    """Write one node into `models.nodes`. A node never carries its key: a literal `api_key` is refused (ValueError,
    without the value); the key goes to ~/.penna/.env and the node holds `api_key_env` (Q21)."""
    if mask_api_key(str(node_dict.get("api_key") or node_dict.get("apiKey") or "")):
        raise ValueError(f"節點 {name} 帶著金鑰本身；金鑰只能放在 ~/.penna/.env，節點只記 api_key_env")

    def _mutate(data: _JsonDict) -> bool:
        _dict_block(_dict_block(data, "models"), "nodes")[name.strip()] = dict(node_dict)
        return True
    return _write_local_json(path, _mutate)


def remove_local_node(path: Path, name: str) -> bool:
    """從 `models.nodes` 移除指定節點（允許移除最後一個節點或名為 default 的節點）；同時清掉指向它的 routing 與 fallback_order。"""
    if not path.is_file():
        return False
    target = name.strip()
    removed = False

    def _mutate(data: _JsonDict) -> bool:
        nonlocal removed
        models = data.get("models")
        if not isinstance(models, dict):
            return False
        nodes = models.get("nodes")
        if not isinstance(nodes, dict) or target not in nodes:
            return False
        del nodes[target]
        removed = True
        _update_node_refs(models, target, None)
        return True
    return _write_local_json(path, _mutate) and removed


def save_local_routing(path: Path, role: str, node_name: str) -> bool:
    def _mutate(data: _JsonDict) -> bool:
        _dict_block(_dict_block(data, "models"), "routing")[role.strip()] = node_name.strip()
        return True
    return _write_local_json(path, _mutate)


@dataclass(frozen=True)
class NodeDeleteResult:
    ok: bool
    deleted_from: Scope | None = None
    cleared_routes: tuple[tuple[Scope, str], ...] = ()
    still_defined_in: Scope | None = None
    error: str = ""


def _scope_path_pairs(
    workdir: Path, home: Path | None = None, *, scope_paths: _ScopePaths | None = None,
) -> list[tuple[Scope, Path]]:
    seen: set[str] = set()
    out: list[tuple[Scope, Path]] = []
    defaults = dict(zip(SCOPES, settings_files(Path(workdir), home)))
    for scope in SCOPES:
        path = Path(scope_paths[scope]) if (scope_paths and scope in scope_paths) else defaults[scope]
        key = os.path.normcase(os.path.realpath(path))
        if key in seen:
            continue
        seen.add(key)
        out.append((scope, path))
    return out


def _read_scope_dict(path: Path) -> _JsonDict | None:
    if not path.is_file():
        return None
    try:
        data = _read_json(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _owners_from_docs(target: str, scope_docs: Mapping[Scope, _JsonDict | None]) -> tuple[Scope, ...]:
    owners: list[Scope] = []
    for scope, data in scope_docs.items():
        if data is None:
            continue
        models = data.get("models")
        nodes = models.get("nodes") if isinstance(models, dict) else None
        if isinstance(nodes, dict) and target in nodes:
            owners.append(scope)
    return tuple(owners)


def _update_node_refs(m_block: _JsonDict, old_name: str, new_name: str | None) -> bool:
    """Clear (`new_name is None`) or repoint routing and fallback_order entries referencing `old_name`."""
    changed = False
    r_block = m_block.get("routing")
    if isinstance(r_block, dict):
        replacement = "" if new_name is None else new_name
        for r_key, r_val in list(r_block.items()):
            if str(r_val or "").strip() == old_name:
                r_block[r_key] = replacement
                changed = True
    fb_list = m_block.get("fallback_order")
    if isinstance(fb_list, list):
        updated = (
            [n for n in fb_list if str(n or "").strip() != old_name]
            if new_name is None
            else [new_name if str(n or "").strip() == old_name else n for n in fb_list]
        )
        if updated != fb_list:
            m_block["fallback_order"] = updated
            changed = True
    return changed


def node_owning_scopes(
    name: str, workdir: Path, home: Path | None = None, *, scope_paths: _ScopePaths | None = None,
) -> tuple[Scope, ...]:
    """Return every scope (ascending precedence) whose settings file defines `models.nodes[name]`."""
    target = name.strip()
    if not target:
        return ()
    scope_docs = {sc: _read_scope_dict(p) for sc, p in _scope_path_pairs(workdir, home, scope_paths=scope_paths)}
    return _owners_from_docs(target, scope_docs)


def node_owning_scope(
    name: str, workdir: Path, home: Path | None = None, *, scope_paths: _ScopePaths | None = None,
) -> Scope | None:
    """Return the highest-precedence scope owning `models.nodes[name]`, or None if not on disk."""
    owners = node_owning_scopes(name, workdir, home, scope_paths=scope_paths)
    return owners[-1] if owners else None


def find_node_route_references(
    name: str, workdir: Path, home: Path | None = None, *, scope_paths: _ScopePaths | None = None,
) -> list[tuple[Scope, str]]:
    """Return all `(scope, role)` pairs across `user`, `project`, `local` referencing `name`."""
    target = name.strip()
    if not target:
        return []
    refs: list[tuple[Scope, str]] = []
    for scope, path in _scope_path_pairs(workdir, home, scope_paths=scope_paths):
        data = _read_scope_dict(path)
        models = data.get("models") if isinstance(data, dict) else None
        routing = models.get("routing") if isinstance(models, dict) else None
        if isinstance(routing, dict):
            refs.extend((scope, str(r).strip()) for r, v in routing.items() if str(v or "").strip() == target)
    return refs


def _atomic_multi_scope_write(plans: list[tuple[Scope, Path, Callable[[_JsonDict], bool]]]) -> tuple[bool, str]:
    """Pre-validate and apply per-file mutations with best-effort raw-byte rollback on any write failure."""
    backups: list[tuple[Path, bytes | None]] = []
    for scope, path, _ in plans:
        if path.is_file():
            try:
                raw = path.read_bytes()
                text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
                parsed = json.loads(text or "{}")
            except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
                return False, f"{scope} 設定檔無法讀取或格式異常（{path}：{exc}）"
            if not isinstance(parsed, dict):
                return False, f"{scope} 設定檔根節點必須是 JSON 物件（{path}）"
            backups.append((path, raw))
        else:
            backups.append((path, None))
    written: list[tuple[Path, bytes | None]] = []
    for (scope, path, mutate), (_, orig_bytes) in zip(plans, backups):
        if not _write_local_json(path, mutate):
            for prev_path, prev_bytes in reversed(written):
                try:
                    if prev_bytes is None:
                        prev_path.unlink(missing_ok=True)
                    else:
                        _replace_with_bytes(prev_path, prev_bytes)
                except OSError:
                    pass
            return False, f"無法寫入 {scope} 設定檔（{path}）"
        written.append((path, orig_bytes))
    return True, ""


def delete_node_across_scopes(
    name: str, workdir: Path, home: Path | None = None, *,
    target_scope: Scope | None = None, scope_paths: _ScopePaths | None = None,
) -> NodeDeleteResult:
    """Atomically delete `name` from its owning scope and sweep all dangling routes across affected scopes."""
    target = name.strip()
    if not target:
        return NodeDeleteResult(ok=False, error="節點名稱不能空白")
    pairs = dict(_scope_path_pairs(workdir, home, scope_paths=scope_paths))
    scope_docs: dict[Scope, _JsonDict | None] = {sc: _read_scope_dict(p) for sc, p in pairs.items()}
    owners = _owners_from_docs(target, scope_docs)
    delete_scope: Scope | None = target_scope if target_scope is not None else (owners[-1] if owners else None)
    remaining = [s for s in owners if s != delete_scope]
    sweep_routes = not remaining
    cleared: list[tuple[Scope, str]] = []
    plans: list[tuple[Scope, Path, Callable[[_JsonDict], bool]]] = []
    for scope, path in pairs.items():
        need_del_node = scope == delete_scope and scope in owners
        data = scope_docs[scope]
        models = data.get("models") if isinstance(data, dict) else None
        routing = models.get("routing") if isinstance(models, dict) else None
        fb = models.get("fallback_order") if isinstance(models, dict) else None
        scope_roles = (
            [str(r).strip() for r, v in routing.items() if str(v or "").strip() == target]
            if (sweep_routes and isinstance(routing, dict)) else []
        )
        need_fb_clean = sweep_routes and isinstance(fb, list) and any(str(n or "").strip() == target for n in fb)
        if not (need_del_node or scope_roles or need_fb_clean):
            continue
        cleared.extend((scope, role) for role in scope_roles)

        def _make_mutator(drop_node: bool, clean_refs: bool) -> Callable[[_JsonDict], bool]:
            def _mutate(doc: _JsonDict) -> bool:
                m_block = doc.get("models")
                if not isinstance(m_block, dict):
                    return False
                changed = False
                if drop_node:
                    nodes = m_block.get("nodes")
                    if isinstance(nodes, dict) and target in nodes:
                        del nodes[target]
                        changed = True
                if clean_refs and _update_node_refs(m_block, target, None):
                    changed = True
                return changed
            return _mutate

        plans.append((scope, path, _make_mutator(need_del_node, sweep_routes)))
    if plans:
        ok, err = _atomic_multi_scope_write(plans)
        if not ok:
            return NodeDeleteResult(ok=False, error=err)
    return NodeDeleteResult(
        ok=True,
        deleted_from=delete_scope if (delete_scope in owners) else None,
        cleared_routes=tuple(cleared),
        still_defined_in=remaining[-1] if remaining else None,
    )


def rename_node_across_scopes(
    old_name: str, new_name: str, node_dict: _JsonMapping, scope: str,
    workdir: Path, home: Path | None = None, *, scope_paths: _ScopePaths | None = None,
) -> tuple[bool, str]:
    """Atomically write `new_name` into `scope`, drop `old_name` from `scope`, and repoint affected routes."""
    if scope not in SCOPES:
        return False, f"未知範圍 {scope!r}"
    typed_scope: Scope = "user" if scope == "user" else ("project" if scope == "project" else "local")
    if mask_api_key(str(node_dict.get("api_key") or node_dict.get("apiKey") or "")):
        raise ValueError(f"節點 {new_name} 帶著金鑰本身；金鑰只能放在 ~/.penna/.env，節點只記 api_key_env")
    old_n, new_n = old_name.strip(), new_name.strip()
    pairs = dict(_scope_path_pairs(workdir, home, scope_paths=scope_paths))
    scope_docs: dict[Scope, _JsonDict | None] = {sc: _read_scope_dict(p) for sc, p in pairs.items()}
    owners = _owners_from_docs(old_n, scope_docs)
    repoint_routes = old_n != new_n and not [s for s in owners if s != typed_scope]
    plans: list[tuple[Scope, Path, Callable[[_JsonDict], bool]]] = []
    for sc, path in pairs.items():
        is_target = sc == typed_scope
        data = scope_docs[sc]
        models = data.get("models") if isinstance(data, dict) else None
        routing = models.get("routing") if isinstance(models, dict) else None
        fb = models.get("fallback_order") if isinstance(models, dict) else None
        has_ref = repoint_routes and (
            (isinstance(routing, dict) and any(str(v or "").strip() == old_n for v in routing.values()))
            or (isinstance(fb, list) and any(str(n or "").strip() == old_n for n in fb))
        )
        if not (is_target or has_ref):
            continue

        def _make_mutator(write_here: bool, update_refs: bool) -> Callable[[_JsonDict], bool]:
            def _mutate(doc: _JsonDict) -> bool:
                changed = False
                if write_here:
                    nodes = _dict_block(_dict_block(doc, "models"), "nodes")
                    if old_n != new_n and old_n in nodes:
                        del nodes[old_n]
                    nodes[new_n] = dict(node_dict)
                    changed = True
                if update_refs:
                    m_block = doc.get("models")
                    if isinstance(m_block, dict) and _update_node_refs(m_block, old_n, new_n):
                        changed = True
                return changed
            return _mutate

        plans.append((sc, path, _make_mutator(is_target, repoint_routes)))
    return _atomic_multi_scope_write(plans)


DEFAULT_NODE = "default"
_LITERAL_KEY_NAMES = ("api_key", "apiKey")


def save_endpoint_key(path: Path, key: str, home: Path | None = None, *,
                      strict_existing: bool = False) -> bool:
    """The key of the main endpoint (`/config set api_key`, `/settings api-key`): into ~/.penna/.env as
    PENNA_KEY_DEFAULT, and the `model` block of `path` holds `api_key_env` naming it; the loader turns that into the
    `api_key` of that scope, so the one resolver ranks it. A literal key an older version left in the same file is
    removed. ValueError (never quoting the key) when .env cannot hold the key; False when `path` could not be written."""
    if not key.strip():
        raise ValueError("金鑰不可以是空的；要移除請用 /config reset api_key")
    if strict_existing and path.is_file():
        try:
            _read_strict_settings_dict(path)
        except OSError:
            return False
    env_name = node_key_env_name(DEFAULT_NODE)
    try:
        set_user_env_var(env_name, key, home)
    except OSError as e:
        raise ValueError(f"金鑰寫不進 ~/.penna/.env（{e.strerror or type(e).__name__}）") from e
    activate_user_env_var(env_name, key)            # 同一個對話馬上讀得到；真實的環境變數已有同名時不蓋它

    def _mutate(data: _JsonDict) -> bool:
        raw_block = data.get("model")
        block: _JsonDict
        if isinstance(raw_block, dict):
            block = raw_block
        else:
            block = {"name": raw_block} if isinstance(raw_block, str) and raw_block else {}
            data["model"] = block
        block["api_key_env"] = env_name
        for holder in (data, block, data.get("config")):
            if isinstance(holder, dict):
                for name in _LITERAL_KEY_NAMES:
                    holder.pop(name, None)
        if data.get("config") == {}:
            del data["config"]
        return True
    return _write_local_json(path, _mutate, strict_existing=strict_existing)


def save_setting(key: str, value: object, scope: Scope = "local", workdir: Path | None = None,
                 home: Path | None = None, path: Path | None = None) -> bool:
    """Write one setting into the file of `scope` (`path` names that file when it is not the standard one)."""
    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise KeyError(key)
    val = spec.coerce(value)
    if key == "llm_judges_enabled" and scope in UNTRUSTED_SCOPES and val:
        raise ValueError("llm_judges_enabled 只能在使用者設定檔開啟，專案設定只能關閉")
    path = path or settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)
    if key == "api_key":
        return save_endpoint_key(path, str(val), home, strict_existing=True)  # 金鑰不進任何 JSON（Q21）
    user_path = settings_path_for_scope("user", workdir if workdir is not None else Path.cwd(), home)
    is_user_file = os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(user_path))
    slot = slot_for_setting(key) if is_user_file else None
    after = (lambda: record_explicit(path.parent, [slot.id])) if slot is not None else None   # 你選的值，升級時不動
    if key in _MODEL_BLOCK_KEYS:
        return save_local_model_settings(
            path,
            base_url=val if key == "base_url" and isinstance(val, str) else None,
            model=val if key == "model" and isinstance(val, str) else None,
            context_tokens=val if key == "context_tokens" and isinstance(val, int) else None,
            provider=val if key == "provider" and isinstance(val, str) else None,
            after=after,
            strict_existing=True,
        )

    def _mutate(data: _JsonDict) -> bool:
        if key == "permission_mode":
            _dict_block(data, "permissions")["defaultMode"] = val
        else:
            _dict_block(data, "config")[key] = val
        return True
    return _write_local_json(path, _mutate, after, strict_existing=True)


def _reset_in_scope(path: Path, *, user_slot: tuple[str, object] | None,
                    mutate: Callable[[_JsonDict], bool],
                    defaults: _JsonMapping | None = None) -> bool:
    if not path.is_file():
        return False
    changed = False

    def _wrapped(data: _JsonDict) -> bool:
        nonlocal changed
        if user_slot is not None and user_slot[0] in generated_slots(
            data, read_baseline(path.parent), defaults=defaults,
        ):
            return False                    # 已經是 Penna 寫的內建預設值，沒有可還原的
        changed = mutate(data)
        return changed

    after = (lambda: record_generated(path.parent, {user_slot[0]: user_slot[1]})) if user_slot is not None else None
    return _write_local_json(path, _wrapped, after) and changed


def reset_setting(key: str, scope: Scope = "local", workdir: Path | None = None,
                  home: Path | None = None) -> bool:
    if key not in CONFIG_SPECS:
        raise KeyError(key)
    path = settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)
    user_path = settings_path_for_scope("user", workdir if workdir is not None else Path.cwd(), home)
    is_user_file = os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(user_path))
    slot = slot_for_setting(key) if is_user_file else None
    defaults = builtin_defaults() if slot is not None else None
    default = defaults[slot.id] if (slot is not None and defaults is not None) else None

    def _mutate(data: _JsonDict) -> bool:
        removed = False

        def _pop(d: object, names: tuple[str, ...]) -> None:
            nonlocal removed
            if isinstance(d, dict):
                for name in names:
                    if name in d:
                        del d[name]
                        removed = True

        if key in _MODEL_BLOCK_KEYS:
            if key == "model" and isinstance(data.get("model"), str):
                _pop(data, ("model",))
            else:
                _pop(data.get("model"), _MODEL_BLOCK_KEYS[key])
                if key != "model":
                    _pop(data, _MODEL_BLOCK_KEYS[key])
            if data.get("model") == {}:
                del data["model"]
        elif key == "permission_mode":
            _pop(data.get("permissions"), ("defaultMode",))
        _pop(data.get("config"), (key,))            # 手寫在 config 區塊的同名鍵啟動時也會生效
        if data.get("config") == {}:
            del data["config"]
        if slot is not None and removed:    # User 檔要保持完整：寫回內建預設值，再標成自動產生
            _dict_block(data, slot.block)[slot.name] = default
        return removed

    return _reset_in_scope(
        path,
        user_slot=(slot.id, default) if slot is not None else None,
        mutate=_mutate,
        defaults=defaults,
    )


def save_constant(name: str, value: object, scope: Scope = "local", workdir: Path | None = None,
                  home: Path | None = None, path: Path | None = None) -> bool:
    """Write one Operational Constant into the `constants` block of the file of `scope`. The value is validated against
    the registry first (ValueError, nothing written). In User Scope the value becomes an Explicit Value."""
    spec = CONSTANTS.get(name)
    if spec is None:
        raise KeyError(name)
    val = spec.parse(value)
    path = path or settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)
    after = (lambda: record_explicit(path.parent, [f"constants.{name}"])) if scope == "user" else None

    def _mutate(data: _JsonDict) -> bool:
        _dict_block(data, "constants")[name] = val
        return True
    return _write_local_json(path, _mutate, after)


def reset_constant(name: str, scope: Scope = "local", workdir: Path | None = None, home: Path | None = None,
                   path: Path | None = None) -> bool:
    """Take one constant back to the built-in default, the way /config reset does: User Scope keeps the complete file
    (the default is written back and the entry is a Generated Default again); Project and Local drop the key.
    False when there was nothing to reset."""
    spec = CONSTANTS.get(name)
    if spec is None:
        raise KeyError(name)
    path = path or settings_path_for_scope(scope, workdir if workdir is not None else Path.cwd(), home)

    def _mutate(data: _JsonDict) -> bool:
        block = data.get("constants")
        if not isinstance(block, dict) or name not in block:
            return False
        if scope == "user":
            block[name] = spec.default
        else:
            del block[name]
            if not block:
                del data["constants"]
        return True

    user_slot = (f"constants.{name}", spec.default) if scope == "user" else None
    return _reset_in_scope(path, user_slot=user_slot, mutate=_mutate)


def _require_valid_plugin_prefix(prefix: str) -> str:
    cleaned = str(prefix or "").strip()
    if not cleaned:
        raise ValueError("plugin prefix cannot be empty")
    if not valid_plugin_prefix(cleaned):
        raise ValueError(f"Invalid plugin prefix: {prefix!r}")
    return cleaned


def _require_valid_plugin_exec_key(key: str) -> str:
    raw = str(key or "").strip()
    if raw.casefold().startswith("project:"):
        return f"project:{_require_valid_plugin_prefix(raw[len('project:'):])}"
    return _require_valid_plugin_prefix(raw)


def _update_user_plugin_list(
    key: str,
    prefix: str,
    add: bool,
    *,
    sort_items: bool,
    home: Path | None = None,
    validate: Callable[[str], str] = _require_valid_plugin_prefix,
) -> list[str]:
    cleaned = validate(prefix)
    path = penna_home(home) / "settings.json"
    result: list[str] = []

    def _mutate(data: _JsonDict) -> bool:
        nonlocal result
        raw = data.get(key)
        existing: list[str] = []
        seen: set[str] = set()
        for item in raw if isinstance(raw, list) else ():
            if isinstance(item, str) and (val := item.strip()) and (fold := val.casefold()) not in seen:
                seen.add(fold)
                existing.append(val)
        target_fold = cleaned.casefold()
        if add:
            updated = existing if target_fold in seen else [*existing, cleaned]
            if sort_items:
                updated = sorted(updated, key=str.casefold)
        else:
            updated = [x for x in existing if x.casefold() != target_fold]
        result = list(updated)
        if not add and not updated:
            had_key = key in data
            data.pop(key, None)
            return had_key
        if raw == updated:
            return False
        data[key] = updated
        return True

    if not _write_local_json(path, _mutate):
        raise OSError(f"無法寫入使用者設定檔：{path}")
    return result


def set_plugin_disabled(prefix: str, disabled: bool, *, home: Path | None = None) -> list[str]:
    """Atomically update user-scope `disabledPlugins` in `~/.penna/settings.json` and return the updated list."""
    return _update_user_plugin_list("disabledPlugins", prefix, disabled, sort_items=True, home=home)


def set_plugin_exec_approved(prefix: str, approved: bool, *, home: Path | None = None) -> list[str]:
    """Atomically update user-scope `approvedPluginExec` in `~/.penna/settings.json` (ADR 0006)."""
    return _update_user_plugin_list(
        "approvedPluginExec", prefix, approved, sort_items=False, home=home, validate=_require_valid_plugin_exec_key,
    )
