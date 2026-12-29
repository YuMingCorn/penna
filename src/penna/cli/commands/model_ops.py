"""Model node registration, probing, role routing, and panel callback helpers."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.text import Text

from penna.cli.commands.registry import (
    MODEL_SCOPE_DEFAULT,
    REMOTE_PROJECT_SETTINGS_DISABLED_MSG,
    App,
    Result,
    effective_sources,
    is_remote_app,
    record_setting,
    refresh_screen,
    scope_path,
)
from penna.cli.panels.model import (
    PROVIDER_TEMPLATES,
    NodeForm,
    ProviderTemplate,
    blank_node_draft,
    draft_from_node,
)
from penna.cli.panels.panel import (
    AUTO_ROUTE_LABEL,
    UNASSIGNED,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    config_fingerprint,
    probe_status,
)
from penna.cli.render import data_table, section
from penna.cli.tui_state import Choice
from penna.config.primitives import (
    LOCAL_PROVIDER,
    mask_api_key,
    mask_url_password,
    parse_token_count,
    valid_env_name,
)
from penna.config.sources import RANK, describe, effective_rank, scoped_value_notice
from penna.config.specs import CONFIG_SPECS
from penna.context.config import (
    Config,
    activate_user_env_var,
    node_key_env_name,
    remove_user_env_var,
    set_user_env_var,
)
from penna.context.settings import (
    SCOPES,
    delete_node_across_scopes,
    find_node_route_references,
    load_settings,
    node_owning_scope,
    node_owning_scopes,
    remove_local_node,
    rename_node_across_scopes,
    save_local_node,
    save_local_routing,
)
from penna.model.classifier import PermissionClassifier
from penna.model.dialect import EngineProbe, parse_engine
from penna.model.endpoint import endpoint_key
from penna.model.pool import (
    VALID_ROLES,
    ModelNodeConfig,
    ModelPool,
    node_base_url,
    provider_default,
    resolve_api_key,
)
from penna.model.providers import make_model
from penna.permission.engine import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
)

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.repetition import RepetitionConfig


async def reprobe_node(app: App, model: ModelClient) -> None:
    refresh = getattr(model, "refresh_probe", None)
    if refresh is None:
        return
    info = await refresh()
    fact = getattr(model, "window", None)
    if fact is None:
        return
    app.console.print(Text(f"· 上下文視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
    if fact.warning:
        app.console.print(Text(fact.warning, style="yellow"), soft_wrap=True)
    elif not info.healthy:
        base_url = str(getattr(model, "base_url", ""))
        app.console.print(Text(f"無法探測 {mask_url_password(base_url)}（{info.error or '沒有回應'}）", style="yellow"),
                          soft_wrap=True)

MODEL_ADD_USAGE = ("用法：/model add <節點名稱> <位址> [模型名稱] [tier1|tier2] "
                    "[--provider openai|anthropic|gemini|codex] [--key-env 環境變數名稱 | --api-key 金鑰] [--ctx 視窗tokens] "
                    "[--engine 引擎] [--timeout 秒] [--scope user|project|local]\n"
                    "寫入哪一層：預設 user（~/.penna/settings.json，每個專案都用得到）；project 是專案共用的設定，local 只在這台機器的這個專案。\n"
                    "互動模式下只打 /model add（不帶參數）會開啟節點表單（或逐步提問）。\n"
                    "本機範例：\n"
                    "  Ollama：/model add ollama http://127.0.0.1:11434/v1 qwen2.5-coder:32b\n"
                    "  vLLM / LM Studio / llama.cpp：/model add local http://127.0.0.1:8000/v1 "
                    "Qwen/Qwen2.5-Coder-32B-Instruct tier1\n"
                    "雲端範例（位址寫 - 表示用官方端點）：\n"
                    "  Anthropic：/model add claude - claude-sonnet-4-5 --provider anthropic --key-env ANTHROPIC_API_KEY\n"
                    "  Gemini：/model add gemini - gemini-2.5-pro --provider gemini --key-env GEMINI_API_KEY\n"
                    "  OpenAI：/model add openai - gpt-5 --provider codex --key-env OPENAI_API_KEY\n"
                    "API key 建議放在環境變數，用 --key-env 指給節點（設定檔只記變數名稱）；"
                    "也可以用 --api-key 直接給金鑰，它只會寫進 ~/.penna/.env 的 PENNA_KEY_<節點名稱>，設定檔只記變數名稱，畫面上只顯示遮罩。"
                    "雲端 provider 兩個都沒給時讀它慣用的變數，例如 ANTHROPIC_API_KEY。")

_valid_env_name = valid_env_name

_parse_tokens = parse_token_count

def parse_model_add(tokens: list[str]) -> tuple[list[str], dict, str]:
    flags = {"--key-env": "api_key_env", "--api-key": "api_key", "--ctx": "context_tokens", "--engine": "engine",
             "--timeout": "timeout_s", "--provider": "provider"}
    positional: list[str] = []
    opts: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok.startswith("--"):
            positional.append(tok)
            continue
        flag, eq, value = tok.partition("=")
        if flag not in flags:
            return [], {}, f"不認得的選項 {flag}。\n{MODEL_ADD_USAGE}"
        if not eq:
            if i >= len(tokens) or tokens[i].startswith("--"):
                return [], {}, f"{flag} 後面要接一個值。\n{MODEL_ADD_USAGE}"
            value, i = tokens[i], i + 1
        key = flags[flag]
        if key == "api_key_env":
            if not _valid_env_name(value):
                return [], {}, "--key-env 要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身。"
            opts[key] = value
        elif key == "api_key":
            if not value.strip() or value.strip() == "local":
                return [], {}, "--api-key 後面要接金鑰本身；金鑰放在環境變數的話改用 --key-env 變數名稱。"
            opts[key] = value.strip()
        elif key == "context_tokens":
            n = _parse_tokens(value)
            if n is None:
                return [], {}, "--ctx 要填 1024 以上的 tokens 數（例如 32768 或 32k）。"
            opts[key] = n
        elif key == "engine":
            try:
                opts[key] = parse_engine(value)
            except ValueError as e:
                return [], {}, str(e)
        elif key == "provider":
            try:
                opts[key] = CONFIG_SPECS["provider"].coerce(value)
            except ValueError as e:
                return [], {}, str(e)
        else:
            try:
                seconds = float(value)
            except ValueError:
                seconds = 0.0
            if not math.isfinite(seconds) or seconds <= 0:
                return [], {}, "--timeout 要填大於 0 的秒數（例如 120）。"
            opts[key] = seconds
    if "api_key" in opts and "api_key_env" in opts:
        return [], {}, "--api-key 和 --key-env 只能擇一：金鑰直接給（寫進 ~/.penna/.env），或從你指定的環境變數讀。"
    return positional, opts, ""

def _key_label(ncfg: ModelNodeConfig) -> str:
    """節點金鑰的顯示方式：env:變數名稱、遮罩後的字面金鑰（sk-***1234），或 —。絕不顯示原始金鑰。"""
    if ncfg.api_key_env:
        return f"env:{ncfg.api_key_env}"
    return mask_api_key(ncfg.api_key) or "—"


def _classifier_timeout(app: App) -> float:
    val = getattr(app.cfg, "classifier_timeout", None)
    if val is None:
        val = getattr(getattr(app.agent, "config", None), "classifier_timeout", None)
    return float(val) if val is not None else float(Config.classifier_timeout)


def _classifier_two_stage(app: App) -> bool:
    val = getattr(app.cfg, "classifier_two_stage", None)
    return bool(val) if val is not None else bool(Config.classifier_two_stage)

def resolve_classifier_model(pool: ModelPool | None, cfg: Config | None, *, rep_cfg: RepetitionConfig | None = None) -> ModelClient | None:
    """Resolve the runtime classifier model.

    Precedence: explicit `models.routing.classifier` Role Route > legacy `cfg.classifier_model` > pool fallback.
    """
    if pool is None or not getattr(pool, "is_configured", False):
        return None
    explicit = (pool.routing.get("classifier") or "").strip() if hasattr(pool, "routing") else ""
    if explicit and explicit in getattr(pool, "models", {}):
        return pool.for_role("classifier")
    legacy = (getattr(cfg, "classifier_model", "") or "").strip() if cfg is not None else ""
    lead_model = pool.for_role("lead")
    lead_name = getattr(lead_model, "name", "") or (getattr(cfg, "model", "") if cfg is not None else "")
    if legacy and legacy != lead_name:
        base_lead = getattr(lead_model, "base", lead_model)
        target_base_url = getattr(base_lead, "base_url", "") or (getattr(cfg, "base_url", "") if cfg is not None else "")
        target_key = endpoint_key(target_base_url)
        for attached in getattr(pool, "attached", ()):
            if (
                getattr(attached, "name", "") == legacy
                and endpoint_key(getattr(attached, "base_url", "")) == target_key
            ):
                attached.concurrency_setting = getattr(base_lead, "concurrency_setting", None)
                ep = getattr(attached, "endpoint", None)
                if ep is not None and hasattr(ep, "refresh"):
                    ep.refresh()
                return attached
        effective_rep = rep_cfg if rep_cfg is not None else getattr(pool, "repetition_config", None)
        inline_tc = (getattr(cfg, "inline_tool_calls", getattr(pool, "inline_tool_calls", True))
                     if cfg is not None else getattr(pool, "inline_tool_calls", True))
        clf_model = make_model(
            getattr(base_lead, "provider", "") or (getattr(cfg, "provider", "") if cfg is not None else ""),
            base_url=target_base_url,
            api_key=getattr(base_lead, "api_key", "") or (getattr(cfg, "api_key", "") if cfg is not None else ""),
            model=legacy,
            temperature=0.0,
            max_concurrency=getattr(base_lead, "concurrency_setting", None),
            engine=getattr(base_lead, "engine", getattr(cfg, "engine", "auto") if cfg is not None else "auto"),
            repetition_config=effective_rep,
            inline_tool_calls=inline_tc,
        )
        pool.attach(clf_model)
        return clf_model
    return pool.for_role("classifier")

def model_setting_value(node_name: str, model: ModelClient | None) -> str:
    name = str(getattr(model, "name", "") or "")
    node = (node_name or "").strip()
    if node and name and node != name:
        return f"{node}:{name}"
    return name or node or ""

def sync_agent_models(app: App, reason: str = "/model") -> None:
    """同步 agent.scope.model、classifier、sidecar 與 cfg，支援從空池新增第一個節點或刪光全部節點。"""
    pool = app.agent.services.model_pool
    perms = getattr(app.agent.services, "permissions", None)
    judges_on = bool(getattr(app.cfg, "llm_judges_enabled", False)
                     or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False))
    if pool.is_configured:
        new_lead = pool.for_role("lead")
        if app.agent.scope.model is not new_lead:
            app.agent.discard_sidecar(reason)
        app.agent.scope.model = new_lead
        base_lead = getattr(new_lead, "base", new_lead)
        lead_key = endpoint_key(getattr(base_lead, "base_url", ""))
        lead_conc = getattr(base_lead, "concurrency_setting", None)
        for att in getattr(pool, "attached", ()):
            if endpoint_key(getattr(att, "base_url", "")) == lead_key:
                att.concurrency_setting = lead_conc
        if app.cfg is not None:
            app.cfg.base_url = getattr(new_lead, "base_url", "") or getattr(app.cfg, "base_url", "")
            app.cfg.model = getattr(new_lead, "name", "") or getattr(app.cfg, "model", "")
        if perms is not None:
            if not judges_on:
                perms.classifier = None
                perms.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON
            else:
                clf_model = resolve_classifier_model(pool, app.cfg)
                timeout = _classifier_timeout(app)
                two_stage = _classifier_two_stage(app)
                if clf_model is None:
                    perms.classifier = None
                    perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
                elif perms.classifier is not None:
                    perms.classifier.model = clf_model
                    perms.classifier.timeout = timeout
                    perms.classifier.two_stage = two_stage
                    perms.classifier_disabled_reason = ""
                else:
                    perms.classifier = PermissionClassifier(
                        clf_model,
                        timeout=timeout,
                        pool=pool,
                        two_stage=two_stage,
                    )
                    perms.classifier.on_usage = lambda p, c: app.agent.scope.usage.root().child("classifier").call(p, c)
                    perms.classifier.activity_registry = app.agent.services.agent_registry
                    perms.classifier_disabled_reason = ""
        if hasattr(pool, "wire"):
            pool.wire()
    else:
        if app.agent.scope.model is not None:
            app.agent.discard_sidecar(reason)
        app.agent.scope.model = None
        if app.cfg is not None:
            app.cfg.base_url = ""
            app.cfg.model = ""
        if perms is not None:
            perms.classifier = None
            perms.classifier_disabled_reason = (
                CLASSIFIER_DISABLED_JUDGES_REASON if not judges_on else CLASSIFIER_UNAVAILABLE_ROUTE_REASON
            )
    services = getattr(app.agent, "services", None)
    if services is not None and hasattr(services, "sync_concurrency"):
        sync_cfg = app.cfg if hasattr(app.cfg, "max_background_tasks") else getattr(app.agent, "config", app.cfg)
        services.sync_concurrency(
            pool=pool,
            cfg=sync_cfg,
            fg_slots=getattr(getattr(app.agent, "scope", None), "subagent_slots", None),
        )
    refresh_screen(app)

def print_model_table(app: App) -> None:
    pool, c = app.agent.services.model_pool, app.console
    if not pool.configs:
        c.print(Text("尚未設定任何模型節點。請輸入 /model 開啟管理面板新增節點。",
                     style="yellow"), soft_wrap=True)
        return
    rows = []
    any_cloud = any(n.provider != LOCAL_PROVIDER for n in pool.configs.values())      # 有雲端節點才多一欄供應商
    any_key = any(_key_label(n) != "—" for n in pool.configs.values())                 # 有節點設了金鑰才多一欄（只顯示遮罩）
    for nname, ncfg in pool.configs.items():
        m = pool.models[nname]
        roles = [r for r in VALID_ROLES if pool.role_node_name(r) == nname]
        cloud = ncfg.provider != LOCAL_PROVIDER
        dialect = getattr(m, "dialect", None)
        engine = ncfg.engine if ncfg.engine != "auto" or dialect is None else f"auto→{dialect.name}"
        rows.append([
            nname,
            *([ncfg.provider] if any_cloud else []),
            "—" if cloud else engine,
            ncfg.tier,
            m.name or "(自動)",
            mask_url_password(str(getattr(m, "base_url", ""))),
            *([_key_label(ncfg)] if any_key else []),
            ", ".join(roles) or "—",
            pool.circuit_label(nname),
        ])
    headers = ["節點", *(["供應商"] if any_cloud else []), "引擎", "層級", "模型", "位址", *(["金鑰"] if any_key else []),
               "角色", "狀態"]
    c.print(section(c, "模型節點與角色分流", data_table(headers, rows, align="left")))

async def _probe_infos(app: App, names: list[str]) -> dict[str, Any]:
    """探測這幾個節點（空清單＝全部），回傳 節點 → 探測結果；不支援探測的節點不在結果裡。什麼都不印。"""
    pool = app.agent.services.model_pool
    if not names:
        return await pool.probe_all()
    found = {}
    for nname in names:
        refresh = getattr(pool.models.get(nname), "refresh_probe", None)
        if refresh is not None:
            found[nname] = await refresh()
    return found

async def probe_nodes(app: App, names: list[str]) -> Result:
    """/model test（或 probe）：不給名稱就探測全部節點，給了名稱只探測那幾個。"""
    pool, c = app.agent.services.model_pool, app.console
    if not pool.models and not names:
        c.print(Text("尚未設定任何模型節點，沒有可探測的節點。請先輸入 /model 新增節點。", style="yellow"))
        return Result()
    unknown = [n for n in names if n not in pool.models]
    if unknown:
        c.print(Text(f"找不到節點 {unknown[0]!r}", style="red"))
        return Result(error=True)
    found = await _probe_infos(app, names)
    rows = []
    for nname, info in found.items():
        status = probe_status(info)
        ctx_s = f"{info.context_tokens:,}" if info.context_tokens else "—"
        models_s = ", ".join(info.models[:3]) + ("…" if len(info.models) > 3 else "")
        rows.append([nname, info.dialect, pool.configs[nname].tier, ctx_s, models_s or "(無)", status])
    c.print(section(c, "節點健康與引擎探測",
                    data_table(["節點", "引擎", "層級", "視窗", "可用模型", "狀態"], rows, align="left")))
    return Result()

def _scope_layers(app: App, attr: str, name: str) -> dict[str, Any]:
    """What each JSON layer holds right now for one node (`node_layers`) or one role's route (`routing_layers`)."""
    remote = is_remote_app(app)
    settings = load_settings(
        app.agent.scope.workdir,
        restrict_project=True if remote else bool(getattr(app.cfg, "restrict_project", False)),
        include_project=not remote,
    )
    return dict(getattr(settings, attr).get(name, {}))

def _all_node_layers(app: App) -> dict[str, dict[str, Any]]:
    remote = is_remote_app(app)
    settings = load_settings(
        app.agent.scope.workdir,
        restrict_project=True if remote else bool(getattr(app.cfg, "restrict_project", False)),
        include_project=not remote,
    )
    return settings.node_layers

def _node_summary(entry: object) -> str:
    if not isinstance(entry, dict):
        return str(entry)
    return str(entry.get("model") or entry.get("base_url") or entry.get("provider") or "(未指定)")

def _node_shadow(app: App, name: str, scope: str, entry: dict[str, Any]) -> str:
    """Why a node written to `scope` is not the one in force (empty when it is): the resolver's sentence."""
    layers = _scope_layers(app, "node_layers", name)
    layers[scope] = entry
    notice = scoped_value_notice(f"models.nodes.{name}", layers, scope, _node_summary)
    if name != "default":
        return notice
    # 主端點的欄位還有環境變數、命令列旗標和別的設定值要比：順位不低於這個範圍的來源會蓋過節點的值（模型池用同一個順位）
    resolved = effective_sources(app)
    present = {"base_url": str(entry.get("base_url") or entry.get("url") or entry.get("ip") or "").strip(), "model": str(entry.get("model") or entry.get("name") or "").strip(),
               "api_key": str(entry.get("api_key_env") or entry.get("api_key") or "").strip()}
    above = [f"{field}（{describe(r)}）" for field, value in present.items()
             if value and (r := resolved.get(field)) is not None and r.source != "default" and not r.generated
             and effective_rank(r) >= RANK[scope]]
    if not above:
        return notice
    extra = f"但主端點的 {'、'.join(above)} 優先，節點裡的同名欄位不生效"
    return f"{notice}；{extra}" if notice else extra

def _node_still_defined(app: App, name: str, scope: str) -> str:
    """The highest scope other than `scope` that still defines node `name` ("" when none does)."""
    others = [s for s in _scope_layers(app, "node_layers", name) if s != scope]
    return max(others, key=SCOPES.index) if others else ""

def route_shadow(app: App, role: str, scope: str, node: str) -> str:
    layers = _scope_layers(app, "routing_layers", role)
    layers[scope] = node
    return scoped_value_notice(f"models.routing.{role}", layers, scope)

def _store_node_key(app: App, ncfg: ModelNodeConfig) -> tuple[ModelNodeConfig, str, str]:
    """Q21: a key given as text goes to ~/.penna/.env as PENNA_KEY_<NODE> and the node keeps only `api_key_env`.
    Returns (node config without the key, error text, note text). The key is never printed; the session sees it at once."""
    secret = (ncfg.api_key or "").strip()
    if not mask_api_key(secret):
        return ncfg, "", ""
    env_name = node_key_env_name(ncfg.name)
    pool = app.agent.services.model_pool
    taken = [n for n, c in pool.configs.items() if n != ncfg.name and c.api_key_env == env_name]
    taken += [n for n, layers in _all_node_layers(app).items()
              if n != ncfg.name and any(v.get("api_key_env") == env_name for v in layers.values())]
    if taken or (ncfg.name != "default" and env_name == node_key_env_name("default")):
        who = taken[0] if taken else "default（主端點）"
        return ncfg, (f"沒有新增節點：變數 {env_name} 已經是節點 {who} 的金鑰，兩個名稱整理成同一個變數；"
                      "請換一個節點名稱，或改用 --key-env 指定另一個環境變數"), ""
    try:
        set_user_env_var(env_name, secret)
    except ValueError as e:
        return ncfg, f"沒有新增節點：{e}", ""
    except OSError as e:
        return ncfg, f"沒有新增節點：金鑰寫不進 ~/.penna/.env（{e.strerror or type(e).__name__}）", ""
    note = "" if activate_user_env_var(env_name, secret) else (
        f"但行程裡已經有真實的環境變數 {env_name}，它優先於 ~/.penna/.env 的這一行；這次對話用的是環境變數的值")
    child_env = getattr(app.agent.services, "child_env", None)
    if child_env is not None:
        child_env.register_credential(secret)
        child_env.dotenv_names.add(env_name)
    return replace(ncfg, api_key="local", api_key_env=env_name), "", note

async def register_node(app: App, scope: str, ncfg: ModelNodeConfig) -> None:
    """指令列與引導式 /model add 共用：金鑰另存 ~/.penna/.env、寫進選定範圍的設定檔、加進模型池、重新綁定用到它的角色、
    印出確認並重新探測。高一層的範圍已經有同名節點時，只寫檔並說明生效的是哪一份，這次對話的模型池不動。"""
    if is_remote_app(app) and scope in ("project", "local"):
        app.console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
        return
    pool, c = app.agent.services.model_pool, app.console
    nname = ncfg.name
    path = scope_path(app, scope)
    ncfg, key_error, key_warning = _store_node_key(app, ncfg)
    if key_error:
        c.print(Text(key_error, style="red"), soft_wrap=True)
        return
    where = f"{scope}：{path}"
    stored = ncfg.api_key_env == node_key_env_name(nname) and ncfg.api_key_env != ""
    shadow = _node_shadow(app, nname, scope, ncfg.to_dict())
    if shadow:
        saved = save_local_node(path, nname, ncfg.to_dict())
        head = f"已寫入 {where}" if saved else f"寫不進 {path}（設定檔格式異常）"
        c.print(Text(f"{head}；{shadow}。這次對話沿用生效的那份，新設定下次啟動才換。", style="yellow"), soft_wrap=True)
        return
    old_lead = pool.lead_node_name()
    old_lead_value = model_setting_value(old_lead, app.agent.scope.model)
    warned = len(pool.warnings)
    pool.add_node(ncfg)
    for warning in pool.warnings[warned:]:
        c.print(Text(warning, style="yellow"), soft_wrap=True)
    if not pool.routing.lead:
        pool.routing.set("lead", nname)
    sync_agent_models(app, "/model add")
    saved = save_local_node(path, nname, pool.configs[nname].to_dict())
    new_lead = pool.lead_node_name()
    new_lead_value = model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope if saved else "session", "model", old_lead_value, new_lead_value, "/model add")
    note = f"（已寫入 {where}）" if saved else "（僅本次對話有效）"
    key_note = ""
    if ncfg.api_key_env:
        key_note = f"，API key 讀自環境變數 {ncfg.api_key_env}" + ("（你給的金鑰存在 ~/.penna/.env）" if stored else "")
    shown = mask_url_password(pool.configs[nname].base_url or str(getattr(pool.models[nname], "base_url", "")))   # 雲端官方端點：設定是空的
    c.print(Text(f"已新增節點 {nname} → {shown} [{ncfg.tier}]{key_note} {note}", style="green"))
    if key_warning:
        c.print(Text(key_warning, style="yellow"), soft_wrap=True)
    await reprobe_node(app, pool.models[nname])

def _forget_node_key(app: App, key_var: str) -> str:
    """The notice after a node is removed: its PENNA_KEY_<NODE> line leaves ~/.penna/.env unless a node that is still
    defined (this session's pool, or any scope's file) names the same variable. Never prints the key."""
    pool = app.agent.services.model_pool
    users = [n for n, c in pool.configs.items() if c.api_key_env == key_var]
    users += [n for n, layers in _all_node_layers(app).items() if n not in pool.configs
              and any(v.get("api_key_env") == key_var for v in layers.values())]
    if users:
        return f"金鑰變數 {key_var} 還有節點 {users[0]} 在用，所以留在 ~/.penna/.env。"
    try:
        removed = remove_user_env_var(key_var)
    except (OSError, UnicodeDecodeError) as e:   # 不是 UTF-8 的 .env 也只是刪不掉，不讓 /model remove 半途當掉
        why = (e.strerror if isinstance(e, OSError) else "") or type(e).__name__
        return f"節點的金鑰還留在 ~/.penna/.env 的 {key_var}，刪不掉（{why}）；請自己編輯那個檔案。"
    return (f"已把金鑰那一行 {key_var} 從 ~/.penna/.env 刪掉。" if removed
            else f"~/.penna/.env 裡本來就沒有 {key_var}。")

def remove_node(app: App, scope: str, args: list[str]) -> Result:
    pool, c = app.agent.services.model_pool, app.console
    if is_remote_app(app) and scope in ("project", "local"):
        c.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
        return Result(error=True)
    if len(args) != 1:
        c.print(Text("請指定要移除的節點名稱", style="yellow"))
        return Result()
    name = args[0]
    if name not in pool.configs:
        c.print(Text(f"找不到節點 {name!r}", style="red"))
        return Result(error=True)
    path = scope_path(app, scope)
    dropped = remove_local_node(path, name)
    elsewhere = _node_still_defined(app, name, scope)
    if elsewhere:
        # 其他範圍還定義著這個節點：它仍然生效，不能從模型池拿掉（下次啟動也還在）
        head = f"已從 {scope}：{path} 移除 {name}" if dropped else f"{scope} 範圍的設定檔裡沒有節點 {name}"
        c.print(Text(f"{head}；但 {elsewhere} 範圍仍有同名節點，它還是生效的，沒有從這次對話拿掉。"
                     f"要連它一起移除請加 --scope {elsewhere}（Penna 不會自己改動那個檔案）", style="yellow"), soft_wrap=True)
        return Result()
    old_lead = pool.lead_node_name()
    old_lead_value = model_setting_value(old_lead, app.agent.scope.model)
    key_var = pool.configs[name].api_key_env
    pool.remove_node(name)
    sync_agent_models(app, "/model remove")
    new_lead = pool.lead_node_name()
    new_lead_value = model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope if dropped else "session", "model", old_lead_value, new_lead_value, "/model remove")
    if key_var and key_var == node_key_env_name(name):
        c.print(Text(_forget_node_key(app, key_var), style="dim"), soft_wrap=True)
    if dropped:
        note = f"（已從 {scope}：{path} 移除）"
    else:
        note = f"（{scope} 範圍的設定檔裡沒有它；它不在其他範圍的設定檔，下次啟動不會出現）"
    c.print(Text(f"已移除節點 {name}{note}", style="green"))
    if not pool.is_configured:
        c.print(Text("目前模型池已無任何節點；輸入 /model 可重新新增節點。", style="dim"))
    return Result()

_ADD_KEYS_HINT = "↑↓ 選擇 · Enter 確認 · Esc 取消"

_OFFICIAL_ENDPOINT = "(官方端點)"

_ASK_ATTEMPTS = 3

def _node_presets() -> tuple[ProviderTemplate, ...]:
    return (
        *PROVIDER_TEMPLATES,
        ProviderTemplate(
            key="custom",
            label="Other OpenAI-compatible URL",
            note="自己輸入位址，例如區網主機或其他 OpenAI 相容服務",
            provider=LOCAL_PROVIDER,
            base_url="",
            model="",
            tier="tier2",
            auth_mode="none",
            api_key_env="",
            default_name="custom",
        ),
    )

_TIER_CHOICES = (("tier1", "主力模型（優先）"), ("tier2", "輕量／輔助溢流模型"))

class _AddCancelled(Exception):
    """引導式 /model add 裡按了 Esc（或輸入已經結束）。"""

async def _ask_step(ask: Callable[..., Awaitable[object]], prompt: str, *args: Any, **kwargs: Any) -> str:
    try:
        answer = await ask(prompt, *args, **kwargs)
    except EOFError as exc:
        raise _AddCancelled from exc
    return str(answer or "").strip()

async def _ask_node_name(app: App, preset: ProviderTemplate) -> str:
    pool, c, layer = app.agent.services.model_pool, app.console, app.input_layer
    if layer is None:
        raise _AddCancelled
    default, n = preset.default_name, 2
    while default in pool.configs:
        default, n = f"{preset.default_name}-{n}", n + 1
    for _ in range(_ASK_ATTEMPTS):
        name = await _ask_step(layer.ask_text, f"輸入節點名稱（Enter 套用預設 {default}，Esc 取消）",
                               default=default) or default
        if not any(ch.isspace() or ch == ":" for ch in name):
            return name
        c.print(Text("節點名稱不能有空白或冒號，請再輸入一次。", style="yellow"))
    raise _AddCancelled

async def _ask_node_url(app: App, preset: ProviderTemplate) -> str:
    """雲端預設是官方端點（回傳空字串，使用者不必知道 - 的寫法）；本機預設是類型的位址；自訂類型一定要輸入位址。"""
    c, layer = app.console, app.input_layer
    if layer is None:
        raise _AddCancelled
    if preset.cloud:
        raw = await _ask_step(layer.ask_text, "服務位址（Enter 使用官方端點；要自訂就輸入位址，Esc 取消）",
                              default=_OFFICIAL_ENDPOINT)
        return "" if raw in ("", "-", _OFFICIAL_ENDPOINT) else raw
    if preset.base_url:
        raw = await _ask_step(layer.ask_text, f"服務位址（Enter 套用預設 {preset.base_url}，Esc 取消）",
                              default=preset.base_url)
        return preset.base_url if raw in ("", "-") else raw
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, "服務位址（OpenAI 相容的端點，例如 http://192.168.1.20:8000/v1；Esc 取消）",
                              default="")
        if raw and raw != "-":
            return raw
        c.print(Text("這個類型一定要填服務位址。", style="yellow"))
    raise _AddCancelled

async def _ask_key_env(app: App, preset: ProviderTemplate) -> str:
    """雲端一定問（預設是慣用的變數）；自訂位址可以留空；本機伺服器不問。只收變數名稱，貼上金鑰會被擋下，也不會顯示。"""
    if not preset.cloud and preset.key != "custom":
        return ""
    c, layer = app.console, app.input_layer
    if layer is None:
        raise _AddCancelled
    if preset.cloud:
        prompt = (f"API key 的環境變數名稱（Enter 套用預設 {preset.api_key_env}，Esc 取消）。"
                  "penna 每次從這個環境變數讀金鑰，不會把金鑰寫進設定檔")
    else:
        prompt = ("API key 的環境變數名稱（服務不需要金鑰就留空，Esc 取消）。"
                  "penna 從這個環境變數讀金鑰，不會把金鑰寫進設定檔")
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, prompt, default=preset.api_key_env)
        if not raw:
            return preset.api_key_env
        if _valid_env_name(raw):
            return raw
        c.print(Text("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身。", style="yellow"))
    raise _AddCancelled

async def _ask_window(app: App) -> int:
    c, layer = app.console, app.input_layer
    if layer is None:
        raise _AddCancelled
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, "上下文視窗 tokens（64000 / 128000 / 256000，留空自動偵測；Esc 取消）",
                              default="")
        if not raw:
            return 0
        tokens = _parse_tokens(raw.replace(",", "").replace("_", ""))
        if tokens is not None:
            return tokens
        c.print(Text("上下文視窗要填 1024 以上的 tokens 數（例如 128000 或 128k）。", style="yellow"))
    raise _AddCancelled

async def guided_model_add(app: App, scope: str) -> None:
    """不帶參數的 /model add：一步步問類型、名稱、位址、模型、層級，雲端再問金鑰的環境變數，最後問上下文視窗。
    預覽之後走和指令列同一條路新增（_register_node）。任何一步按 Esc 都會取消，什麼都不寫。"""
    c, layer = app.console, app.input_layer
    if layer is None:
        c.print(Text("已取消新增模型", style="yellow"))
        return
    pool = app.agent.services.model_pool
    c.print(Text("新增模型節點：每一步按 Enter 套用預設值，按 Esc 取消。", style="dim"))
    presets = _node_presets()
    try:
        key = await _ask_step(layer.ask_choice, f"選擇類型（{_ADD_KEYS_HINT}）",
                              [Choice(p.key, p.label, p.note) for p in presets], default=presets[0].key)
        preset = next((p for p in presets if p.key == key), None)
        if preset is None:
            raise _AddCancelled
        name = await _ask_node_name(app, preset)
        url = await _ask_node_url(app, preset)
        example = f"例如 {preset.example}，" if preset.example else ""
        hint = (f"留空用預設模型 {provider_default(preset.provider, 'default_model')}" if preset.cloud
                else "留空自動偵測")
        model = await _ask_step(layer.ask_text, f"模型名稱（{example}{hint}）", default="")
        tier = await _ask_step(layer.ask_choice, f"層級（{_ADD_KEYS_HINT}）",
                               [Choice(t, t, d) for t, d in _TIER_CHOICES], default="tier1")
        if tier not in {t for t, _ in _TIER_CHOICES}:
            raise _AddCancelled
        key_env = await _ask_key_env(app, preset)
        window = await _ask_window(app)
        shown = mask_url_password(node_base_url(preset.provider, url))
        rows = [
            ("類型", preset.label),
            ("名稱", name + ("（會取代現有的同名節點）" if name in pool.configs else "")),
            ("位址", shown + ("（官方端點）" if preset.cloud and not url else "")),
            ("模型", model or ("供應商的預設模型" if preset.cloud else "自動偵測")),
            ("層級", tier),
            ("API key", f"每次從環境變數 {key_env} 讀取，設定檔只記變數名稱" if key_env else "不需要"),
            ("上下文視窗", f"{window:,} tokens" if window else "自動偵測"),
        ]
        c.print(Text("即將新增的模型節點：", style="bold"))
        for label, value in rows:
            c.print(Text(f"  {label}：{value}"), soft_wrap=True)
        confirm = await _ask_step(layer.ask_choice, f"確認新增？（{_ADD_KEYS_HINT}）",
                                  [Choice("yes", "新增", f"寫入 {scope} 範圍"), Choice("no", "取消", "什麼都不寫")],
                                  default="yes")
        if confirm != "yes":
            raise _AddCancelled
    except _AddCancelled:
        c.print(Text("已取消新增模型", style="yellow"))
        return
    opts: dict[str, Any] = {"provider": preset.provider}
    if key_env:
        opts["api_key_env"] = key_env
    if window:
        opts["context_tokens"] = window
    await register_node(app, scope, ModelNodeConfig(name=name, base_url=url, model=model, tier=tier, **opts))
    c.print(Text("可輸入 /model 在面板中指派主模型或角色路由。", style="dim"))

async def panel_model_add(app: App, scope: str, edit: str = "") -> bool:
    """互動的 /model add：統一開啟 NodeForm（全螢幕與行內 TTY 皆可）。開不了面板就回傳 False，改走逐步提問。
    edit 是既有節點的名稱時，預填該節點設定進入編輯模式。"""
    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None:
        return False
    c, pool = app.console, app.agent.services.model_pool
    targets: dict[str, str] = {s: str(scope_path(app, s)) for s in SCOPES}
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if edit and edit in pool.configs:
        panel = NodeForm(
            draft_from_node(pool.configs[edit]),
            mode="edit",
            original_name=edit,
            existing=set(pool.configs),
            scope=scope,
            targets=targets,
            probe_config=lambda ncfg: _probe_node_config(app, ncfg),
            loop=loop,
        )
    else:
        panel = NodeForm(
            blank_node_draft(),
            mode="add",
            existing=set(pool.configs),
            scope=scope,
            targets=targets,
            probe_config=lambda ncfg: _probe_node_config(app, ncfg),
            loop=loop,
        )
    if not await opener(panel):
        return False
    if panel.result is None:
        c.print(Text("已取消新增模型", style="yellow"))
        return True
    await register_node(app, panel.scope or scope, panel.result)
    c.print(Text("可輸入 /model 在面板中指派主模型或角色路由。", style="dim"))
    return True

def _scope_paths_map(app: App) -> dict[str, Path]:
    return {s: scope_path(app, s) for s in SCOPES}

def _models_snapshot(app: App) -> ModelsSnapshot:
    pool = app.agent.services.model_pool
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    lead_name = pool.lead_node_name()
    nodes = []
    for nname, ncfg in pool.configs.items():
        if nname not in pool.models:
            continue
        m = pool.models[nname]
        slots, slot_source = pool.node_slot_info(nname)
        last_probe = getattr(m, "last_probe", None)
        status = probe_status(last_probe) if last_probe is not None else pool.circuit_label(nname)
        roles = tuple(
            r for r in VALID_ROLES
            if (r == "lead" and lead_name == nname) or (r != "lead" and (pool.routing.get(r) or "") == nname)
        )
        owning = node_owning_scope(nname, workdir, scope_paths=scope_paths) or ""
        nodes.append(ModelNodeRow(
            name=nname,
            provider=ncfg.provider,
            tier=ncfg.tier,
            model=getattr(m, "name", "") or ncfg.model or "",
            url=mask_url_password(getattr(m, "base_url", "") or ncfg.base_url),
            roles=roles,
            status=status,
            slots=slots,
            slot_source=slot_source,
            scope=owning,
            config=ncfg,
        ))
    routes = tuple(
        (r, (lead_name if r == "lead" else (pool.routing.get(r) or "")))
        for r in VALID_ROLES
    )
    return ModelsSnapshot(nodes=tuple(nodes), routes=routes)

async def _probe_node_config(app: App, ncfg: ModelNodeConfig) -> EngineProbe:
    """唯讀探測單一節點設定（絕不先修改 live ModelPool，由呼叫端驗證 generation 後才套用）。"""
    async def _run(fn: Callable[[], Awaitable[object]]) -> EngineProbe:
        probe = await fn()
        if not isinstance(probe, EngineProbe):
            raise TypeError(f"Expected EngineProbe, got {type(probe).__name__}")
        return probe

    pool = app.agent.services.model_pool
    existing_cfg = pool.configs.get(ncfg.name)
    existing_model = pool.models.get(ncfg.name)
    if existing_cfg is not None and config_fingerprint(existing_cfg) == config_fingerprint(ncfg) and existing_model is not None:
        probe_fn = getattr(existing_model, "probe_engine", None)
        if probe_fn is not None:
            return await _run(probe_fn)
    api_key, _ = resolve_api_key(ncfg)
    temp = make_model(
        ncfg.provider,
        base_url=node_base_url(ncfg.provider, ncfg.base_url),
        api_key=api_key,
        timeout_s=ncfg.timeout_s,
        model=ncfg.model,
        temperature=ncfg.temperature,
        max_concurrency=ncfg.max_concurrency,
        engine=ncfg.engine,
    )
    try:
        probe_fn = getattr(temp, "probe_engine", None)
        if probe_fn is not None:
            return await _run(probe_fn)
        refresh = getattr(temp, "refresh_probe", None)
        if refresh is not None:
            return await _run(refresh)
        raise LookupError("這個節點不支援探測")
    finally:
        aclose = getattr(temp, "aclose", None)
        if callable(aclose):
            await aclose()

def _apply_node_probe(app: App, name: str, ncfg: ModelNodeConfig, info: EngineProbe) -> None:
    """Apply a fresh probe result to live ModelPool only if the node config still matches."""
    pool = app.agent.services.model_pool
    cur_cfg = pool.configs.get(name)
    if cur_cfg is None or config_fingerprint(cur_cfg) != config_fingerprint(ncfg):
        return
    model = pool.models.get(name)
    if model is None:
        return
    apply_fn = getattr(model, "apply_probe", None)
    if callable(apply_fn) and isinstance(info, EngineProbe):
        apply_fn(info)
    if getattr(info, "healthy", False):
        pool.breaker(name).success()
    if hasattr(pool, "wire"):
        pool.wire()
    services = getattr(app.agent, "services", None)
    if services is not None and hasattr(services, "sync_concurrency"):
        sync_cfg = app.cfg if hasattr(app.cfg, "max_background_tasks") else getattr(app.agent, "config", app.cfg)
        services.sync_concurrency(
            pool=pool,
            cfg=sync_cfg,
            fg_slots=getattr(getattr(app.agent, "scope", None), "subagent_slots", None),
        )

def _save_model_node_instant(app: App, ncfg: ModelNodeConfig, scope: str, original_name: str = "") -> tuple[bool, str, str]:
    """Validate, atomically persist one node to `scope`, and sync live ModelPool (rollback-safe on disk failure)."""
    if is_remote_app(app) and scope in ("project", "local"):
        return False, REMOTE_PROJECT_SETTINGS_DISABLED_MSG, "red"
    pool = app.agent.services.model_pool
    clean_cfg, key_err, key_warn = _store_node_key(app, ncfg)
    if key_err:
        return False, key_err, "red"
    path = scope_path(app, scope)
    scope_paths = _scope_paths_map(app)
    node_dict = clean_cfg.to_dict()
    shadow = _node_shadow(app, clean_cfg.name, scope, node_dict)

    if original_name and original_name != clean_cfg.name:
        ok, err = rename_node_across_scopes(
            original_name, clean_cfg.name, node_dict, scope, app.agent.scope.workdir, scope_paths=scope_paths,
        )
        if not ok:
            return False, f"儲存節點失敗：{err}", "red"
    else:
        if not save_local_node(path, clean_cfg.name, node_dict):
            return False, f"無法寫入 {scope} 設定檔：{path}", "red"

    if shadow:
        return True, f"已寫入 {scope}；{shadow}（本次對話沿用生效的設定）", "yellow"

    old_lead = pool.lead_node_name()
    old_lead_value = model_setting_value(old_lead, app.agent.scope.model)
    if original_name and original_name != clean_cfg.name:
        repointed = [r for r in VALID_ROLES if pool.routing.get(r) == original_name]
        pool.add_node(clean_cfg)
        for r in repointed:
            pool.routing.set(r, clean_cfg.name)
        if not _node_still_defined(app, original_name, scope):
            pool.remove_node(original_name)
    else:
        pool.add_node(clean_cfg)
        if not pool.routing.lead:
            pool.routing.set("lead", clean_cfg.name)

    sync_agent_models(app, "/settings models")
    new_lead = pool.lead_node_name()
    new_lead_value = model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope, "model", old_lead_value, new_lead_value, "model_panel")
    if key_warn:
        return True, f"已儲存節點 {clean_cfg.name}（{scope}）；{key_warn}", "yellow"
    return True, f"已儲存節點 {clean_cfg.name}（{scope}）", "green"

def _inspect_model_delete(app: App, name: str) -> tuple[str, list[tuple[str, str]]]:
    """Inspect owning scope and all `(scope, role)` routes across all scopes & live pool referencing `name`."""
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    owners = node_owning_scopes(name, workdir, scope_paths=scope_paths)
    owning_scope = owners[-1] if owners else ""
    if len(owners) > 1:
        # Deleting the highest-precedence override reveals a lower-scope node; routes stay valid
        return owning_scope, []
    refs: list[tuple[str, str]] = list(find_node_route_references(name, workdir, scope_paths=scope_paths))
    seen_roles = {role for _, role in refs}
    pool = app.agent.services.model_pool
    for role in VALID_ROLES:
        if (pool.routing.get(role) or "") == name and role not in seen_roles:
            refs.append((owning_scope or "session", role))
    return owning_scope, refs

def _delete_model_node_instant(app: App, name: str) -> tuple[bool, str, str]:
    """Atomically delete `name` from its owning scope, sweep dangling routes across all scopes, and sync ModelPool."""
    pool = app.agent.services.model_pool
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    res = delete_node_across_scopes(name, workdir, scope_paths=scope_paths)
    if not res.ok:
        return False, f"刪除節點 {name} 失敗：{res.error}", "red"

    old_lead = pool.lead_node_name()
    old_lead_value = model_setting_value(old_lead, app.agent.scope.model)
    old_cfg = pool.configs.get(name)
    key_var = old_cfg.api_key_env if old_cfg is not None else ""
    if res.still_defined_in is not None:
        remote = is_remote_app(app)
        fresh_settings = load_settings(
            workdir,
            restrict_project=True if remote else bool(getattr(app.cfg, "restrict_project", False)),
            include_project=not remote,
        )
        if app.cfg is not None:
            rebuilt = ModelPool.from_settings(fresh_settings, app.cfg)
            if name in rebuilt.configs:
                pool.add_node(rebuilt.configs[name])
    else:
        pool.remove_node(name)
    sync_agent_models(app, "/settings models delete")
    new_lead = pool.lead_node_name()
    new_lead_value = model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, res.deleted_from or "session", "model", old_lead_value, new_lead_value, "model_panel")
    if res.still_defined_in is not None:
        return True, f"已從 {res.deleted_from} 移除 {name}（改由 {res.still_defined_in} 範圍的同名節點生效）", "yellow"
    if key_var and key_var == node_key_env_name(name):
        _forget_node_key(app, key_var)

    cleared_text = (
        f"（已清除懸空路由：{'、'.join(f'{sc}:{r}' for sc, r in res.cleared_routes)}）"
        if res.cleared_routes else ""
    )
    where = f"（{res.deleted_from}）" if res.deleted_from else ""
    if not pool.is_configured or not pool.routing.lead:
        return True, f"已刪除節點 {name}{where}{cleared_text}；注意：lead 目前未指派", "yellow"
    return True, f"已刪除節點 {name}{where}{cleared_text}", "green"

CLASSIFIER_FAIL_CLOSED_REMINDER = (
    "提醒：llm_judges_enabled 目前關閉，請至使用者層 Config 分頁開啟後才啟用 auto 模式與 prompt hook"
)

def _set_model_route_instant(app: App, role: str, node_name: str, scope: str) -> tuple[bool, str, str]:
    """Atomically save one Role Route to `scope` and sync live ModelPool (strict ADR 0002 fail-closed)."""
    if is_remote_app(app) and scope in ("project", "local"):
        return False, REMOTE_PROJECT_SETTINGS_DISABLED_MSG, "red"
    if role not in VALID_ROLES:
        return False, f"未知角色 {role!r}", "red"
    pool = app.agent.services.model_pool
    target = (node_name or "").strip()
    if target and target not in pool.models:
        return False, f"找不到節點 {target!r}", "red"
    path = scope_path(app, scope)
    if not save_local_routing(path, role, target):
        return False, f"無法寫入 {scope} 設定檔：{path}", "red"
    if target:
        shadow = route_shadow(app, role, scope, target)
        if shadow:
            return True, f"已寫入 {scope}；{shadow}（本次對話分流未變）", "yellow"

    old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
    old_value = model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
    pool.routing.set(role, target)
    if role in ("lead", "compact"):
        app.agent.discard_sidecar(f"/settings route {role}")
    sync_agent_models(app, f"/settings route {role}")
    setting_key = "model" if role == "lead" else f"model.{role}"
    new_value = model_setting_value(target, pool.models.get(target) if target else None)
    record_setting(app, scope, setting_key, old_value, new_value, "model_panel")

    shown = target or (UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL)
    judges_on = bool(getattr(app.cfg, "llm_judges_enabled", False)
                     or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False))
    if role == "classifier" and target and not judges_on:
        return True, f"已將 classifier 設為 {shown}（{scope}）；{CLASSIFIER_FAIL_CLOSED_REMINDER}", "yellow"
    return True, f"已將 {role} 設為 {shown}（{scope}）", "green"

def build_models_callbacks(app: App) -> ModelsCallbacks:
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return ModelsCallbacks(
        snapshot=lambda: _models_snapshot(app),
        on_save_node=lambda cfg, scope, orig: _save_model_node_instant(app, cfg, scope, orig),
        on_delete_node=lambda name: _delete_model_node_instant(app, name),
        on_set_route=lambda role, node, scope: _set_model_route_instant(app, role, node, scope),
        inspect_delete=lambda name: _inspect_model_delete(app, name),
        probe_node=lambda _name, cfg: _probe_node_config(app, cfg),
        apply_probe=lambda name, cfg, info: _apply_node_probe(app, name, cfg, info),
        probe_config=lambda cfg: _probe_node_config(app, cfg),
        targets={s: str(scope_path(app, s)) for s in SCOPES},
        loop=loop,
        default_scope=MODEL_SCOPE_DEFAULT,
        model_pool=app.agent.services.model_pool,
    )

