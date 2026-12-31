"""Settings, operational constants, model nodes, role routes, and health probe HTTP routes for Web Studio."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING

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
from penna.web.route_helpers import read_json_body

if TYPE_CHECKING:
    from penna.web.manager import SessionManager

__all__ = ["settings_routes"]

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

_SKILL_REFRESH_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "skillpaths",
        "skill_paths",
        "pluginpaths",
        "plugin_paths",
        "disabledplugins",
        "disabled_plugins",
        "approvedpluginexec",
        "approved_plugin_exec",
    }
)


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


def _validate_node_identity(body: dict[str, object]) -> dict[str, object]:
    provider = str(body.get("provider") or "openai").strip().lower()
    if provider == "local":
        provider = "openai"
    if provider not in PROVIDER_NAMES:
        raise ValueError(f"Unsupported provider {provider!r}; valid: {', '.join(PROVIDER_NAMES)}")
    base_url = str(body.get("baseUrl") or "").strip()
    if provider == "openai" and not base_url:
        raise ValueError("baseUrl is required for openai-compatible model nodes.")
    node: dict[str, object] = {"provider": provider}
    for src_key, dst_key in (
        ("baseUrl", "base_url"),
        ("model", "model"),
        ("engine", "engine"),
        ("tier", "tier"),
    ):
        val = str(body.get(src_key) or "").strip()
        if val:
            node[dst_key] = val
    return node


def _validate_node_limits(body: dict[str, object], node: dict[str, object]) -> None:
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


def _validate_node_sampling(
    body: dict[str, object],
    node: dict[str, object],
    existing: dict[str, object] | None,
) -> None:
    raw_temp = body.get("temperature")
    if raw_temp is not None and raw_temp != "":
        coerced_temp = SAMPLING_SPECS["temperature"].coerce(raw_temp)
        if isinstance(coerced_temp, (int, float)) and not isinstance(coerced_temp, bool):
            node["temperature"] = float(coerced_temp)
    for snake_key, camel_key in _PRESERVED_DECODING_KEYS:
        if snake_key in body or camel_key in body:
            raw_val = body[snake_key] if snake_key in body else body[camel_key]
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                continue
            coerced = SAMPLING_SPECS[snake_key].coerce(raw_val)
            if coerced is not None:
                node[snake_key] = coerced
        elif existing is not None and snake_key in existing:
            node[snake_key] = existing[snake_key]


def _validate_node_auth(body: dict[str, object], name: str, node: dict[str, object]) -> None:
    api_key_literal = str(body.get("apiKey") or "").strip()
    api_key_env = str(body.get("apiKeyEnv") or "").strip()
    if api_key_literal:
        env_name = api_key_env or node_key_env_name(name)
        set_user_env_var(env_name, api_key_literal)
        activate_user_env_var(env_name, api_key_literal)
        node["api_key_env"] = env_name
    elif api_key_env:
        node["api_key_env"] = api_key_env


def _build_node_dict(
    body: dict[str, object],
    name: str,
    *,
    existing: dict[str, object] | None = None,
) -> dict[str, object]:
    node = _validate_node_identity(body)
    _validate_node_limits(body, node)
    _validate_node_sampling(body, node, existing)
    _validate_node_auth(body, name, node)
    return node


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


def settings_routes(manager: SessionManager) -> list[Route]:
    """Return Starlette routes for settings, constants, model nodes, routing, and probes."""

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
        if key.lower() in _SKILL_REFRESH_SETTING_KEYS:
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
        if key.lower() in _SKILL_REFRESH_SETTING_KEYS:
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
                elif not save_local_node(path, name, node_dict):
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
                return JSONResponse(
                    {"error": f"Invalid role {role!r}; valid: {', '.join(VALID_ROLES)}"},
                    status_code=400,
                )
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
    ]
