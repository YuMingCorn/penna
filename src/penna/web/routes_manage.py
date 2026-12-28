"""Management HTTP routes for models, settings, memory store, plugins, rewind, and subagents."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from penna.config.defaults import CONSTANTS, GROUPS, constant, set_constant_overrides
from penna.config.primitives import PROVIDER_NAMES, mask_url_password, penna_home
from penna.config.specs import CONFIG_GROUPS, CONFIG_SPECS, SAMPLING_SPECS
from penna.context.config import (
    activate_user_env_var,
    node_key_env_name,
    set_user_env_var,
)
from penna.context.memory.extract import consolidate_project_store
from penna.context.memory.store import (
    INDEX_NAME,
    FileMemoryStore,
    MemoryConflictError,
    MemoryFormatError,
    MemorySafetyError,
    PathTraversalError,
    delete_memory,
    file_sha256,
    index_diagnostics,
    iter_topic_files,
    memory_age_label,
    memory_modified_date,
    rehash_store,
    resolve_stores,
    verify_memory_hashes,
    write_memory_checked,
    write_memory_index_checked,
)
from penna.context.plugins import (
    NEW_SESSION_NOTICE,
    PluginInstallError,
    PluginUpdateOutcome,
    async_add_marketplace,
    async_install_plugin_pack,
    async_refresh_marketplaces,
    async_update_all_plugins,
    async_update_plugin,
    default_plugins_dir,
    discover_plugins,
    list_marketplaces,
    remove_marketplace,
    remove_plugin_pack,
    set_plugin_enabled,
    set_plugin_exec_approved,
)
from penna.context.session_controller import SessionControllerError
from penna.context.settings import (
    Scope,
    delete_node_across_scopes,
    load_settings,
    node_owning_scope,
    rename_node_across_scopes,
    reset_constant,
    reset_setting,
    save_constant,
    save_local_node,
    save_local_routing,
    save_setting,
    settings_path_for_scope,
)
from penna.model.pool import VALID_ROLES, ModelNodeConfig, ModelPool
from penna.utils import events as ev
from penna.web.manager import SessionManager
from penna.web.projection import is_display_subagent_row, serialize_agent_row
from penna.web.routes_core import read_json_body
from penna.web.turns import broadcast_runtime_event


def _as_scope(raw: object, default: Scope = "user") -> Scope:
    text = str(raw or default).strip().lower()
    if text == "user":
        return "user"
    if text == "project":
        return "project"
    if text == "local":
        return "local"
    raise ValueError(f"Unsupported settings scope: {raw!r}")


def _resolve_workdir(manager: SessionManager, project_id: str | None) -> Path | None:
    if project_id:
        entry = manager.registry.get(project_id)
        if entry is None:
            raise KeyError(f"Unknown project: {project_id}")
        return Path(entry.path)
    return manager.default_workdir()


def _require_project_workdir(manager: SessionManager, project_id: str) -> Path:
    entry = manager.registry.get(project_id)
    if entry is None:
        raise KeyError(f"Unknown project: {project_id}")
    return Path(entry.path)


def _user_scope_args() -> tuple[Path, Path, dict[str, Path]]:
    user_dir = penna_home()
    user_path = user_dir / "settings.json"
    return user_dir, user_path, {"user": user_path}


def _reject_non_user_scope_without_project(scope: Scope, workdir: Path | None) -> JSONResponse | None:
    if workdir is None and scope != "user":
        return JSONResponse(
            {"error": "No active project selected; only 'user' scope is available."},
            status_code=400,
        )
    return None


def _serialize_probe(probe: object | None) -> dict[str, object] | None:
    if probe is None:
        return None
    return {
        "healthy": bool(getattr(probe, "healthy", False)),
        "engine": str(getattr(probe, "engine", "") or ""),
        "model": str(getattr(probe, "model", "") or ""),
        "contextTokens": int(getattr(probe, "context_tokens", 0) or 0),
        "slots": getattr(probe, "slots", None),
        "latencyMs": round(float(getattr(probe, "latency_ms", 0.0) or 0.0), 1),
        "error": str(getattr(probe, "error", "") or ""),
    }


def _serialize_node(
    pool: ModelPool,
    name: str,
    cfg: ModelNodeConfig,
    workdir: Path | None,
) -> dict[str, object]:
    slots, slot_source = pool.node_slot_info(name)
    model_obj = pool.models.get(name)
    last_probe = getattr(model_obj, "last_probe", None) if model_obj is not None else None
    if workdir is not None:
        owner = node_owning_scope(name, workdir)
    else:
        user_dir, _, scope_paths = _user_scope_args()
        owner = node_owning_scope(name, user_dir, scope_paths=scope_paths)
    return {
        "name": name,
        "provider": cfg.provider,
        "baseUrl": mask_url_password(cfg.base_url),
        "rawBaseUrl": cfg.base_url,
        "model": cfg.model,
        "apiKeyEnv": cfg.api_key_env,
        "hasApiKey": bool(cfg.api_key and cfg.api_key != "local") or bool(cfg.api_key_env),
        "engine": cfg.engine,
        "tier": cfg.tier,
        "contextTokens": cfg.context_tokens,
        "maxConcurrency": cfg.max_concurrency,
        "timeoutS": cfg.timeout_s,
        "temperature": cfg.temperature,
        "scope": owner or "user",
        "slots": slots,
        "slotSource": slot_source,
        "circuit": pool.circuit_label(name),
        "usable": pool.is_node_usable(name),
        "lastProbe": _serialize_probe(last_probe),
    }


_PRESERVED_DECODING_KEYS: tuple[tuple[str, str], ...] = (
    ("top_p", "topP"),
    ("top_k", "topK"),
    ("min_p", "minP"),
    ("presence_penalty", "presencePenalty"),
    ("repetition_penalty", "repetitionPenalty"),
    ("max_tokens", "maxTokens"),
    ("seed", "seed"),
    ("extra_body", "extraBody"),
    ("effort", "effort"),
)


def _parse_strict_int(key: str, raw: object, *, min_value: int) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be an integer >= {min_value}.")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"{key} must be an integer >= {min_value}.")
        val = int(raw)
    else:
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer >= {min_value}.") from exc
    if val < min_value:
        raise ValueError(f"{key} must be >= {min_value}.")
    return val


def _parse_strict_positive_float(key: str, raw: object) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{key} must be a finite number > 0.")
    try:
        val = float(raw) if isinstance(raw, (int, float)) else float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a finite number > 0.") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{key} must be a finite number > 0.")
    return val


def _load_existing_node_dict(path: Path, node_name: str) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    models = parsed.get("models")
    nodes = models.get("nodes") if isinstance(models, dict) else None
    entry = nodes.get(node_name) if isinstance(nodes, dict) else None
    return entry if isinstance(entry, dict) else None


def _build_node_dict(
    body: dict[str, object],
    name: str,
    *,
    existing: dict[str, object] | None = None,
) -> dict[str, object]:
    provider = str(body.get("provider") or "openai").strip().lower()
    if provider == "local":
        provider = "openai"
    if provider not in PROVIDER_NAMES:
        raise ValueError(f"Unsupported provider {provider!r}; valid: {', '.join(PROVIDER_NAMES)}")
    base_url = str(body.get("baseUrl") or "").strip()
    model_name = str(body.get("model") or "").strip()
    if provider == "openai" and not base_url:
        raise ValueError("baseUrl is required for openai-compatible model nodes.")
    node: dict[str, object] = {"provider": provider}
    if base_url:
        node["base_url"] = base_url
    if model_name:
        node["model"] = model_name
    engine = str(body.get("engine") or "").strip()
    if engine:
        node["engine"] = engine
    tier = str(body.get("tier") or "").strip()
    if tier:
        node["tier"] = tier
    for src_key, dst_key, min_val in (
        ("contextTokens", "context_tokens", 1024),
        ("maxConcurrency", "max_concurrency", 1),
    ):
        raw_num = body.get(src_key)
        if raw_num is not None and raw_num != "":
            node[dst_key] = _parse_strict_int(src_key, raw_num, min_value=min_val)
    raw_timeout = body.get("timeoutS")
    if raw_timeout is not None and raw_timeout != "":
        node["timeout_s"] = _parse_strict_positive_float("timeoutS", raw_timeout)
    raw_temp = body.get("temperature")
    if raw_temp is not None and raw_temp != "":
        coerced_temp = SAMPLING_SPECS["temperature"].coerce(raw_temp)
        if isinstance(coerced_temp, (int, float)) and not isinstance(coerced_temp, bool):
            node["temperature"] = float(coerced_temp)
    for snake_key, camel_key in _PRESERVED_DECODING_KEYS:
        present = snake_key in body or camel_key in body
        if present:
            raw_val = body[snake_key] if snake_key in body else body[camel_key]
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                continue
            coerced = SAMPLING_SPECS[snake_key].coerce(raw_val)
            if coerced is not None:
                node[snake_key] = coerced
        elif existing is not None and snake_key in existing:
            node[snake_key] = existing[snake_key]
    api_key_literal = str(body.get("apiKey") or "").strip()
    api_key_env = str(body.get("apiKeyEnv") or "").strip()
    if api_key_literal:
        env_name = api_key_env or node_key_env_name(name)
        set_user_env_var(env_name, api_key_literal)
        activate_user_env_var(env_name, api_key_literal)
        node["api_key_env"] = env_name
    elif api_key_env:
        node["api_key_env"] = api_key_env
    return node


def _project_memory_store(workdir: Path) -> FileMemoryStore:
    settings = load_settings(workdir)
    stores = resolve_stores(workdir, trusted_dir=settings.auto_memory_directory)
    return stores[0]


def _build_settings_view_sync(manager: SessionManager, workdir: Path | None) -> dict[str, object]:
    settings = (
        load_settings(workdir)
        if workdir is not None
        else load_settings(penna_home(), include_project=False)
    )
    set_constant_overrides(settings.constants)
    pool = manager.get_shared_pool(workdir)

    config_items: list[dict[str, object]] = []
    for key, spec in CONFIG_SPECS.items():
        if spec.group == "model":
            continue
        val = settings.saved_value(key)
        config_items.append(
            {
                "key": key,
                "kind": spec.kind,
                "group": spec.group,
                "description": spec.description,
                "choices": list(spec.choices),
                "minValue": spec.min_value,
                "maxValue": spec.max_value,
                "secret": spec.secret,
                "optional": spec.optional,
                "restartBound": spec.restart_bound,
                "value": None if spec.secret else val,
                "displayValue": spec.format(val),
                "scope": settings.config_scopes.get(key, "default"),
            }
        )

    constant_items: list[dict[str, object]] = []
    for name, cspec in CONSTANTS.items():
        cur = constant(name)
        constant_items.append(
            {
                "name": name,
                "kind": "int" if cspec.kind is int else "float",
                "group": cspec.group,
                "description": cspec.description,
                "default": cspec.default,
                "minimum": cspec.minimum,
                "maximum": cspec.maximum,
                "value": cur,
                "scope": settings.constant_scopes.get(name, "default"),
                "restartBound": cspec.restart_bound,
            }
        )

    nodes_payload = [_serialize_node(pool, n, cfg, workdir) for n, cfg in pool.nodes.items()]
    routing_payload = {
        role: {
            "assigned": pool.routing.get(role) or "",
            "effective": pool.role_node_name(role),
        }
        for role in VALID_ROLES
    }
    return {
        "workdir": str(workdir) if workdir is not None else "",
        "providers": list(PROVIDER_NAMES),
        "roles": list(VALID_ROLES),
        "configGroups": [{"id": g.id, "title": g.title, "description": g.description} for g in CONFIG_GROUPS],
        "constantGroups": [{"id": k, "title": v} for k, v in GROUPS.items()],
        "config": config_items,
        "constants": constant_items,
        "nodes": nodes_payload,
        "routing": routing_payload,
        "fallbackOrder": list(pool.fallback_order),
        "errors": list(settings.errors),
        "warnings": list(pool.warnings),
    }


def _list_memory_sync(workdir: Path) -> dict[str, object]:
    store = _project_memory_store(workdir)
    headers = store.headers()
    integrity = verify_memory_hashes(store)
    line_count, byte_count, broken_links, orphans = index_diagnostics(store)
    index_path = store.root / INDEX_NAME
    index_content = index_path.read_text(encoding="utf-8-sig", errors="replace") if index_path.is_file() else ""
    index_sha = file_sha256(index_path) if index_path.is_file() else ""
    topics = [
        {
            "rel": h.rel,
            "name": h.name,
            "type": h.type,
            "description": h.description,
            "modified": memory_modified_date(h),
            "age": memory_age_label(memory_modified_date(h)),
            "mtime": h.mtime,
        }
        for h in headers
    ]
    # Ensure topic files without frontmatter headers are still visible
    known = {t["rel"] for t in topics}
    for rel, path in iter_topic_files(store):
        if rel not in known:
            st = path.stat()
            topics.append(
                {
                    "rel": rel,
                    "name": path.stem,
                    "type": "project",
                    "description": "",
                    "modified": "",
                    "age": "",
                    "mtime": st.st_mtime,
                }
            )
    return {
        "root": str(store.root),
        "source": store.source,
        "index": {
            "content": index_content,
            "sha256": index_sha,
            "lineCount": line_count,
            "byteCount": byte_count,
            "brokenLinks": broken_links,
            "orphans": orphans,
        },
        "integrity": {
            "modified": list(integrity.modified),
            "untracked": list(integrity.untracked),
            "missing": list(integrity.missing),
        },
        "topics": topics,
    }


def _serialize_update_outcome(outcome: PluginUpdateOutcome) -> dict[str, object]:
    return {
        "prefix": outcome.prefix,
        "status": outcome.status,
        "message": outcome.message,
        "previousVersion": outcome.previous_version,
        "newVersion": outcome.new_version,
        "source": outcome.source,
        "hooksChanged": outcome.hooks_changed,
        "mcpChanged": outcome.mcp_changed,
        "execApprovalRevoked": outcome.exec_approval_revoked,
        "requiresNewSession": outcome.requires_new_session,
    }


def _list_plugins_sync(workdir: Path) -> dict[str, object]:
    settings = load_settings(workdir)
    discovered = discover_plugins(
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        workdir=workdir,
        trusted=True,
        approved_plugin_exec=settings.approved_plugin_exec,
    )
    mkts = list_marketplaces()
    return {
        "pluginsDir": str(default_plugins_dir()),
        "packs": [
            {
                "prefix": p.prefix,
                "name": p.name or p.prefix,
                "version": p.version,
                "description": p.description,
                "root": str(p.root),
                "source": p.source,
                "scope": p.scope,
                "enabled": p.enabled,
                "removable": p.removable,
                "hasHooks": p.has_hooks,
                "hasMcp": p.has_mcp,
                "hooksApproved": p.hooks_approved,
                "mcpApproved": p.mcp_approved,
                "skills": [{"qualifiedName": s.qualified_name, "description": s.description, "kind": s.asset_kind} for s in p.skills],
                "agents": [{"qualifiedName": a.qualified_name, "description": a.description} for a in p.agents],
                "notices": [{"code": n.code, "severity": n.severity, "message": n.message} for n in p.notices],
            }
            for p in discovered.packs
        ],
        "notices": [{"code": n.code, "severity": n.severity, "pack": n.pack, "message": n.message} for n in discovered.notices],
        "marketplaces": [
            {
                "name": m.name,
                "source": m.source,
                "error": m.error,
                "entries": [
                    {"name": e.name, "marketplace": e.marketplace, "version": e.version, "description": e.description}
                    for e in m.entries
                ],
            }
            for m in mkts
        ],
    }


def build_manage_routes(manager: SessionManager) -> list[Route]:
    """Build management, models, settings, memory, plugins, rewind, and subagents routes."""

    async def get_settings_view(request: Request) -> JSONResponse:
        project_id = request.query_params.get("projectId") or None
        try:
            workdir = _resolve_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_build_settings_view_sync, manager, workdir)
        return JSONResponse(payload)

    async def put_config_setting(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            key = str(body.get("key") or "").strip()
            scope = _as_scope(body.get("scope"), default="user")
            project_id = str(body.get("projectId") or "").strip() or None
            workdir = _resolve_workdir(manager, project_id)
            if not key or key not in CONFIG_SPECS:
                return JSONResponse({"error": f"Unknown config key: {key!r}"}, status_code=400)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            if workdir is not None:
                ok = save_setting(key, body.get("value"), scope=scope, workdir=workdir)
            else:
                user_dir, user_path, _ = _user_scope_args()
                ok = save_setting(key, body.get("value"), scope="user", workdir=user_dir, path=user_path)
            if not ok:
                return JSONResponse({"error": f"Failed to persist setting {key!r}."}, status_code=500)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await manager.reload_shared_pool(workdir)
        if key.lower() in {"skillpaths", "skill_paths", "pluginpaths", "plugin_paths", "disabledplugins", "disabled_plugins", "approvedpluginexec", "approved_plugin_exec"}:
            await asyncio.to_thread(manager.refresh_and_broadcast_skills, project_id, force=True)
        return JSONResponse({"ok": True, "key": key, "scope": scope})

    async def delete_config_setting(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        scope_raw = request.query_params.get("scope", "user")
        project_id = request.query_params.get("projectId") or None
        try:
            scope = _as_scope(scope_raw, default="user")
            workdir = _resolve_workdir(manager, project_id)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            if workdir is not None:
                changed = reset_setting(key, scope=scope, workdir=workdir)
            else:
                user_dir, _, _ = _user_scope_args()
                changed = reset_setting(key, scope="user", workdir=user_dir)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await manager.reload_shared_pool(workdir)
        if key.lower() in {"skillpaths", "skill_paths", "pluginpaths", "plugin_paths", "disabledplugins", "disabled_plugins", "approvedpluginexec", "approved_plugin_exec"}:
            await asyncio.to_thread(manager.refresh_and_broadcast_skills, project_id, force=True)
        return JSONResponse({"ok": True, "changed": changed, "key": key, "scope": scope})

    async def put_constant_setting(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            body = await read_json_body(request)
            scope = _as_scope(body.get("scope"), default="user")
            project_id = str(body.get("projectId") or "").strip() or None
            workdir = _resolve_workdir(manager, project_id)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            if workdir is not None:
                ok = save_constant(name, body.get("value"), scope=scope, workdir=workdir)
                if not ok:
                    return JSONResponse({"error": f"Failed to persist constant {name!r}."}, status_code=500)
                settings = load_settings(workdir)
            else:
                user_dir, user_path, _ = _user_scope_args()
                ok = save_constant(name, body.get("value"), scope="user", workdir=user_dir, path=user_path)
                if not ok:
                    return JSONResponse({"error": f"Failed to persist constant {name!r}."}, status_code=500)
                settings = load_settings(user_dir, include_project=False)
            set_constant_overrides(settings.constants)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "name": name, "scope": scope, "value": constant(name)})

    async def delete_constant_setting(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        scope_raw = request.query_params.get("scope", "user")
        project_id = request.query_params.get("projectId") or None
        try:
            scope = _as_scope(scope_raw, default="user")
            workdir = _resolve_workdir(manager, project_id)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            if workdir is not None:
                changed = reset_constant(name, scope=scope, workdir=workdir)
                settings = load_settings(workdir)
            else:
                user_dir, user_path, _ = _user_scope_args()
                changed = reset_constant(name, scope="user", workdir=user_dir, path=user_path)
                settings = load_settings(user_dir, include_project=False)
            set_constant_overrides(settings.constants)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "changed": changed, "name": name, "value": constant(name)})

    async def upsert_model_node(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            name = str(body.get("name") or "").strip()
            old_name = str(body.get("oldName") or "").strip()
            if not name:
                return JSONResponse({"error": "Node name is required."}, status_code=400)
            scope = _as_scope(body.get("scope"), default="user")
            project_id = str(body.get("projectId") or "").strip() or None
            workdir = _resolve_workdir(manager, project_id)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            lookup_name = old_name if (old_name and old_name != name) else name
            if workdir is not None:
                path = settings_path_for_scope(scope, workdir)
                existing_node = _load_existing_node_dict(path, lookup_name)
                node_dict = _build_node_dict(body, name, existing=existing_node)
                if old_name and old_name != name:
                    ok, err = rename_node_across_scopes(old_name, name, node_dict, scope, workdir)
                    if not ok:
                        return JSONResponse({"error": err or "Rename failed."}, status_code=400)
                else:
                    if not save_local_node(path, name, node_dict):
                        return JSONResponse({"error": f"Failed to write node {name!r}."}, status_code=500)
            else:
                user_dir, user_path, scope_paths = _user_scope_args()
                existing_node = _load_existing_node_dict(user_path, lookup_name)
                node_dict = _build_node_dict(body, name, existing=existing_node)
                if old_name and old_name != name:
                    ok, err = rename_node_across_scopes(
                        old_name, name, node_dict, "user", user_dir, scope_paths=scope_paths
                    )
                    if not ok:
                        return JSONResponse({"error": err or "Rename failed."}, status_code=400)
                elif not save_local_node(user_path, name, node_dict):
                    return JSONResponse({"error": f"Failed to write node {name!r}."}, status_code=500)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        pool = await manager.reload_shared_pool(workdir)
        cfg = pool.nodes.get(name)
        return JSONResponse({"ok": True, "node": _serialize_node(pool, name, cfg, workdir) if cfg else {"name": name}})

    async def delete_model_node(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        scope_param = request.query_params.get("scope")
        project_id = request.query_params.get("projectId") or None
        try:
            workdir = _resolve_workdir(manager, project_id)
            target_scope: Scope | None = _as_scope(scope_param) if scope_param else None
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if workdir is not None:
            res = delete_node_across_scopes(name, workdir, target_scope=target_scope)
        else:
            if target_scope is not None and target_scope != "user":
                return JSONResponse(
                    {"error": "No active project selected; only 'user' scope is available."},
                    status_code=400,
                )
            user_dir, _, scope_paths = _user_scope_args()
            res = delete_node_across_scopes(name, user_dir, target_scope="user", scope_paths=scope_paths)
        if not res.ok:
            return JSONResponse({"error": res.error or f"Failed to delete node {name!r}."}, status_code=400)
        await manager.reload_shared_pool(workdir)
        return JSONResponse(
            {
                "ok": True,
                "deletedFrom": res.deleted_from,
                "clearedRoutes": [[sc, role] for sc, role in res.cleared_routes],
                "stillDefinedIn": res.still_defined_in,
            }
        )

    async def put_model_routes(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            role = str(body.get("role") or "").strip()
            node_name = str(body.get("nodeName") or "").strip()
            scope = _as_scope(body.get("scope"), default="user")
            project_id = str(body.get("projectId") or "").strip() or None
            if role not in VALID_ROLES:
                return JSONResponse({"error": f"Invalid role {role!r}; valid: {', '.join(VALID_ROLES)}"}, status_code=400)
            workdir = _resolve_workdir(manager, project_id)
            rejected = _reject_non_user_scope_without_project(scope, workdir)
            if rejected is not None:
                return rejected
            if workdir is not None:
                path = settings_path_for_scope(scope, workdir)
            else:
                _, path, _ = _user_scope_args()
            if not save_local_routing(path, role, node_name):
                return JSONResponse({"error": f"Failed to update route for {role!r}."}, status_code=500)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        pool = await manager.reload_shared_pool(workdir)
        return JSONResponse(
            {
                "ok": True,
                "routing": {
                    r: {"assigned": pool.routing.get(r) or "", "effective": pool.role_node_name(r)}
                    for r in VALID_ROLES
                },
            }
        )

    async def probe_models(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request) if await request.body() else {}
            node_name = str(body.get("name") or "").strip()
            project_id = str(body.get("projectId") or "").strip() or None
            workdir = _resolve_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        pool = manager.get_shared_pool(workdir)
        if node_name:
            if node_name not in pool.models:
                return JSONResponse({"error": f"Unknown model node: {node_name}"}, status_code=404)
            probe = await pool.probe_node(node_name)
            results = {node_name: _serialize_probe(probe)}
        else:
            raw_results = await pool.probe_all()
            results = {k: _serialize_probe(v) for k, v in raw_results.items()}
        nodes_payload = [_serialize_node(pool, n, cfg, workdir) for n, cfg in pool.nodes.items()]
        return JSONResponse({"results": results, "nodes": nodes_payload})

    async def list_memory(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_list_memory_sync, workdir)
        return JSONResponse(payload)

    def _read_memory_sync(workdir: Path, rel: str) -> dict[str, object] | None:
        store = _project_memory_store(workdir)
        if rel == INDEX_NAME:
            idx = store.root / INDEX_NAME
            content = idx.read_text(encoding="utf-8-sig", errors="replace") if idx.is_file() else ""
            sha = file_sha256(idx) if idx.is_file() else ""
            return {"rel": INDEX_NAME, "content": content, "sha256": sha}
        entry_content = store.read(rel)
        if entry_content is None:
            return None
        path = store.root / rel
        sha = file_sha256(path) if path.is_file() else ""
        return {"rel": rel, "content": entry_content, "sha256": sha}

    def _write_memory_sync(workdir: Path, rel: str, content: str, expected_sha: str | None) -> str:
        store = _project_memory_store(workdir)
        if rel == INDEX_NAME:
            return write_memory_index_checked(store, content, expected_sha256=expected_sha)
        return write_memory_checked(
            store,
            rel,
            content,
            expected_sha256=expected_sha,
            patch_index=True,
        )

    def _delete_memory_sync(workdir: Path, rel: str) -> None:
        store = _project_memory_store(workdir)
        delete_memory(store, rel)

    def _verify_memory_sync(workdir: Path) -> dict[str, object]:
        store = _project_memory_store(workdir)
        report = verify_memory_hashes(store)
        return {
            "ok": not (report.modified or report.missing),
            "modified": list(report.modified),
            "untracked": list(report.untracked),
            "missing": list(report.missing),
        }

    def _rehash_memory_sync(workdir: Path) -> dict[str, object]:
        store = _project_memory_store(workdir)
        files = rehash_store(store)
        return {"ok": True, "count": len(files), "files": files}

    async def read_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        rel = request.query_params.get("rel", "").strip()
        if not rel:
            return JSONResponse({"error": "Query parameter 'rel' is required."}, status_code=400)
        try:
            workdir = _require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_read_memory_sync, workdir, rel)
        if payload is None:
            return JSONResponse({"error": f"Memory entry not found: {rel}"}, status_code=404)
        return JSONResponse(payload)

    async def write_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
            body = await read_json_body(request)
            rel = str(body.get("rel") or "").strip()
            content = body.get("content")
            if not rel or not isinstance(content, str):
                return JSONResponse({"error": "rel and content strings are required."}, status_code=400)
            expected_sha = str(body.get("expectedSha256") or "").strip() or None
            digest = await asyncio.to_thread(_write_memory_sync, workdir, rel, content, expected_sha)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except MemoryConflictError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (PathTraversalError, MemoryFormatError, MemorySafetyError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "rel": rel, "sha256": digest})

    async def delete_memory_entry(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        rel = request.query_params.get("rel", "").strip()
        if not rel:
            return JSONResponse({"error": "Query parameter 'rel' is required."}, status_code=400)
        try:
            workdir = _require_project_workdir(manager, project_id)
            await asyncio.to_thread(_delete_memory_sync, workdir, rel)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (PathTraversalError, ValueError, IsADirectoryError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "rel": rel})

    async def verify_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_verify_memory_sync, workdir)
        return JSONResponse(payload)

    async def rehash_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
            payload = await asyncio.to_thread(_rehash_memory_sync, workdir)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(payload)

    async def consolidate_memory_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        store = _project_memory_store(workdir)
        pool = manager.get_shared_pool(workdir)
        session_id = request.query_params.get("sessionId", "").strip()
        if not session_id and await request.body():
            try:
                body = await read_json_body(request)
                session_id = str(body.get("sessionId") or "").strip()
            except ValueError:
                session_id = ""
        managed = manager.get_loaded_session(project_id, session_id) if session_id else None
        if managed is None:
            loaded = manager.loaded_sessions_for_project(project_id)
            if loaded:
                managed = max(loaded, key=lambda m: m.last_activity_at)
        activity_registry = managed.agent.services.agent_registry if managed is not None else None

        broadcasted = False

        def _on_consolidated(event: ev.MemoryConsolidated) -> None:
            nonlocal broadcasted
            if managed is not None:
                managed.agent.scope.session.record(event)
                broadcast_runtime_event(manager.hub, managed, event)
                broadcasted = True

        res = await consolidate_project_store(
            store,
            pool=pool,
            workspace_root=workdir,
            activity_registry=activity_registry,
            trigger="manual",
            on_consolidated=_on_consolidated if managed is not None else None,
        )
        if not broadcasted and managed is not None and (res.updated or res.deleted):
            broadcast_runtime_event(
                manager.hub,
                managed,
                ev.MemoryConsolidated(
                    updated=res.updated,
                    deleted=res.deleted,
                    trigger="manual",
                    model=res.model,
                ),
            )
        return JSONResponse(
            {
                "ok": not res.skipped_reason,
                "skippedReason": res.skipped_reason,
                "updated": list(res.updated),
                "deleted": list(res.deleted),
                "skippedConflicts": list(res.skipped_conflicts),
                "skippedUnsafe": list(res.skipped_unsafe),
            }
        )

    async def list_plugins_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        try:
            workdir = _require_project_workdir(manager, project_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        payload = await asyncio.to_thread(_list_plugins_sync, workdir)
        return JSONResponse(payload)

    async def toggle_plugin_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            body = await read_json_body(request)
            enabled = bool(body.get("enabled", True))
            disabled_list = set_plugin_enabled(prefix, enabled)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse({"ok": True, "prefix": prefix, "enabled": enabled, "disabledPlugins": disabled_list})

    async def approve_plugin_exec_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            body = await read_json_body(request)
            approved = bool(body.get("approved", True))
            scope_prefix = str(body.get("scope") or "user").strip().lower()
            key = f"project:{prefix}" if scope_prefix == "project" else prefix
            approved_list = set_plugin_exec_approved(key, approved)
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse({"ok": True, "prefix": prefix, "approved": approved, "approvedPluginExec": approved_list})

    async def install_plugin_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            source = str(body.get("source") or "").strip()
            force = bool(body.get("force", False))
            if not source:
                return JSONResponse({"error": "Plugin source is required."}, status_code=400)
            pack = await async_install_plugin_pack(source, default_plugins_dir(), force=force)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse(
            {
                "ok": True,
                "prefix": pack.prefix,
                "name": pack.name,
                "version": pack.version,
                "requiresNewSession": True,
                "notice": NEW_SESSION_NOTICE,
            }
        )

    async def update_plugin_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            prefix = str(body.get("prefix") or "").strip()
            raw_source = body.get("source")
            source = str(raw_source).strip() if isinstance(raw_source, str) and raw_source.strip() else None
            outcomes: tuple[PluginUpdateOutcome, ...]
            if prefix:
                outcome = await async_update_plugin(prefix, default_plugins_dir(), source=source)
                outcomes = (outcome,)
            else:
                result = await async_update_all_plugins(default_plugins_dir())
                outcomes = result.outcomes
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        requires_new = any(o.requires_new_session for o in outcomes)
        error_count = sum(1 for o in outcomes if o.status == "error")
        updated_count = sum(1 for o in outcomes if o.status == "updated")
        return JSONResponse(
            {
                "ok": error_count == 0,
                "outcomes": [_serialize_update_outcome(o) for o in outcomes],
                "updatedCount": updated_count,
                "errorCount": error_count,
                "requiresNewSession": requires_new,
                "notice": NEW_SESSION_NOTICE if requires_new else "",
            }
        )

    async def remove_plugin_route(request: Request) -> JSONResponse:
        prefix = request.path_params["prefix"]
        try:
            removed = await asyncio.to_thread(remove_plugin_pack, prefix, default_plugins_dir())
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse({"error": f"Plugin pack {prefix!r} not found in user plugins directory."}, status_code=404)
        await asyncio.to_thread(manager.refresh_and_broadcast_skills, None, force=True)
        return JSONResponse(
            {
                "ok": True,
                "prefix": prefix,
                "requiresNewSession": True,
                "notice": NEW_SESSION_NOTICE,
            }
        )

    async def add_marketplace_route(request: Request) -> JSONResponse:
        try:
            body = await read_json_body(request)
            source = str(body.get("source") or "").strip()
            force = bool(body.get("force", False))
            if not source:
                return JSONResponse({"error": "Marketplace source is required."}, status_code=400)
            mkt = await async_add_marketplace(source, force=force)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "name": mkt.name, "entries": len(mkt.entries)})

    async def remove_marketplace_route(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            removed = await asyncio.to_thread(remove_marketplace, name)
        except (PluginInstallError, ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse({"error": f"Marketplace {name!r} not found."}, status_code=404)
        return JSONResponse({"ok": True, "name": name})

    async def refresh_marketplaces_route(_request: Request) -> JSONResponse:
        refreshed, errors = await async_refresh_marketplaces()
        return JSONResponse({"ok": not errors, "refreshed": refreshed, "errors": errors})

    async def get_rewind_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            payload = manager.rewind_timeline_payload(project_id, session_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(payload)

    async def execute_rewind_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            body = await read_json_body(request)
            scope = str(body.get("scope") or "both").strip().lower()
            raw_msg = body.get("msgIndex")
            raw_cp = body.get("checkpointId")
            msg_index = int(str(raw_msg)) if raw_msg is not None and raw_msg != "" else None
            cp_id = int(str(raw_cp)) if raw_cp is not None and raw_cp != "" else None
            result = manager.execute_rewind(
                project_id,
                session_id,
                scope=scope,
                msg_index=msg_index,
                checkpoint_id=cp_id,
            )
        except SessionControllerError as exc:
            holder = exc.holder
            ctrl_payload: dict[str, object] | None = (
                {
                    "interface": holder.interface,
                    "pid": holder.pid,
                    "leaseId": holder.lease_id,
                    "acquiredAt": holder.acquired_at,
                    "epoch": holder.epoch,
                    "hostname": holder.hostname,
                    "label": holder.display_label(),
                }
                if holder is not None
                else None
            )
            return JSONResponse(
                {"error": str(exc), "readOnly": True, "controller": ctrl_payload},
                status_code=409,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    async def list_subagents_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        rows = [
            serialize_agent_row(r)
            for r in managed.agent.services.agent_registry.snapshot(pause_eviction=True)
            if is_display_subagent_row(r)
        ]
        return JSONResponse({"subagents": rows})

    async def get_subagent_detail_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        agent_id = request.path_params["agent_id"]
        try:
            payload = manager.subagent_detail_payload(project_id, session_id, agent_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(payload)

    async def stop_subagent_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        agent_id = request.path_params["agent_id"]
        try:
            stopped = manager.stop_subagent(project_id, session_id, agent_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"ok": True, "stopped": stopped})

    async def list_jobs_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        jobs_mgr = managed.agent.services.jobs
        items: list[dict[str, object]] = []
        if jobs_mgr is not None:
            for job in jobs_mgr.jobs.values():
                pid_val = int(job.proc.pid) if job.proc is not None and job.proc.pid is not None else None
                exit_code = job.proc.returncode if (job.done and job.proc is not None) else None
                items.append(
                    {
                        "id": job.id,
                        "command": job.command,
                        "status": "done" if job.done else "running",
                        "pid": pid_val,
                        "startedAt": job.started_at,
                        "finishedAt": job.finished_at,
                        "exitCode": exit_code,
                        "isMonitor": job.monitor is not None,
                        "tail": job.tail(2000),
                        "tailLines": list(job.tail_lines(20)),
                    }
                )
        items.sort(key=lambda j: float(j["startedAt"]) if isinstance(j["startedAt"], (int, float)) else 0.0, reverse=True)
        return JSONResponse({"projectId": project_id, "sessionId": session_id, "jobs": items})

    async def stop_job_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        job_id = request.path_params["job_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        jobs_mgr = managed.agent.services.jobs
        if jobs_mgr is None or job_id not in jobs_mgr.jobs:
            return JSONResponse({"error": f"Background job not found: {job_id}"}, status_code=404)
        job = jobs_mgr.jobs[job_id]
        was_running = not job.done
        message = jobs_mgr.kill(job_id)
        return JSONResponse({"ok": True, "jobId": job_id, "stopped": was_running, "message": message})

    async def list_tasks_route(request: Request) -> JSONResponse:
        project_id = request.path_params["project_id"]
        session_id = request.path_params["session_id"]
        try:
            managed = manager.get_or_load_session(project_id, session_id)
        except (KeyError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        store = managed.agent.services.tasks
        items: list[dict[str, object]] = []
        if store is not None:
            for t in store.list():
                items.append(
                    {
                        "id": t.id,
                        "subject": t.subject,
                        "status": t.status,
                        "owner": t.owner,
                        "blockedBy": list(t.blockedBy),
                        "updatedAt": t.updated_at or str(t.updatedAt),
                    }
                )
        return JSONResponse({"projectId": project_id, "sessionId": session_id, "tasks": items})

    return [
        Route("/api/settings", get_settings_view, methods=["GET"]),
        Route("/api/settings/config", put_config_setting, methods=["PUT"]),
        Route("/api/settings/config/{key}", delete_config_setting, methods=["DELETE"]),
        Route("/api/settings/constants/{name}", put_constant_setting, methods=["PUT"]),
        Route("/api/settings/constants/{name}", delete_constant_setting, methods=["DELETE"]),
        Route("/api/models/nodes", upsert_model_node, methods=["POST", "PUT"]),
        Route("/api/models/nodes/{name}", delete_model_node, methods=["DELETE"]),
        Route("/api/models/routes", put_model_routes, methods=["PUT"]),
        Route("/api/models/probe", probe_models, methods=["POST"]),
        Route("/api/projects/{project_id}/memory", list_memory, methods=["GET"]),
        Route("/api/projects/{project_id}/memory/entry", read_memory_entry, methods=["GET"]),
        Route("/api/projects/{project_id}/memory/entry", write_memory_entry, methods=["PUT"]),
        Route("/api/projects/{project_id}/memory/entry", delete_memory_entry, methods=["DELETE"]),
        Route("/api/projects/{project_id}/memory/verify", verify_memory_route, methods=["POST"]),
        Route("/api/projects/{project_id}/memory/rehash", rehash_memory_route, methods=["POST"]),
        Route("/api/projects/{project_id}/memory/consolidate", consolidate_memory_route, methods=["POST"]),
        Route("/api/projects/{project_id}/plugins", list_plugins_route, methods=["GET"]),
        Route("/api/plugins/{prefix}/toggle", toggle_plugin_route, methods=["POST"]),
        Route("/api/plugins/{prefix}/approve-exec", approve_plugin_exec_route, methods=["POST"]),
        Route("/api/plugins/install", install_plugin_route, methods=["POST"]),
        Route("/api/plugins/update", update_plugin_route, methods=["POST"]),
        Route("/api/plugins/{prefix}", remove_plugin_route, methods=["DELETE"]),
        Route("/api/plugins/marketplaces", add_marketplace_route, methods=["POST"]),
        Route("/api/plugins/marketplaces/{name}", remove_marketplace_route, methods=["DELETE"]),
        Route("/api/plugins/marketplaces/refresh", refresh_marketplaces_route, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/rewind", get_rewind_route, methods=["GET"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/rewind", execute_rewind_route, methods=["POST"]),
        Route("/api/projects/{project_id}/sessions/{session_id}/subagents", list_subagents_route, methods=["GET"]),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}",
            get_subagent_detail_route,
            methods=["GET"],
        ),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}/stop",
            stop_subagent_route,
            methods=["POST"],
        ),
        Route("/api/projects/{project_id}/sessions/{session_id}/jobs", list_jobs_route, methods=["GET"]),
        Route(
            "/api/projects/{project_id}/sessions/{session_id}/jobs/{job_id}/stop",
            stop_job_route,
            methods=["POST"],
        ),
        Route("/api/projects/{project_id}/sessions/{session_id}/tasks", list_tasks_route, methods=["GET"]),
    ]
