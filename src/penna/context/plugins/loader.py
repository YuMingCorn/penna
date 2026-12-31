"""Plugin Pack manifest, executable-surface, skill, and agent loaders."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from penna.config.modes import normalize_mode
from penna.context.frontmatter import (
    AGENT_FOREIGN_KNOWN_FIELDS,
    AGENT_KNOWN_FIELDS,
    parse_frontmatter_bool,
    parse_simple_frontmatter,
    strip_frontmatter,
)
from penna.context.plugins.models import (
    PluginAgentAsset,
    PluginNotice,
    PluginPack,
    PluginScope,
    PluginSkillAsset,
    PluginSource,
    resolve_contained,
    valid_plugin_item_name,
    valid_plugin_prefix,
    valid_plugin_qualified_name,
)
from penna.utils.path_safety import is_link

_PAREN_RX = re.compile(r"\([^)]*\)")

_PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "windows": ("windows",), "win": ("windows",), "win32": ("windows",), "win64": ("windows",),
    "macos": ("macos",), "mac": ("macos",), "darwin": ("macos",), "osx": ("macos",),
    "linux": ("linux",), "posix": ("linux", "macos"), "unix": ("linux", "macos"),
}

_RESERVED_AGENT_NAMES_FOLDED = frozenset({
    "general", "general-purpose", "explore", "plan", "worker",
})


def _frontmatter_list(value: str) -> list[str]:
    items: list[str] = []
    for token in re.split(r"[,\s]+", value or ""):
        token = token.strip("[]\"'")
        if token and token != "-":
            items.append(token)
    return items


def _tool_list(raw: str) -> tuple[str, ...]:
    return tuple(_frontmatter_list(_PAREN_RX.sub("", raw or "")))


def read_json_dict(path: Path) -> tuple[dict[str, object] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, f"expected JSON object, got {type(raw).__name__}"
    return raw, None


def _try_resolve_root(pack_root: Path, resolved_root: Path | None) -> Path | None:
    if resolved_root is not None:
        return resolved_root
    try:
        return pack_root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def load_manifest(
    pack_root: Path,
    *,
    resolved_root: Path | None = None,
) -> tuple[dict[str, object] | None, Path | None, list[PluginNotice]]:
    notices: list[PluginNotice] = []
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    for rel in (Path(".claude-plugin") / "plugin.json", Path("plugin.json")):
        candidate = pack_root / rel
        if not os.path.lexists(candidate):
            continue
        resolved = resolve_contained(pack_root, candidate, resolved_root=root_resolved)
        if resolved is None:
            notices.append(PluginNotice(
                code="security:containment",
                path=candidate,
                message=f"Rejected manifest {candidate}: resolves outside pack root {pack_root}.",
                severity="error",
            ))
            return None, None, notices
        if not resolved.is_file():
            continue
        data, err = read_json_dict(resolved)
        if err is not None or data is None:
            notices.append(PluginNotice(
                code="error",
                path=resolved,
                message=f"Invalid plugin manifest {resolved}: {err}",
                severity="error",
            ))
            return None, resolved, notices
        return data, resolved, notices
    return {}, None, notices


def _check_manifest_declared_paths(
    pack_root: Path,
    prefix: str,
    manifest: Mapping[str, object],
    *,
    resolved_root: Path | None = None,
) -> list[PluginNotice]:
    notices: list[PluginNotice] = []
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    for key in ("skills", "commands", "agents"):
        if key not in manifest or manifest[key] is None:
            continue
        val = manifest[key]
        paths: list[str] = []
        if isinstance(val, str):
            if val.strip():
                paths.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    paths.append(item.strip())
                else:
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=pack_root,
                        message=f"Invalid manifest {key!r} entry {item!r}: expected non-empty path string.",
                        severity="error",
                    ))
        else:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=pack_root,
                message=f"Invalid manifest {key!r}: expected path string or list of path strings, got {type(val).__name__}.",
                severity="error",
            ))
            continue
        for raw in paths:
            candidate = Path(raw) if Path(raw).is_absolute() else (pack_root / raw)
            if resolve_contained(pack_root, candidate, resolved_root=root_resolved) is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=candidate,
                    message=f"Rejected manifest {key!r} path {raw!r}: escapes pack root {pack_root}.",
                    severity="error",
                ))
    return notices


def _read_contained_json_dict(
    pack_root: Path,
    candidate: Path,
    *,
    resolved_root: Path | None = None,
) -> tuple[dict[str, object] | None, Literal["ok", "missing", "containment", "error"], str | None]:
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    try:
        if root_resolved is None:
            raise OSError("cannot resolve pack root")
        logical_cand = candidate.resolve(strict=False)
        lexically_outside = not logical_cand.is_relative_to(root_resolved)
    except (OSError, RuntimeError, ValueError):
        lexically_outside = True
    if lexically_outside:
        return None, "containment", f"escapes pack root {pack_root}"
    if not os.path.lexists(candidate):
        return None, "missing", f"file does not exist: {candidate}"
    resolved = resolve_contained(pack_root, candidate, resolved_root=root_resolved)
    if resolved is None:
        return None, "containment", f"resolves outside pack root {pack_root}"
    if not resolved.is_file():
        return None, "error", f"not a regular file: {resolved}"
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, "error", str(exc)
    if not isinstance(raw, dict):
        return None, "error", f"expected JSON object, got {type(raw).__name__}"
    return raw, "ok", None


def _extract_exec_surface_config(
    pack_root: Path,
    prefix: str,
    *,
    kind: Literal["hooks", "mcpServers"],
    default_file: Path,
    default_dir: Path | None,
    manifest_val: object,
    notices: list[PluginNotice],
    resolved_root: Path | None = None,
) -> tuple[bool, dict[str, object], str, Path | None]:
    cfg: dict[str, object] = {}
    has_surface = False
    src_label = ""
    src_path: Path | None = None
    root_resolved = _try_resolve_root(pack_root, resolved_root)

    if (
        default_dir is not None
        and os.path.lexists(default_dir)
        and resolve_contained(pack_root, default_dir, resolved_root=root_resolved) is None
    ):
        notices.append(PluginNotice(
            code="security:containment",
            pack=prefix,
            path=default_dir,
            message=f"Rejected {kind} directory {default_dir}: escapes pack root {pack_root}.",
            severity="error",
        ))
    elif os.path.lexists(default_file):
        parsed, status, err = _read_contained_json_dict(pack_root, default_file, resolved_root=root_resolved)
        if status == "containment":
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=default_file,
                message=f"Rejected {kind} file {default_file}: {err}.",
                severity="error",
            ))
        elif status != "ok" or parsed is None:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=default_file,
                message=f"Invalid {kind} file {default_file}: {err}",
                severity="error",
            ))
        else:
            if kind in parsed:
                inner = parsed[kind]
                if not isinstance(inner, dict):
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=default_file,
                        message=f"Invalid {kind} field in {default_file}: expected JSON object, got {type(inner).__name__}.",
                        severity="error",
                    ))
                elif inner:
                    cfg = dict(inner)
                    has_surface = True
                    src_label = str(default_file)
                    src_path = default_file
            elif parsed:
                cfg = dict(parsed)
                has_surface = True
                src_label = str(default_file)
                src_path = default_file

    if manifest_val is not None:
        if isinstance(manifest_val, dict):
            if kind in manifest_val and len(manifest_val) == 1:
                inner_m = manifest_val[kind]
                if not isinstance(inner_m, dict):
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=pack_root,
                        message=f"Invalid manifest {kind!r}: expected JSON object, got {type(inner_m).__name__}.",
                        severity="error",
                    ))
                elif inner_m and not has_surface:
                    cfg = dict(inner_m)
                    has_surface = True
                    src_label = f"manifest.{kind}"
            elif manifest_val and not has_surface:
                cfg = dict(manifest_val)
                has_surface = True
                src_label = f"manifest.{kind}"
        elif isinstance(manifest_val, str):
            raw_ref = manifest_val.strip()
            if raw_ref:
                cand = Path(raw_ref) if Path(raw_ref).is_absolute() else (pack_root / raw_ref)
                parsed, status, err = _read_contained_json_dict(pack_root, cand, resolved_root=root_resolved)
                if status == "containment":
                    notices.append(PluginNotice(
                        code="security:containment",
                        pack=prefix,
                        path=cand,
                        message=f"Rejected manifest {kind!r} path {raw_ref!r}: {err}.",
                        severity="error",
                    ))
                elif status != "ok" or parsed is None:
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=cand,
                        message=f"Invalid manifest {kind!r} file {raw_ref!r}: {err}",
                        severity="error",
                    ))
                else:
                    if kind in parsed:
                        inner_f = parsed[kind]
                        if not isinstance(inner_f, dict):
                            notices.append(PluginNotice(
                                code="error",
                                pack=prefix,
                                path=cand,
                                message=f"Invalid {kind} field in {cand}: expected JSON object, got {type(inner_f).__name__}.",
                                severity="error",
                            ))
                        elif inner_f and not has_surface:
                            cfg = dict(inner_f)
                            has_surface = True
                            src_label = f"manifest.{kind}"
                            src_path = cand
                    elif parsed and not has_surface:
                        cfg = dict(parsed)
                        has_surface = True
                        src_label = f"manifest.{kind}"
                        src_path = cand
        else:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=pack_root,
                message=(
                    f"Invalid manifest {kind!r}: expected JSON object or file path string, "
                    f"got {type(manifest_val).__name__}."
                ),
                severity="error",
            ))

    return has_surface, cfg, src_label, src_path


def _detect_executable_surfaces(
    pack_root: Path,
    prefix: str,
    manifest: Mapping[str, object],
    *,
    approved: bool = False,
    resolved_root: Path | None = None,
) -> tuple[list[PluginNotice], bool, bool, dict[str, object], dict[str, object]]:
    notices: list[PluginNotice] = []

    has_hooks, hooks_cfg, hooks_src, hooks_path = _extract_exec_surface_config(
        pack_root,
        prefix,
        kind="hooks",
        default_file=pack_root / "hooks" / "hooks.json",
        default_dir=pack_root / "hooks",
        manifest_val=manifest.get("hooks"),
        notices=notices,
        resolved_root=resolved_root,
    )
    if has_hooks and not approved:
        notices.append(PluginNotice(
            code="skipped:hooks",
            pack=prefix,
            path=hooks_path,
            message=(
                f"Skipped executable hooks in plugin pack {prefix!r} ({hooks_src}); "
                f"hooks require explicit approval (/plugins trust {prefix})."
            ),
            severity="warning",
        ))

    has_mcp, mcp_cfg, mcp_src, mcp_path = _extract_exec_surface_config(
        pack_root,
        prefix,
        kind="mcpServers",
        default_file=pack_root / ".mcp.json",
        default_dir=None,
        manifest_val=manifest.get("mcpServers"),
        notices=notices,
        resolved_root=resolved_root,
    )
    if has_mcp and not approved:
        notices.append(PluginNotice(
            code="skipped:mcpServers",
            pack=prefix,
            path=mcp_path,
            message=(
                f"Skipped executable mcpServers in plugin pack {prefix!r} ({mcp_src}); "
                f"MCP servers require explicit approval (/plugins trust {prefix})."
            ),
            severity="warning",
        ))
    return notices, has_hooks, has_mcp, hooks_cfg, mcp_cfg


def _scan_skill_siblings(
    pack_root: Path,
    skill_dir: Path,
    prefix: str,
    notices: list[PluginNotice],
    *,
    resolved_root: Path | None = None,
) -> tuple[Path, ...]:
    """Validate sibling files in a skill folder for containment and collect companion scripts without executing them."""
    scripts: list[Path] = []
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    scripts_dir = skill_dir / "scripts"
    scripts_dir_resolved: Path | None = None
    if scripts_dir.is_dir():
        try:
            scripts_dir_resolved = scripts_dir.resolve(strict=True)
        except OSError:
            scripts_dir_resolved = None
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames, key=str.casefold):
            if dname.startswith("."):
                continue
            sub = current / dname
            if resolve_contained(pack_root, sub, resolved_root=root_resolved) is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=sub,
                    message=f"Rejected sibling directory {sub}: escapes pack root {pack_root}.",
                    severity="error",
                ))
                continue
            if is_link(sub):
                # Contained symlink dir: do not descend recursively to avoid symlink cycles.
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames, key=str.casefold):
            if fname.startswith(".") or fname == "SKILL.md":
                continue
            fpath = current / fname
            resolved = resolve_contained(pack_root, fpath, resolved_root=root_resolved)
            if resolved is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=fpath,
                    message=f"Rejected sibling file {fpath}: escapes pack root {pack_root}.",
                    severity="error",
                ))
                continue
            if scripts_dir_resolved is not None and resolved.is_relative_to(scripts_dir_resolved):
                scripts.append(resolved)
    return tuple(scripts)


def _parse_platforms(raw: str, md: Path, prefix: str, notices: list[PluginNotice]) -> tuple[str, ...]:
    platforms: list[str] = []
    for token in _frontmatter_list(raw):
        known = _PLATFORM_ALIASES.get(token.lower())
        if known is None:
            notices.append(PluginNotice(
                code="warning",
                pack=prefix,
                path=md,
                message=f"{md}: unrecognized platform {token!r} in frontmatter.",
                severity="warning",
            ))
            known = (f"unknown:{token}",)
        for item in known:
            if item not in platforms:
                platforms.append(item)
    return tuple(platforms)


def _fallback_command_description(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:120]
    return ""


def _declared_dirs(pack_root: Path, manifest: Mapping[str, object], key: str, defaults: tuple[str, ...]) -> list[Path]:
    raw = manifest.get(key)
    rels: list[str] = []
    if isinstance(raw, str) and raw.strip():
        rels.append(raw.strip())
    elif isinstance(raw, list):
        rels.extend(v.strip() for v in raw if isinstance(v, str) and v.strip())
    for d in defaults:
        if d not in rels:
            rels.append(d)
    out: list[Path] = []
    seen: set[str] = set()
    for rel in rels:
        cand = Path(rel) if Path(rel).is_absolute() else (pack_root / rel)
        k = os.path.normcase(str(cand))
        if k not in seen:
            seen.add(k)
            out.append(cand)
    return out


def _read_contained_plugin_md(
    pack_root: Path,
    md_path: Path,
    prefix: str,
    notices: list[PluginNotice],
    kind: str,
    *,
    resolved_root: Path | None = None,
) -> tuple[Path, str] | None:
    if not os.path.lexists(md_path):
        return None
    resolved_md = resolve_contained(pack_root, md_path, resolved_root=resolved_root)
    if resolved_md is None:
        notices.append(PluginNotice(
            code="security:containment",
            pack=prefix,
            path=md_path,
            message=f"Rejected {kind} file {md_path}: escapes pack root {pack_root}.",
            severity="error",
        ))
        return None
    if not resolved_md.is_file():
        return None
    try:
        return resolved_md, resolved_md.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        notices.append(PluginNotice(
            code="error", pack=prefix, path=resolved_md,
            message=f"Could not read {resolved_md}: {exc}", severity="error",
        ))
        return None


def _load_pack_skill_entries(
    pack_root: Path,
    prefix: str,
    skill_roots: list[Path],
    seen_folds: dict[str, PluginSkillAsset],
    assets: list[PluginSkillAsset],
    notices: list[PluginNotice],
    *,
    resolved_root: Path | None = None,
) -> None:
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    for skills_dir in skill_roots:
        if not os.path.lexists(skills_dir):
            continue
        resolved_skills = resolve_contained(pack_root, skills_dir, resolved_root=root_resolved)
        if resolved_skills is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=skills_dir,
                message=f"Rejected skills directory {skills_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if not resolved_skills.is_dir():
            continue
        candidates: list[Path] = [skills_dir] if os.path.lexists(skills_dir / "SKILL.md") else []
        candidates.extend(
            entry for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name.casefold())
            if not entry.name.startswith(".")
        )
        for entry in candidates:
            asset = _load_single_pack_skill(
                pack_root, entry, prefix, seen_folds, notices, resolved_root=root_resolved
            )
            if asset is not None:
                seen_folds[asset.item_name.casefold()] = asset
                assets.append(asset)


def _load_single_pack_skill(
    pack_root: Path,
    entry: Path,
    prefix: str,
    seen_folds: dict[str, PluginSkillAsset],
    notices: list[PluginNotice],
    *,
    resolved_root: Path | None = None,
) -> PluginSkillAsset | None:
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    resolved_entry = resolve_contained(pack_root, entry, resolved_root=root_resolved)
    if resolved_entry is None:
        notices.append(PluginNotice(
            code="security:containment",
            pack=prefix,
            path=entry,
            message=f"Rejected skill directory {entry}: escapes pack root {pack_root}.",
            severity="error",
        ))
        return None
    if not resolved_entry.is_dir():
        return None
    loaded_md = _read_contained_plugin_md(
        pack_root, entry / "SKILL.md", prefix, notices, "skill", resolved_root=root_resolved
    )
    if loaded_md is None:
        return None
    resolved_md, raw_text = loaded_md
    meta = parse_simple_frontmatter(raw_text)
    item_name = (meta.get("name") or entry.name).strip()
    if not valid_plugin_item_name(item_name):
        notices.append(PluginNotice(
            code="warning", pack=prefix, path=resolved_md,
            message=f"Skipped skill {item_name!r} in {prefix!r}: invalid item name.",
            severity="warning",
        ))
        return None
    desc = meta.get("description", "").strip()
    if not desc:
        notices.append(PluginNotice(
            code="warning", pack=prefix, path=resolved_md,
            message=f"Skipped skill {item_name!r} in {prefix!r}: missing frontmatter description.",
            severity="warning",
        ))
        return None
    qualified = f"{prefix}:{item_name}"
    if not valid_plugin_qualified_name(qualified):
        notices.append(PluginNotice(
            code="warning", pack=prefix, path=resolved_md,
            message=f"Skipped skill {qualified!r}: invalid qualified name.",
            severity="warning",
        ))
        return None
    fold = item_name.casefold()
    if fold in seen_folds:
        prev = seen_folds[fold]
        notices.append(PluginNotice(
            code="collision", pack=prefix, path=resolved_md,
            message=(
                f"Case-insensitive skill collision in {prefix!r}: {qualified!r} "
                f"skipped because {prev.qualified_name!r} already registered."
            ),
            severity="warning",
        ))
        return None
    scripts = _scan_skill_siblings(pack_root, resolved_entry, prefix, notices, resolved_root=root_resolved)
    platforms = _parse_platforms(meta.get("platforms", ""), resolved_md, prefix, notices)
    tools = tuple(_frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", "")))
    return PluginSkillAsset(
        qualified_name=qualified,
        prefix=prefix,
        item_name=item_name,
        description=desc,
        path=resolved_md,
        pack_root=root_resolved if root_resolved is not None else pack_root.resolve(),
        asset_kind="skill",
        platforms=platforms,
        requires_tools=tools,
        companion_scripts=scripts,
    )


def _load_pack_command_entries(
    pack_root: Path,
    prefix: str,
    command_roots: list[Path],
    seen_folds: dict[str, PluginSkillAsset],
    assets: list[PluginSkillAsset],
    notices: list[PluginNotice],
    *,
    resolved_root: Path | None = None,
) -> None:
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    for commands_dir in command_roots:
        if not os.path.lexists(commands_dir):
            continue
        resolved_cmds = resolve_contained(pack_root, commands_dir, resolved_root=root_resolved)
        if resolved_cmds is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=commands_dir,
                message=f"Rejected commands directory {commands_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if resolved_cmds.is_dir():
            cmd_entries = sorted(commands_dir.iterdir(), key=lambda p: p.name.casefold())
        elif resolved_cmds.is_file() and resolved_cmds.suffix.lower() == ".md":
            cmd_entries = [commands_dir]
        else:
            continue
        for entry in cmd_entries:
            asset = _load_single_pack_command(
                pack_root, entry, prefix, seen_folds, notices, resolved_root=root_resolved
            )
            if asset is not None:
                seen_folds[asset.item_name.casefold()] = asset
                assets.append(asset)


def _load_single_pack_command(
    pack_root: Path,
    entry: Path,
    prefix: str,
    seen_folds: dict[str, PluginSkillAsset],
    notices: list[PluginNotice],
    *,
    resolved_root: Path | None = None,
) -> PluginSkillAsset | None:
    if entry.name.startswith(".") or entry.suffix.lower() != ".md":
        return None
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    loaded_md = _read_contained_plugin_md(
        pack_root, entry, prefix, notices, "command", resolved_root=root_resolved
    )
    if loaded_md is None:
        return None
    resolved_md, raw_text = loaded_md
    meta = parse_simple_frontmatter(raw_text)
    body = strip_frontmatter(raw_text).strip()
    item_name = (meta.get("name") or entry.stem).strip()
    if not valid_plugin_item_name(item_name):
        notices.append(PluginNotice(
            code="warning", pack=prefix, path=resolved_md,
            message=f"Skipped command {item_name!r} in {prefix!r}: invalid item name.",
            severity="warning",
        ))
        return None
    desc = meta.get("description", "").strip() or _fallback_command_description(body)
    if not desc:
        notices.append(PluginNotice(
            code="warning", pack=prefix, path=resolved_md,
            message=f"Skipped command {item_name!r} in {prefix!r}: missing description.",
            severity="warning",
        ))
        return None
    qualified = f"{prefix}:{item_name}"
    if not valid_plugin_qualified_name(qualified):
        return None
    fold = item_name.casefold()
    if fold in seen_folds:
        prev = seen_folds[fold]
        reason = (
            f"skills/{prev.item_name} wins over commands/{entry.name}"
            if prev.asset_kind == "skill"
            else f"command {prev.qualified_name!r} already registered"
        )
        notices.append(PluginNotice(
            code="collision", pack=prefix, path=resolved_md,
            message=f"Collision in {prefix!r}: skipped {qualified!r} ({reason}).",
            severity="warning",
        ))
        return None
    platforms = _parse_platforms(meta.get("platforms", ""), resolved_md, prefix, notices)
    tools = tuple(_frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", "")))
    return PluginSkillAsset(
        qualified_name=qualified,
        prefix=prefix,
        item_name=item_name,
        description=desc,
        path=resolved_md,
        pack_root=root_resolved if root_resolved is not None else pack_root.resolve(),
        asset_kind="command",
        platforms=platforms,
        requires_tools=tools,
    )


def _load_pack_skills(
    pack_root: Path,
    prefix: str,
    notices: list[PluginNotice],
    manifest: Mapping[str, object] | None = None,
    *,
    resolved_root: Path | None = None,
) -> tuple[PluginSkillAsset, ...]:
    assets: list[PluginSkillAsset] = []
    seen_folds: dict[str, PluginSkillAsset] = {}
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    manifest = manifest or {}
    skill_roots = _declared_dirs(pack_root, manifest, "skills", ("skills", ".agents/skills", ".claude/skills"))
    command_roots = _declared_dirs(pack_root, manifest, "commands", ("commands",))
    _load_pack_skill_entries(
        pack_root, prefix, skill_roots, seen_folds, assets, notices, resolved_root=root_resolved
    )
    _load_pack_command_entries(
        pack_root, prefix, command_roots, seen_folds, assets, notices, resolved_root=root_resolved
    )
    return tuple(assets)


def _load_pack_agents(
    pack_root: Path,
    prefix: str,
    notices: list[PluginNotice],
    manifest: Mapping[str, object] | None = None,
    *,
    resolved_root: Path | None = None,
) -> tuple[PluginAgentAsset, ...]:
    assets: list[PluginAgentAsset] = []
    seen_folds: dict[str, PluginAgentAsset] = {}
    root_resolved = _try_resolve_root(pack_root, resolved_root)
    manifest = manifest or {}

    agent_dirs = _declared_dirs(pack_root, manifest, "agents", ("agents", ".claude/agents"))
    entries: list[Path] = []
    for agents_dir in agent_dirs:
        if not os.path.lexists(agents_dir):
            continue
        resolved_agents = resolve_contained(pack_root, agents_dir, resolved_root=root_resolved)
        if resolved_agents is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=agents_dir,
                message=f"Rejected agents directory {agents_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if not resolved_agents.is_dir():
            continue
        entries.extend(sorted(agents_dir.iterdir(), key=lambda p: p.name.casefold()))

    for entry in entries:
        if entry.name.startswith(".") or entry.suffix.lower() != ".md":
            continue
        resolved_md = resolve_contained(pack_root, entry, resolved_root=root_resolved)
        if resolved_md is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=entry,
                message=f"Rejected agent file {entry}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if not resolved_md.is_file():
            continue
        try:
            raw_text = resolved_md.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            notices.append(PluginNotice(
                code="error", pack=prefix, path=resolved_md,
                message=f"Could not read {resolved_md}: {exc}", severity="error",
            ))
            continue
        meta = parse_simple_frontmatter(raw_text)
        item_name = (meta.get("name") or entry.stem).strip()
        desc = meta.get("description", "").strip()
        if not item_name or not desc:
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {resolved_md.name} in {prefix!r}: missing name or description.",
                severity="warning",
            ))
            continue
        if not valid_plugin_item_name(item_name):
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {item_name!r} in {prefix!r}: invalid item name.",
                severity="warning",
            ))
            continue
        qualified = f"{prefix}:{item_name}"
        if not valid_plugin_qualified_name(qualified) or qualified.casefold() in _RESERVED_AGENT_NAMES_FOLDED:
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {qualified!r}: invalid or reserved agent name.",
                severity="warning",
            ))
            continue

        if unknown := sorted(set(meta) - (AGENT_KNOWN_FIELDS | AGENT_FOREIGN_KNOWN_FIELDS)):
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"{resolved_md}: unsupported agent frontmatter fields ignored: {', '.join(unknown)}.",
                severity="warning",
            ))

        mode = ""
        if meta.get("permissionMode"):
            try:
                mode = normalize_mode(meta["permissionMode"].strip())
            except ValueError as exc:
                notices.append(PluginNotice(
                    code="warning", pack=prefix, path=resolved_md,
                    message=f"{resolved_md}: ignored invalid permissionMode ({exc}).",
                    severity="warning",
                ))
        elif parse_frontmatter_bool(meta.get("readonly")):
            mode = "plan"

        default_bg = parse_frontmatter_bool(meta.get("background") or meta.get("is_background"))

        turns: int | None = None
        if meta.get("maxTurns"):
            try:
                turns = int(meta["maxTurns"])
                if turns < 1:
                    raise ValueError
            except ValueError:
                turns = None
                notices.append(PluginNotice(
                    code="warning", pack=prefix, path=resolved_md,
                    message=f"{resolved_md}: ignored invalid maxTurns ({meta['maxTurns']!r}).",
                    severity="warning",
                ))

        fold = item_name.casefold()
        if fold in seen_folds:
            prev = seen_folds[fold]
            notices.append(PluginNotice(
                code="collision", pack=prefix, path=resolved_md,
                message=(
                    f"Case-insensitive agent collision in {prefix!r}: {qualified!r} "
                    f"skipped because {prev.qualified_name!r} already registered."
                ),
                severity="warning",
            ))
            continue

        tools = _tool_list(meta.get("tools", ""))
        asset = PluginAgentAsset(
            qualified_name=qualified,
            prefix=prefix,
            item_name=item_name,
            description=desc,
            prompt=strip_frontmatter(raw_text).strip(),
            path=resolved_md,
            pack_root=pack_root,
            tools=tools or None,
            disallowed_tools=_tool_list(meta.get("disallowedTools", "")),
            model=meta.get("model", "").strip(),
            permission_mode=mode,
            max_turns=turns,
            default_background=default_bg,
        )
        seen_folds[fold] = asset
        assets.append(asset)

    return tuple(assets)


def load_plugin_pack(
    pack_root: Path,
    *,
    source: PluginSource,
    plugin_id: str = "",
    enabled: bool = True,
    removable: bool = False,
    scope: PluginScope = "user",
    exec_approved: bool = False,
    exec_approved_fn: Callable[[str], bool] | None = None,
    resolved_root: Path | None = None,
) -> tuple[PluginPack | None, list[PluginNotice]]:
    """Load a single Plugin Pack directory with strict containment and trust-gated hooks/MCP."""
    notices: list[PluginNotice] = []
    if resolved_root is None:
        if not pack_root.is_dir():
            notices.append(PluginNotice(
                code="warning", path=pack_root,
                message=f"Skipped plugin path {pack_root}: directory does not exist.",
                severity="warning",
            ))
            return None, notices

        try:
            resolved_root = pack_root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            notices.append(PluginNotice(
                code="error", path=pack_root,
                message=f"Could not resolve plugin root {pack_root}: {exc}",
                severity="error",
            ))
            return None, notices

    manifest, manifest_path, manifest_notices = load_manifest(resolved_root, resolved_root=resolved_root)
    notices.extend(manifest_notices)
    if manifest is None:
        return None, notices

    raw_prefix = manifest.get("name")
    if "name" in manifest and raw_prefix is not None and (not isinstance(raw_prefix, str) or not raw_prefix.strip()):
        notices.append(PluginNotice(
            code="error",
            pack=resolved_root.name,
            path=manifest_path or resolved_root,
            message=f"Invalid manifest 'name': expected non-empty string, got {type(raw_prefix).__name__}.",
            severity="error",
        ))
    prefix = raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else resolved_root.name
    if not valid_plugin_prefix(prefix):
        notices.append(PluginNotice(
            code="warning",
            pack=prefix,
            path=resolved_root,
            message=f"Skipped plugin pack at {resolved_root}: invalid prefix {prefix!r}.",
            severity="warning",
        ))
        return None, notices

    for str_field in ("version", "description"):
        if str_field in manifest and manifest[str_field] is not None and not isinstance(manifest[str_field], str):
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=manifest_path or resolved_root,
                message=f"Invalid manifest {str_field!r}: expected string, got {type(manifest[str_field]).__name__}.",
                severity="error",
            ))
    if "author" in manifest and manifest["author"] is not None and not isinstance(manifest["author"], (str, dict)):
        notices.append(PluginNotice(
            code="error",
            pack=prefix,
            path=manifest_path or resolved_root,
            message=f"Invalid manifest 'author': expected string or object, got {type(manifest['author']).__name__}.",
            severity="error",
        ))

    # Never pre-approve by folder name / plugin_id; invoke callback only with validated manifest prefix.
    is_exec_approved = exec_approved or (exec_approved_fn(prefix) if exec_approved_fn is not None else False)
    notices.extend(_check_manifest_declared_paths(resolved_root, prefix, manifest, resolved_root=resolved_root))
    exec_notices, has_hooks, has_mcp, hooks_cfg, mcp_cfg = _detect_executable_surfaces(
        resolved_root, prefix, manifest, approved=is_exec_approved, resolved_root=resolved_root
    )
    notices.extend(exec_notices)
    skills = _load_pack_skills(resolved_root, prefix, notices, manifest=manifest, resolved_root=resolved_root)
    agents = _load_pack_agents(resolved_root, prefix, notices, manifest=manifest, resolved_root=resolved_root)

    if not enabled:
        notices.append(PluginNotice(
            code="skipped:disabled",
            pack=prefix,
            path=resolved_root,
            message=f"Plugin pack {prefix!r} is disabled in user settings.",
            severity="info",
        ))

    raw_version = manifest.get("version")
    raw_description = manifest.get("description")
    pack = PluginPack(
        prefix=prefix,
        root=resolved_root,
        source=source,
        plugin_id=plugin_id or prefix,
        name=raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else prefix,
        version=raw_version if isinstance(raw_version, str) else "",
        description=raw_description if isinstance(raw_description, str) else "",
        manifest_path=manifest_path,
        enabled=enabled,
        removable=removable,
        scope=scope,
        skills=skills,
        agents=agents,
        notices=tuple(notices),
        has_hooks=has_hooks,
        has_mcp=has_mcp,
        hooks_approved=has_hooks and is_exec_approved,
        mcp_approved=has_mcp and is_exec_approved,
        hooks_config=hooks_cfg if (has_hooks and is_exec_approved) else {},
        mcp_servers=mcp_cfg if (has_mcp and is_exec_approved) else {},
    )
    return pack, notices
