from __future__ import annotations

import asyncio
import json

from dataclasses import field, replace
from pathlib import Path
from typing import Any
from rich.text import Text
from ...config.sources import (
    RANK,
    effective_rank,
    resolve,
    describe,
    scoped_value_notice,
)
from ...context.config import (
    CONFIG_SPECS,
    LOCAL_PROVIDER,
    activate_user_env_var,
    mask_api_key,
    mask_url_password,
    node_key_env_name,
    parse_token_count,
    remove_user_env_var,
    set_user_env_var,
    valid_env_name,
)
from ...context.settings import SCOPES, load_settings
from ...cli.render import data_table, safe, section

from .registry import (
    App,
    MODEL_SCOPE_DEFAULT,
    Result,
    _ask,
    _can_prompt,
    _scope_path,
    command,
    record_setting,
)
from .settings_cmd import (
    _apply_and_record,
    _parse_scope,
    effective_sources,
    open_settings,
    refresh_screen,
)


async def _reprobe_node(app: App, model: Any) -> None:
    refresh = getattr(model, "refresh_probe", None)
    if refresh is None:
        return
    info = await refresh()
    fact = model.window
    app.console.print(Text(f"· 上下文視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
    if fact.warning:
        app.console.print(Text(fact.warning, style="yellow"), soft_wrap=True)
    elif not info.healthy:
        app.console.print(Text(f"無法探測 {mask_url_password(model.base_url)}（{info.error or '沒有回應'}）", style="yellow"),
                          soft_wrap=True)

_MODEL_ADD_USAGE = ("用法：/model add <節點名稱> <位址> [模型名稱] [tier1|tier2] "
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

def _parse_model_add(tokens: list[str]) -> tuple[list[str], dict, str]:
    from ...model.dialect import parse_engine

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
            return [], {}, f"不認得的選項 {flag}。\n{_MODEL_ADD_USAGE}"
        if not eq:
            if i >= len(tokens) or tokens[i].startswith("--"):
                return [], {}, f"{flag} 後面要接一個值。\n{_MODEL_ADD_USAGE}"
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
            if seconds <= 0:
                return [], {}, "--timeout 要填大於 0 的秒數（例如 120）。"
            opts[key] = seconds
    if "api_key" in opts and "api_key_env" in opts:
        return [], {}, "--api-key 和 --key-env 只能擇一：金鑰直接給（寫進 ~/.penna/.env），或從你指定的環境變數讀。"
    return positional, opts, ""

def _key_label(ncfg: Any) -> str:
    """節點金鑰的顯示方式：env:變數名稱、遮罩後的字面金鑰（sk-***1234），或 —。絕不顯示原始金鑰。"""
    if ncfg.api_key_env:
        return f"env:{ncfg.api_key_env}"
    return mask_api_key(ncfg.api_key) or "—"

CLASSIFIER_DISABLED_JUDGES_REASON = "auto 模式：llm_judges_enabled 未啟用（請至使用者設定開啟），改回詢問"

CLASSIFIER_UNAVAILABLE_ROUTE_REASON = "auto 模式：未設定或無可用的分類器路由，改回詢問"

def _classifier_timeout(app: App) -> float:
    from ...context.config import Config

    val = getattr(app.cfg, "classifier_timeout", None)
    if val is None:
        val = getattr(getattr(app.agent, "config", None), "classifier_timeout", None)
    return float(val) if val is not None else float(Config.classifier_timeout)

def resolve_classifier_model(pool: Any, cfg: Any, *, rep_cfg: Any = None) -> Any | None:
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
        from ...model.endpoint import endpoint_key
        from ...model.providers import make_model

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

def _model_setting_value(node_name: str, model: Any) -> str:
    name = str(getattr(model, "name", "") or "")
    node = (node_name or "").strip()
    if node and name and node != name:
        return f"{node}:{name}"
    return name or node or ""

def _sync_agent_models(app: App, reason: str = "/model") -> None:
    """同步 agent.scope.model、classifier、sidecar 與 cfg，支援從空池新增第一個節點或刪光全部節點。"""
    from ...model.endpoint import endpoint_key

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
                if clf_model is None:
                    perms.classifier = None
                    perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
                elif perms.classifier is not None:
                    perms.classifier.model = clf_model
                    perms.classifier.timeout = timeout
                    perms.classifier_disabled_reason = ""
                else:
                    from ...model.classifier import PermissionClassifier

                    perms.classifier = PermissionClassifier(clf_model, timeout=timeout, pool=pool)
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

def _print_model_table(app: App) -> None:
    from ...context.config import LOCAL_PROVIDER
    from ...model.pool import VALID_ROLES

    pool, c = app.agent.services.model_pool, app.console
    if not pool.configs:
        c.print(Text("尚未設定任何模型節點。請輸入 /model 開啟管理面板新增節點，或使用 /model add <名稱> <位址> [模型]。",
                     style="yellow"), soft_wrap=True)
        c.print(Text("用法：/model | /model add <名稱> <位址> [模型] [層級] [--provider openai|anthropic|gemini|codex] "
                     "[--key-env 變數 | --api-key 金鑰] [--scope user|project|local]", style="dim"))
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
            mask_url_password(m.base_url),
            *([_key_label(ncfg)] if any_key else []),
            ", ".join(roles) or "—",
            pool.circuit_label(nname),
        ])
    headers = ["節點", *(["供應商"] if any_cloud else []), "引擎", "層級", "模型", "位址", *(["金鑰"] if any_key else []),
               "角色", "狀態"]
    c.print(section(c, "模型節點與角色分流", data_table(headers, rows, align="left")))
    c.print(Text("用法：/model <節點或模型> | /model use <節點或模型> | /model test [節點] | "
                 "/model add（互動模式不帶參數會一步步問）| /model add <名稱> <位址> [模型] [層級] "
                 "[--provider openai|anthropic|gemini|codex] [--key-env 變數 | --api-key 金鑰] [--ctx N] [--engine 名稱] "
                 "[--timeout 秒] | /model remove <節點> | /model route <角色> <節點>（add、remove、route 可加 "
                 "--scope user|project|local，預設 user）", style="dim"))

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

async def _probe_nodes(app: App, names: list[str]) -> Result:
    """/model test（或 probe）：不給名稱就探測全部節點，給了名稱只探測那幾個。"""
    from ..panel import probe_status

    pool, c = app.agent.services.model_pool, app.console
    if not pool.models and not names:
        c.print(Text("尚未設定任何模型節點，沒有可探測的節點。請先輸入 /model 新增節點。", style="yellow"))
        return Result()
    unknown = [n for n in names if n not in pool.models]
    if unknown:
        c.print(Text(f"找不到節點 {unknown[0]!r}；用 /model list 看有哪些節點", style="red"))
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
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return dict(getattr(settings, attr).get(name, {}))

def _all_node_layers(app: App) -> dict[str, dict[str, Any]]:
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return settings.node_layers

def _node_summary(entry: Any) -> str:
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

def _route_shadow(app: App, role: str, scope: str, node: str) -> str:
    layers = _scope_layers(app, "routing_layers", role)
    layers[scope] = node
    return scoped_value_notice(f"models.routing.{role}", layers, scope)

def _store_node_key(app: App, ncfg: Any) -> tuple[Any, str, str]:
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

async def _register_node(app: App, scope: str, ncfg: Any) -> None:
    """指令列與引導式 /model add 共用：金鑰另存 ~/.penna/.env、寫進選定範圍的設定檔、加進模型池、重新綁定用到它的角色、
    印出確認並重新探測。高一層的範圍已經有同名節點時，只寫檔並說明生效的是哪一份，這次對話的模型池不動。"""
    from ...context.settings import save_local_node

    pool, c = app.agent.services.model_pool, app.console
    nname = ncfg.name
    path = _scope_path(app, scope)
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
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    warned = len(pool.warnings)
    pool.add_node(ncfg)
    for warning in pool.warnings[warned:]:
        c.print(Text(warning, style="yellow"), soft_wrap=True)
    if not pool.routing.lead:
        pool.routing.set("lead", nname)
    _sync_agent_models(app, "/model add")
    saved = save_local_node(path, nname, pool.configs[nname].to_dict())
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope if saved else "session", "model", old_lead_value, new_lead_value, "/model add")
    note = f"（已寫入 {where}）" if saved else "（僅本次對話有效）"
    key_note = ""
    if ncfg.api_key_env:
        key_note = f"，API key 讀自環境變數 {ncfg.api_key_env}" + ("（你給的金鑰存在 ~/.penna/.env）" if stored else "")
    shown = mask_url_password(pool.configs[nname].base_url or pool.models[nname].base_url)   # 雲端官方端點：設定是空的
    c.print(Text(f"已新增節點 {nname} → {shown} [{ncfg.tier}]{key_note} {note}", style="green"))
    if key_warning:
        c.print(Text(key_warning, style="yellow"), soft_wrap=True)
    await _reprobe_node(app, pool.models[nname])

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

def _remove_node(app: App, scope: str, args: list[str]) -> Result:
    from ...context.settings import remove_local_node

    pool, c = app.agent.services.model_pool, app.console
    if len(args) != 1:
        c.print(Text("用法：/model remove <節點名稱>（/model list 看有哪些節點）", style="yellow"))
        return Result()
    name = args[0]
    if name not in pool.configs:
        c.print(Text(f"找不到節點 {name!r}；用 /model list 看有哪些節點", style="red"))
        return Result(error=True)
    path = _scope_path(app, scope)
    dropped = remove_local_node(path, name)
    elsewhere = _node_still_defined(app, name, scope)
    if elsewhere:
        # 其他範圍還定義著這個節點：它仍然生效，不能從模型池拿掉（下次啟動也還在）
        head = f"已從 {scope}：{path} 移除 {name}" if dropped else f"{scope} 範圍的設定檔裡沒有節點 {name}"
        c.print(Text(f"{head}；但 {elsewhere} 範圍仍有同名節點，它還是生效的，沒有從這次對話拿掉。"
                     f"要連它一起移除請加 --scope {elsewhere}（Penna 不會自己改動那個檔案）", style="yellow"), soft_wrap=True)
        return Result()
    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    key_var = pool.configs[name].api_key_env
    pool.remove_node(name)
    _sync_agent_models(app, "/model remove")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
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

def _node_presets() -> tuple[Any, ...]:
    from ..model_panel import PROVIDER_TEMPLATES, ProviderTemplate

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

async def _ask_step(ask: Any, prompt: str, *args: Any, **kwargs: Any) -> str:
    try:
        answer = await ask(prompt, *args, **kwargs)
    except EOFError as exc:
        raise _AddCancelled from exc
    return str(answer or "").strip()

async def _ask_node_name(app: App, preset: Any) -> str:
    pool, c, layer = app.agent.services.model_pool, app.console, app.input_layer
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

async def _ask_node_url(app: App, preset: Any) -> str:
    """雲端預設是官方端點（回傳空字串，使用者不必知道 - 的寫法）；本機預設是類型的位址；自訂類型一定要輸入位址。"""
    c, layer = app.console, app.input_layer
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

async def _ask_key_env(app: App, preset: Any) -> str:
    """雲端一定問（預設是慣用的變數）；自訂位址可以留空；本機伺服器不問。只收變數名稱，貼上金鑰會被擋下，也不會顯示。"""
    if not preset.cloud and preset.key != "custom":
        return ""
    c, layer = app.console, app.input_layer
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

async def _guided_model_add(app: App, scope: str) -> None:
    """不帶參數的 /model add：一步步問類型、名稱、位址、模型、層級，雲端再問金鑰的環境變數，最後問上下文視窗。
    預覽之後走和指令列同一條路新增（_register_node）。任何一步按 Esc 都會取消，什麼都不寫。"""
    from ...model.pool import ModelNodeConfig, node_base_url, provider_default
    from ..input_layer import Choice

    c, layer = app.console, app.input_layer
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
    await _register_node(app, scope, ModelNodeConfig(name=name, base_url=url, model=model, tier=tier, **opts))
    c.print(Text(f"要讓主模型改用這個節點：/model use {name}；指定給某個角色：/model route <角色> {name}", style="dim"))

async def _panel_model_add(app: App, scope: str, edit: str = "") -> bool:
    """互動的 /model add：統一開啟 NodeForm（全螢幕與行內 TTY 皆可）。開不了面板就回傳 False，改走逐步提問。
    edit 是既有節點的名稱時，預填該節點設定進入編輯模式。"""
    from ..model_panel import NodeForm, blank_node_draft, draft_from_node

    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None:
        return False
    c, pool = app.console, app.agent.services.model_pool
    targets = {s: str(_scope_path(app, s)) for s in SCOPES}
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
    await _register_node(app, panel.scope or scope, panel.result)
    name = panel.result.name
    c.print(Text(f"要讓主模型改用這個節點：/model use {name}；指定給某個角色：/model route <角色> {name}", style="dim"))
    return True

def _scope_paths_map(app: App) -> dict[str, Path]:
    return {s: _scope_path(app, s) for s in SCOPES}

def _models_snapshot(app: App) -> Any:
    from ...context.settings import node_owning_scope
    from ...model.pool import VALID_ROLES
    from ..panel import ModelNodeRow, ModelsSnapshot, probe_status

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

async def _probe_node_config(app: App, ncfg: Any) -> Any:
    """唯讀探測單一節點設定（絕不先修改 live ModelPool，由呼叫端驗證 generation 後才套用）。"""
    from ...model.pool import node_base_url, resolve_api_key
    from ...model.providers import make_model
    from ..panel import config_fingerprint

    pool = app.agent.services.model_pool
    existing_cfg = pool.configs.get(ncfg.name)
    existing_model = pool.models.get(ncfg.name)
    if existing_cfg is not None and config_fingerprint(existing_cfg) == config_fingerprint(ncfg) and existing_model is not None:
        probe_fn = getattr(existing_model, "probe_engine", None)
        if probe_fn is not None:
            return await probe_fn()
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
            return await probe_fn()
        refresh = getattr(temp, "refresh_probe", None)
        if refresh is not None:
            return await refresh()
        raise LookupError("這個節點不支援探測")
    finally:
        aclose = getattr(temp, "aclose", None)
        if callable(aclose):
            await aclose()

def _apply_node_probe(app: App, name: str, ncfg: Any, info: Any) -> None:
    """Apply a fresh probe result to live ModelPool only if the node config still matches."""
    from ...model.dialect import EngineProbe
    from ..panel import config_fingerprint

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

def _save_model_node_instant(app: App, ncfg: Any, scope: str, original_name: str = "") -> tuple[bool, str, str]:
    """Validate, atomically persist one node to `scope`, and sync live ModelPool (rollback-safe on disk failure)."""
    from ...context.settings import rename_node_across_scopes, save_local_node
    from ...model.pool import VALID_ROLES

    pool = app.agent.services.model_pool
    clean_cfg, key_err, key_warn = _store_node_key(app, ncfg)
    if key_err:
        return False, key_err, "red"
    path = _scope_path(app, scope)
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
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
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

    _sync_agent_models(app, "/settings models")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope, "model", old_lead_value, new_lead_value, "model_panel")
    if key_warn:
        return True, f"已儲存節點 {clean_cfg.name}（{scope}）；{key_warn}", "yellow"
    return True, f"已儲存節點 {clean_cfg.name}（{scope}）", "green"

def _inspect_model_delete(app: App, name: str) -> tuple[str, list[tuple[str, str]]]:
    """Inspect owning scope and all `(scope, role)` routes across all scopes & live pool referencing `name`."""
    from ...context.settings import find_node_route_references, node_owning_scopes
    from ...model.pool import VALID_ROLES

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
    from ...context.settings import delete_node_across_scopes
    from ...model.pool import ModelPool

    pool = app.agent.services.model_pool
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    res = delete_node_across_scopes(name, workdir, scope_paths=scope_paths)
    if not res.ok:
        return False, f"刪除節點 {name} 失敗：{res.error}", "red"

    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    if res.still_defined_in is not None:
        fresh_settings = load_settings(workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
        if app.cfg is not None:
            rebuilt = ModelPool.from_settings(fresh_settings, app.cfg)
            if name in rebuilt.configs:
                pool.add_node(rebuilt.configs[name])
        _sync_agent_models(app, "/settings models delete")
        new_lead = pool.lead_node_name()
        new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
        if new_lead_value != old_lead_value:
            record_setting(app, res.deleted_from or "session", "model", old_lead_value, new_lead_value, "model_panel")
        return True, f"已從 {res.deleted_from} 移除 {name}（改由 {res.still_defined_in} 範圍的同名節點生效）", "yellow"

    old_cfg = pool.configs.get(name)
    key_var = old_cfg.api_key_env if old_cfg is not None else ""
    pool.remove_node(name)
    _sync_agent_models(app, "/settings models delete")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, res.deleted_from or "session", "model", old_lead_value, new_lead_value, "model_panel")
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
    """Atomically save one Role Route to `scope` and sync live ModelPool (strict ADR 0005 fail-closed)."""
    from ...context.settings import save_local_routing
    from ...model.pool import VALID_ROLES
    from ..panel import AUTO_ROUTE_LABEL, UNASSIGNED

    if role not in VALID_ROLES:
        return False, f"未知角色 {role!r}", "red"
    pool = app.agent.services.model_pool
    target = (node_name or "").strip()
    if target and target not in pool.models:
        return False, f"找不到節點 {target!r}", "red"
    path = _scope_path(app, scope)
    if not save_local_routing(path, role, target):
        return False, f"無法寫入 {scope} 設定檔：{path}", "red"
    if target:
        shadow = _route_shadow(app, role, scope, target)
        if shadow:
            return True, f"已寫入 {scope}；{shadow}（本次對話分流未變）", "yellow"

    old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
    old_value = _model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
    pool.routing.set(role, target)
    if role in ("lead", "compact"):
        app.agent.discard_sidecar(f"/settings route {role}")
    _sync_agent_models(app, f"/settings route {role}")
    setting_key = "model" if role == "lead" else f"model.{role}"
    new_value = _model_setting_value(target, pool.models.get(target) if target else None)
    record_setting(app, scope, setting_key, old_value, new_value, "model_panel")

    shown = target or (UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL)
    judges_on = bool(getattr(app.cfg, "llm_judges_enabled", False)
                     or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False))
    if role == "classifier" and target and not judges_on:
        return True, f"已將 classifier 設為 {shown}（{scope}）；{CLASSIFIER_FAIL_CLOSED_REMINDER}", "yellow"
    return True, f"已將 {role} 設為 {shown}（{scope}）", "green"

def _build_models_callbacks(app: App) -> Any:
    from ..panel import ModelsCallbacks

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
        targets={s: str(_scope_path(app, s)) for s in SCOPES},
        loop=loop,
        default_scope=MODEL_SCOPE_DEFAULT,
        model_pool=app.agent.services.model_pool,
    )

@command("/model", "[名稱]", "顯示或切換模型", "config")
async def cmd_model(app: App, args: str) -> Result | None:
    from ...context.config import LOCAL_PROVIDER
    from ...model.pool import ModelNodeConfig, VALID_ROLES, parse_tier_hint
    from ...context.settings import save_local_routing

    raw = args.strip()
    pool = app.agent.services.model_pool
    c = app.console
    parts = raw.split()
    sub = parts[0].lower() if parts else ""
    scope = MODEL_SCOPE_DEFAULT
    if sub in ("add", "remove", "route"):           # Q7：寫檔的子指令可選範圍；use 只換這次對話，什麼都不寫
        try:
            words, scope = _parse_scope(" ".join(parts[1:]), MODEL_SCOPE_DEFAULT)
        except ValueError as e:
            c.print(Text(str(e), style="red"))
            return Result(error=True)
        parts = [parts[0], *words]

    if sub == "" and _can_prompt(app) and await open_settings(app, "Models"):
        return Result()
    if sub in ("", "list"):
        _print_model_table(app)
        return Result()

    if sub in ("probe", "test"):
        return await _probe_nodes(app, parts[1:])

    if sub == "add":
        if len(parts) == 1:
            if _can_prompt(app):
                if not await _panel_model_add(app, scope):
                    await _guided_model_add(app, scope)
            else:
                c.print(Text(_MODEL_ADD_USAGE, style="yellow"))
            return Result()
        positional, opts, bad = _parse_model_add(parts[1:])
        if bad:
            c.print(Text(bad, style="yellow"))
            return Result()
        if len(positional) < 2 or len(positional) > 4:
            c.print(Text(_MODEL_ADD_USAGE, style="yellow"))
            return Result()
        nname, nurl = positional[0], positional[1]
        if nurl == "-":
            if opts.get("provider", LOCAL_PROVIDER) == LOCAL_PROVIDER:
                c.print(Text("位址寫 - 只適用雲端 provider（--provider anthropic、gemini 或 codex）。", style="yellow"))
                return Result()
            nurl = ""
        nmodel = positional[2] if len(positional) >= 3 else ""
        if len(positional) >= 4:
            parsed_tier = parse_tier_hint(positional[3])
            if parsed_tier is None:
                c.print(Text(f"未知層級 {positional[3]!r}；可用 tier1、tier2（相容 primary、fast、low）", style="yellow"))
                return Result()
            ntier = parsed_tier
        else:
            ntier = "tier1"
        await _register_node(app, scope, ModelNodeConfig(name=nname, base_url=nurl, model=nmodel, tier=ntier, **opts))
        return Result()

    if sub == "remove":
        return _remove_node(app, scope, parts[1:])

    if sub == "use":
        if len(parts) < 2:
            c.print(Text("用法：/model use <節點或模型>（例如 /model use ollama；/model list 看有哪些節點）", style="yellow"))
            return Result()
        raw = raw.split(None, 1)[1].strip()

    if sub == "route":
        if len(parts) != 3 or parts[1] not in VALID_ROLES:
            c.print(Text(f"用法：/model route <{'|'.join(VALID_ROLES)}> <節點名稱>", style="yellow"))
            return Result()
        if not pool.models:
            c.print(Text("尚未設定任何模型節點；先用 /model 或 /model add 新增", style="red"))
            return Result(error=True)
        role, target = parts[1], parts[2]
        if target not in pool.models:
            c.print(Text(f"找不到節點 {target!r}；先用 /model add 新增", style="red"))
            return Result()
        path = _scope_path(app, scope)
        if shadow := _route_shadow(app, role, scope, target):
            saved = save_local_routing(path, role, target)
            head = f"已寫入 {scope}：{path}" if saved else f"寫不進 {path}（設定檔格式異常）"
            c.print(Text(f"{head}；{shadow}。這次對話的分流沒有改，新設定下次啟動才換。", style="yellow"), soft_wrap=True)
            return Result()
        old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
        old_value = _model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
        node_name, new_model = pool.switch_role(role, target)
        if role in ("lead", "compact"):   # 背景摘要用的是這兩個角色的模型
            app.agent.discard_sidecar(f"/model route {role}")
        _sync_agent_models(app, f"/model route {role}")
        saved = save_local_routing(path, role, node_name)
        setting_key = "model" if role == "lead" else f"model.{role}"
        record_setting(
            app,
            scope if saved else "session",
            setting_key,
            old_value,
            _model_setting_value(node_name, new_model),
            "/model route",
        )
        note = f"（已寫入 {scope}：{path}）" if saved else "（僅本次對話有效）"
        c.print(Text(f"已將角色 {role} 分流至節點 {node_name}（{new_model.name or mask_url_password(new_model.base_url)}）{note}",
                     style="green"))
        if role == "classifier" and not bool(getattr(app.cfg, "llm_judges_enabled", False)):
            c.print(Text(CLASSIFIER_FAIL_CLOSED_REMINDER, style="yellow"), soft_wrap=True)
        await _reprobe_node(app, new_model)
        return Result()

    if not pool.is_configured:
        c.print(Text("尚未設定任何模型節點；請先用 /model 或 /model add 新增節點。", style="yellow"))
        return Result(error=True)

    if raw not in pool.models:
        prefix, sep, rest = raw.partition(":")
        target_node = prefix if sep and prefix in pool.models and rest.strip() else pool.role_node_name("lead")
        wanted = rest.strip() if target_node == prefix and sep else raw
        target = pool.models.get(target_node)
        if hasattr(target, "check_model"):           # 雲端：和 Claude Code 一樣先認別名、先確認模型存在再換
            wanted = target.full_name(wanted)
            refused = await target.check_model(wanted)
            if refused:
                cur_name = getattr(app.agent.scope.model, "name", "") or "(未設定)"
                c.print(Text(f"沒有切換：找不到模型 {wanted}（{refused}）；仍使用 {cur_name}",
                             style="red"), soft_wrap=True)
                return Result(error=True)
            raw = f"{target_node}:{wanted}" if target_node == prefix and sep else wanted
    known = set(pool.configs)
    from ...model.pool import NoModelConfiguredError

    old_node = pool.role_node_name("lead")
    old_value = _model_setting_value(old_node, app.agent.scope.model)
    try:
        node_name, new_model = pool.switch_role("lead", raw)
    except NoModelConfiguredError as e:
        c.print(Text(str(e), style="yellow"))
        return Result(error=True)
    app.agent.discard_sidecar("/model")   # 換了模型：背景摘要的快取前綴與模型都不同了
    app.agent.scope.model = new_model
    classifier = getattr(app.agent.services.permissions, "classifier", None)
    if classifier is not None and getattr(app.cfg, "classifier_model", "") == "" and not pool.routing.classifier:
        classifier.model = pool.for_role("classifier")
    record_setting(app, "session", "model", old_value, _model_setting_value(node_name, new_model), "/model")
    # 狀態全部改完才等網路：Esc 落在這裡時，lead 與分類器已經一致，只少了確認訊息
    resolve = getattr(new_model, "resolve_name", None)
    name = await resolve() if resolve else new_model.name
    c.print(f"已切換模型：{name}（節點 {node_name}）")
    if node_name not in known:
        c.print(Text(f"其他角色仍使用原節點的模型，沒有被改到（lead 改用複製出來的節點 {node_name}）。", style="dim"))
    await _reprobe_node(app, new_model)
    return Result()

@command("/effort", "[程度]", "檢視或切換模型推論程度（若目前 provider 支援）", "config")
async def cmd_effort(app: App, args: str) -> Result | None:
    from ..views import model_effort_levels

    c = app.console
    model = app.agent.scope.model
    levels = model_effort_levels(model)
    if not levels:
        name = getattr(model, "name", "") or "目前模型"
        c.print(Text(f"目前的 provider／模型（{name}）不支援調整推論程度。", style="yellow"))
        return Result()
    current = getattr(app.cfg, "effort", None)
    want = args.strip().lower()
    if not want:
        if _can_prompt(app):
            from ..input_layer import Choice

            choices = [Choice("default", "default", "回復 provider 預設", value="default")]
            choices.extend(Choice(lv, lv, value=lv) for lv in levels)
            default_choice = current if current in levels else "default"
            want = (await _ask(app.input_layer.ask_choice, "選擇模型推論程度：", choices,
                               default=default_choice)).lower()
            if not want:
                return Result()
        else:
            shown = current or "預設"
            c.print(f"目前推論程度：{shown}")
            c.print(Text(f"支援的程度：{', '.join(levels)}（或 default 回復預設）", style="dim"))
            return Result()
    if want in ("default", "auto", "reset"):
        _apply_and_record(app, "effort", None, "local", "/effort")
        c.print(Text("推論程度已回復為預設（由模型／provider 自行決定）。", style="green"))
        return Result()
    if want in levels:
        _apply_and_record(app, "effort", want, "local", "/effort")
        c.print(Text(f"推論程度已切換為 {want}", style="green"))
        return Result()
    c.print(Text(f"不支援的推論程度 {want!r}；目前模型支援：{', '.join(levels)}（或 default 回復預設）", style="red"))
    return Result(error=True)

@command("/language", "[語言]", "顯示或切換回覆語言（留空 = 關閉）", "config")
async def cmd_language(app: App, args: str) -> Result | None:
    raw = args.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        # /language '' 或 /language "" 是關閉；引號包住的值去掉引號
        app.agent.reconfigure(language=raw[1:-1].strip())
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效）")
        return Result()
    if not raw:
        if _can_prompt(app):
            from ..input_layer import Choice

            choices = [
                Choice("1", "繁體中文", value="繁體中文"),
                Choice("2", "English", value="English"),
                Choice("3", "日本語", value="日本語"),
                Choice("4", "關閉（用模型預設）", value=""),
                Choice("5", "自訂", "自行輸入語言", value="__custom__"),
            ]
            try:
                picked = (await app.input_layer.ask_choice("選擇回覆語言：", choices,
                                                           allow_free_text=True)).strip()
            except EOFError:
                return Result()
            if picked == "__custom__":
                try:
                    picked = (await app.input_layer.ask_text("輸入語言（留空＝關閉）：",
                                                             default=app.agent.config.language)).strip()
                except EOFError:
                    return Result()
            app.agent.reconfigure(language=picked)
            app.console.print(
                f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效；/language '' 關閉）"
            )
            return Result()
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}")
        return Result()
    app.agent.reconfigure(language=raw)
    app.console.print(f"回覆語言：{app.agent.config.language}（下一輪起生效；/language '' 關閉）")
