"""Workspace trust evaluation, project settings resolution, and ModelPool loading for Web Studio."""

from __future__ import annotations

from pathlib import Path

from penna.config.defaults import set_constant_overrides
from penna.config.primitives import ChildEnv, user_config_dir
from penna.context.config import (
    Config,
    apply_model_profile,
    collect_sources,
    explicit_profile_fields,
    load_env,
    resolve_config_settings,
)
from penna.context.settings import Settings, load_settings
from penna.model.pool import ModelPool, default_node_config
from penna.permission.trust import (
    RISK_LABELS,
    TRUST_FILE_NAME,
    TrustStore,
    normalize_dir,
    scan_workspace_risks,
)
from penna.utils.gitroot import project_trust_root
from penna.web.projects import is_forbidden_project_root
from penna.web.session_wiring import build_trust_downgrade_payload

__all__ = [
    "apply_trust_decision",
    "env_vars_for_workdir",
    "load_project_model_pool",
    "load_project_settings",
    "resolve_project_trust",
    "trust_store_for_config",
    "workspace_trust_payload",
]


def trust_store_for_config(config_dir: Path | None) -> TrustStore:
    """Load the Workspace Trust store from ``config_dir`` or the default user config directory."""
    if config_dir is not None:
        return TrustStore.load(config_dir / TRUST_FILE_NAME)
    return TrustStore.load()


def resolve_project_trust(
    workdir: Path,
    *,
    config_dir: Path | None,
    session_trusted: set[str],
) -> bool:
    """Return True when a workspace has risky project configs and is not yet trusted."""
    resolved = workdir.resolve()
    trust_root = project_trust_root(resolved)
    norm_root = normalize_dir(trust_root)
    if trust_store_for_config(config_dir).is_trusted(resolved):
        return False
    if norm_root in session_trusted:
        return False
    risks = scan_workspace_risks(resolved, cwd=resolved)
    return risks.has_risks


def workspace_trust_payload(
    workdir: Path,
    *,
    config_dir: Path | None,
    session_trusted: set[str],
) -> dict[str, object]:
    """Return structured workspace trust status and detected risk items for the Web UI."""
    resolved = workdir.resolve()
    trust_root = project_trust_root(resolved)
    norm_root = normalize_dir(trust_root)
    store = trust_store_for_config(config_dir)
    risks = scan_workspace_risks(resolved, cwd=resolved)
    remembered = store.is_trusted(resolved)
    session_ok = norm_root in session_trusted
    if remembered:
        status = "trusted"
    elif session_ok:
        status = "session"
    elif not risks.has_risks:
        status = "open"
    else:
        status = "restricted"

    risk_items: list[dict[str, str]] = []
    for item in risks.items:
        try:
            rel_src = Path(item.source).relative_to(resolved).as_posix()
        except ValueError:
            rel_src = item.source
        risk_items.append(
            {
                "kind": item.kind,
                "label": RISK_LABELS.get(item.kind, item.kind),
                "detail": item.detail,
                "source": rel_src,
            }
        )
    downgrade_payload: dict[str, object] | None = None
    if status == "restricted":
        restricted_settings = load_settings(resolved, restrict_project=True)
        downgrade_payload = build_trust_downgrade_payload(
            restricted_settings.skipped,
            restricted=True,
        )
    return {
        "status": status,
        "restricted": status == "restricted",
        "trustRoot": str(trust_root),
        "hasRisks": risks.has_risks,
        "risks": risk_items,
        "trustFile": str(store.path),
        "trustDowngrade": downgrade_payload,
    }


def apply_trust_decision(
    workdir: Path,
    decision: str,
    *,
    config_dir: Path | None,
    session_trusted: set[str],
    explicit_restricted: set[str],
) -> bool:
    """Apply a Workspace Trust decision idempotently and return True iff effective trust state changed."""
    resolved = workdir.resolve()
    trust_root = project_trust_root(resolved)
    norm_root = normalize_dir(trust_root)
    store = trust_store_for_config(config_dir)
    before = (
        store.is_trusted(resolved),
        norm_root in session_trusted,
        norm_root in explicit_restricted,
    )

    if decision == "remember":
        if not before[0]:
            store.trust(trust_root)
        explicit_restricted.discard(norm_root)
    elif decision == "session":
        session_trusted.add(norm_root)
        explicit_restricted.discard(norm_root)
    elif decision == "restrict":
        session_trusted.discard(norm_root)
        explicit_restricted.add(norm_root)
    elif decision == "revoke":
        if before[0]:
            store.untrust(trust_root)
        session_trusted.discard(norm_root)
        explicit_restricted.add(norm_root)
    else:
        raise ValueError(f"Unsupported trust decision: {decision!r}")

    after = (
        store.is_trusted(resolved),
        norm_root in session_trusted,
        norm_root in explicit_restricted,
    )
    return after != before


def load_project_settings(
    workdir: Path | None,
    *,
    config_dir: Path | None,
    restricted: bool,
) -> tuple[Settings, Path, bool]:
    """Load layered Settings for ``workdir``, falling back to user-only settings when forbidden or None."""
    if workdir is None or is_forbidden_project_root(workdir):
        safe_dir = (config_dir if config_dir is not None else user_config_dir()).resolve()
        return load_settings(safe_dir, include_project=False), safe_dir, True
    return load_settings(workdir, restrict_project=restricted), workdir, restricted


def env_vars_for_workdir(
    workdir: Path | None,
    *,
    config_dir: Path | None,
    restricted: bool,
) -> tuple[Config, Settings, ChildEnv, frozenset[str]]:
    """Resolve Config, Settings, ChildEnv, and project dotenv names for a workspace."""
    settings, cfg_workdir, effective_restricted = load_project_settings(
        workdir,
        config_dir=config_dir,
        restricted=restricted,
    )
    loaded = load_env()
    child_env = ChildEnv()
    child_env.dotenv_names |= loaded.names
    set_constant_overrides(settings.constants)
    inputs = collect_sources(loaded, child_env.dotenv_names, {})
    resolved = resolve_config_settings(inputs, settings.layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    cfg.workdir = cfg_workdir
    cfg.restrict_project = effective_restricted
    cfg.source_inputs = inputs
    apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
    return cfg, settings, child_env, loaded.project_dotenv_names


def load_project_model_pool(
    settings: Settings,
    cfg: Config,
    child_env: ChildEnv,
    *,
    existing_pool: ModelPool | None = None,
) -> ModelPool:
    """Build or hot-reload a ModelPool from resolved project Settings and Config."""
    if existing_pool is not None:
        existing_pool.reload_from_settings(
            settings,
            global_concurrency=cfg.max_concurrent_model_calls,
            cfg=cfg,
        )
        return existing_pool
    node_errors: list[str] = []
    node_warnings: list[str] = []
    default_node = default_node_config(settings, cfg, node_errors, node_warnings)
    return ModelPool.from_settings(
        settings,
        cfg,
        default_node=default_node,
        inline_tool_calls=cfg.inline_tool_calls,
        child_env=child_env,
    )
