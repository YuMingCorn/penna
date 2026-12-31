"""Project skill refresh, workspace attachment loading, and slash command execution for Web Studio."""

from __future__ import annotations

import contextlib
import mimetypes
import os
import stat
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.context.project import ProjectContext
from penna.context.recap import RECAP_TITLE, build_recap, pick_models
from penna.context.session import session_turn_lock
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.agent.wiring import attach_subagents
from penna.runtime.core.compaction import compact_now
from penna.tools import default_tools
from penna.utils import events as ev
from penna.utils.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    SNIFF_BYTES,
    AttachmentError,
    FileAttachment,
    ImageAttachment,
    UserAttachment,
    load_image_bytes,
    max_image_bytes,
    sniff_image_type,
)
from penna.web.projection import (
    attachment_url,
    serialize_user_attachment_meta,
)
from penna.web.security import (
    PathContainmentError,
    contain_path,
    is_sensitive_preview_path,
)
from penna.web.slash import (
    format_compact_slash_result,
    format_skills_markdown,
    serialize_project_skills,
    serialize_slash_commands,
)
from penna.web.turn_events import (
    COMPACT_EVENTS,
    broadcast_runtime_event,
    broadcast_session_idle,
)

if TYPE_CHECKING:
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config
    from penna.context.memory.store import FileMemoryStore
    from penna.context.session_layout import SessionLayout
    from penna.context.settings import Settings
    from penna.utils.attachments import SessionAttachmentStore
    from penna.web.hub import WsHub
    from penna.web.projects import ProjectEntry, ProjectRegistry
    from penna.web.turns import ManagedSession

__all__ = [
    "build_slash_catalog_from_project",
    "execute_slash_command",
    "load_project_context",
    "parse_slash_command_input",
    "project_skill_fingerprint",
    "refresh_and_broadcast_skills",
    "refresh_session_project",
    "resolve_turn_attachments",
    "slash_catalog_payload",
]

_READ_CHUNK_BYTES = 65_536


class _CommandHost(Protocol):
    hub: WsHub
    attachments: SessionAttachmentStore
    registry: ProjectRegistry
    project_skill_stamps: dict[str, tuple[object, ...]]

    def store_for_layout(self, layout: SessionLayout | None) -> SessionAttachmentStore: ...
    def layout_for_session(self, project_id: str, session_id: str) -> SessionLayout | None: ...
    def load_workspace_env_and_settings(self, workdir: Path) -> tuple[Config, Settings, ChildEnv, frozenset[str]]: ...
    def loaded_sessions_for_project(self, project_id: str) -> list[ManagedSession]: ...
    def get_loaded_session(self, project_id: str, session_id: str) -> ManagedSession | None: ...
    def get_or_load_session(self, project_id: str, session_id: str) -> ManagedSession: ...
    def require_project(self, project_id: str) -> ProjectEntry: ...
    def ensure_controller_writable(self, managed: ManagedSession) -> None: ...


def _read_workspace_image_bytes(
    target: Path,
    head: bytes,
    st_size: int,
    fh_read: object,
) -> bytes:
    """Read remaining bytes of an open image file up to max_image_bytes() without re-opening."""
    img_limit = max_image_bytes()
    if st_size > img_limit:
        raise AttachmentError(
            "too_large",
            f"Image {target.name!r} ({st_size:,} bytes) exceeds limit of {img_limit:,} bytes",
        )
    if not callable(fh_read):
        raise AttachmentError("not_found", f"Cannot read attachment file {target}")
    chunks: list[bytes] = [head]
    total = len(head)
    remaining = max(0, st_size - total)
    if remaining:
        body = fh_read(remaining)
        if isinstance(body, bytes) and body:
            chunks.append(body)
            total += len(body)
    while total <= img_limit:
        extra = fh_read(min(_READ_CHUNK_BYTES, img_limit - total + 1))
        if not isinstance(extra, bytes) or not extra:
            break
        chunks.append(extra)
        total += len(extra)
    if total > img_limit:
        raise AttachmentError(
            "too_large",
            f"Image {target.name!r} ({total:,} bytes) exceeds limit of {img_limit:,} bytes",
        )
    return b"".join(chunks)


def _load_workspace_attachment(
    target: Path,
    rel_posix: str,
    *,
    store: SessionAttachmentStore,
    project_id: str,
    session_id: str,
) -> tuple[UserAttachment, str]:
    """Read a workspace file once from disk, reusing image bytes for validation and storage."""
    try:
        with open(target, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(f"Workspace file not found: {rel_posix!r}")
            head = fh.read(SNIFF_BYTES)
            if sniff_image_type(head) is None:
                guessed = mimetypes.guess_type(target.name)[0] or ""
                ref_att: UserAttachment = FileAttachment(
                    name=target.name,
                    path=str(target),
                    media_type=guessed or "application/octet-stream",
                    byte_size=st.st_size,
                    kind="workspace_ref",
                    attachment_id="",
                )
                return ref_att, ""
            raw = _read_workspace_image_bytes(target, head, st.st_size, fh.read)
    except OSError as err:
        raise AttachmentError("not_found", f"Cannot read attachment file {target}: {err}") from err

    img_limit = max_image_bytes()
    img_att = load_image_bytes(
        raw,
        name=target.name,
        source_path=rel_posix,
        max_bytes=img_limit,
    )
    stored = store.save_bytes(
        session_id,
        raw,
        name=target.name,
        media_type=img_att.media_type,
    )
    url_override = attachment_url(project_id, session_id, stored.id)
    final_att = ImageAttachment(
        media_type=img_att.media_type,
        data_b64=img_att.data_b64,
        path=rel_posix,
        byte_size=img_att.byte_size,
        width=img_att.width,
        height=img_att.height,
        attachment_id=stored.id,
        name=target.name,
    )
    return final_att, url_override


def resolve_turn_attachments(
    host: _CommandHost,
    project_id: str,
    session_id: str,
    project_root: Path,
    attachment_ids: Sequence[str],
    workspace_paths: Sequence[str],
) -> tuple[tuple[UserAttachment, ...], list[dict[str, object]]]:
    """Resolve uploaded attachment IDs and workspace paths into validated turn attachments."""
    total = len(attachment_ids) + len(workspace_paths)
    if total > MAX_ATTACHMENTS_PER_MESSAGE:
        raise AttachmentError(
            "too_many",
            f"Too many attachments ({total}); maximum is {MAX_ATTACHMENTS_PER_MESSAGE} per message.",
        )
    resolved_items: list[UserAttachment] = []
    meta_items: list[dict[str, object]] = []
    store = host.store_for_layout(host.layout_for_session(project_id, session_id))

    for raw_id in attachment_ids:
        att_id = raw_id.strip()
        if not att_id:
            continue
        try:
            att = store.to_user_attachment(session_id, att_id)
        except AttachmentError as exc:
            if store is host.attachments or exc.code != "not_found":
                raise
            att = host.attachments.to_user_attachment(session_id, att_id)
        resolved_items.append(att)
        meta_items.append(
            serialize_user_attachment_meta(
                att,
                project_id=project_id,
                session_id=session_id,
            )
        )

    for raw_rel in workspace_paths:
        rel = raw_rel.strip()
        if not rel:
            continue
        try:
            target = contain_path(project_root, rel, mode="follow_all", allow_root=False)
        except PathContainmentError as exc:
            raise PermissionError(str(exc)) from exc
        if is_sensitive_preview_path(project_root, target):
            raise PermissionError(f"Attaching hidden or sensitive workspace file is forbidden: {rel!r}")
        if not target.is_file():
            raise FileNotFoundError(f"Workspace file not found: {rel!r}")
        rel_posix = target.relative_to(project_root).as_posix()
        att, url_override = _load_workspace_attachment(
            target,
            rel_posix,
            store=store,
            project_id=project_id,
            session_id=session_id,
        )
        resolved_items.append(att)
        meta_items.append(
            serialize_user_attachment_meta(
                att,
                project_id=project_id,
                session_id=session_id,
                workspace_path=rel_posix,
                url_override=url_override,
            )
        )

    return tuple(resolved_items), meta_items


def project_skill_fingerprint(project: ProjectContext) -> tuple[object, ...]:
    """Return a hashable change-detection fingerprint for a project's skills and plugins."""
    return (
        project.trusted,
        project.disabled_plugins,
        project.approved_plugin_exec,
        project.stamp,
    )


def load_project_context(
    workdir: Path,
    cfg: Config,
    settings: Settings,
    *,
    memory_stores: Sequence[FileMemoryStore] = (),
) -> ProjectContext:
    """Load a ProjectContext for a Web Studio workspace with its active trust and plugin policy."""
    return ProjectContext.load(
        workdir,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=list(memory_stores),
        trusted=not cfg.restrict_project,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
        memory_read_only=bool(cfg.restrict_project),
    )


def refresh_session_project(
    host: _CommandHost,
    managed: ManagedSession,
    *,
    preloaded: tuple[Config, Settings] | None = None,
) -> ProjectContext | None:
    """Reload a session's ProjectContext when workspace skills, plugins, or trust settings changed."""
    if preloaded is not None:
        cfg, settings = preloaded
    else:
        cfg, settings, _, _ = host.load_workspace_env_and_settings(managed.workdir)
    trusted = not cfg.restrict_project
    wanted_approved = tuple(
        sorted(
            {str(a).strip() for a in settings.approved_plugin_exec if str(a).strip()},
            key=str.casefold,
        )
    )
    proj = managed.agent.services.project
    stale = (
        proj is None
        or proj.trusted != trusted
        or proj.approved_plugin_exec != wanted_approved
        or proj.is_stale(
            skill_paths=settings.skill_paths,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
        )
    )
    if not stale:
        return proj
    stores = proj.memory_stores if proj is not None else ()
    fresh = load_project_context(managed.workdir, cfg, settings, memory_stores=stores)
    if not managed.running:
        managed.cfg = cfg
        managed.settings = settings
        managed.agent.use_project(fresh)
        agent_defs = load_agent_defs(managed.workdir, plugin_discovery=fresh.plugin_discovery)
        attach_subagents(managed.agent, max_turns=cfg.max_turns, defs=agent_defs)
    return fresh


def build_slash_catalog_from_project(
    host: _CommandHost,
    project_id: str,
    project: ProjectContext | None,
    *,
    tool_names: Iterable[str] | None,
    trusted: bool,
) -> dict[str, object]:
    """Assemble the serialized slash command and skill catalog payload for a project."""
    errors = list(project.errors) if project is not None else []
    if project is not None:
        host.project_skill_stamps[project_id] = project_skill_fingerprint(project)
    return {
        "projectId": project_id,
        "trusted": trusted,
        "commands": serialize_slash_commands(),
        "skills": serialize_project_skills(project, tool_names=tool_names),
        "errors": errors,
    }


def refresh_and_broadcast_skills(
    host: _CommandHost,
    project_id: str | None = None,
    *,
    force: bool = False,
) -> list[str]:
    """Scan target projects for Skill/Plugin/Instruction changes, reload idle sessions, and push WS updates."""
    if project_id is not None:
        entry = host.registry.get(project_id)
        targets = [entry] if entry is not None else []
    else:
        targets = host.registry.list_projects()

    changed_ids: list[str] = []
    for entry in targets:
        pid = entry.id
        workdir = Path(entry.path).resolve()
        if not workdir.is_dir():
            continue
        cfg, settings, _, _ = host.load_workspace_env_and_settings(workdir)
        preloaded_pair = (cfg, settings)
        loaded_sessions = host.loaded_sessions_for_project(pid)
        proj: ProjectContext | None = None
        tool_names: Iterable[str] | None = None
        for managed in loaded_sessions:
            session_preloaded = preloaded_pair if managed.workdir.resolve() == workdir else None
            refreshed = refresh_session_project(host, managed, preloaded=session_preloaded)
            if proj is None and refreshed is not None:
                proj = refreshed
                tool_names = managed.agent.scope.tools.names()
        if proj is None:
            proj = load_project_context(workdir, cfg, settings)
            tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()

        fp = project_skill_fingerprint(proj)
        prev_fp = host.project_skill_stamps.get(pid)
        host.project_skill_stamps[pid] = fp
        if force or (prev_fp is not None and prev_fp != fp):
            changed_ids.append(pid)
            payload = build_slash_catalog_from_project(
                host,
                pid,
                proj,
                tool_names=tool_names,
                trusted=bool(proj.trusted),
            )
            payload["serverTime"] = time.time()
            host.hub.broadcast("skills_updated", payload, droppable=False)
    return changed_ids


def slash_catalog_payload(
    host: _CommandHost,
    project_id: str,
    session_id: str | None = None,
) -> dict[str, object]:
    """Return built-in Web Studio slash commands and discoverable workspace Skills."""
    managed = host.get_loaded_session(project_id, session_id) if session_id else None
    if managed is not None:
        project = refresh_session_project(host, managed)
        tool_names = managed.agent.scope.tools.names()
        trusted = bool(project.trusted) if project is not None else not managed.cfg.restrict_project
        return build_slash_catalog_from_project(
            host,
            project_id,
            project,
            tool_names=tool_names,
            trusted=trusted,
        )
    entry = host.require_project(project_id)
    workdir = Path(entry.path).resolve()
    cfg, settings, _, _ = host.load_workspace_env_and_settings(workdir)
    project = load_project_context(workdir, cfg, settings)
    tool_names = default_tools(edit_reindent=cfg.edit_reindent).names()
    return build_slash_catalog_from_project(
        host,
        project_id,
        project,
        tool_names=tool_names,
        trusted=bool(project.trusted),
    )


def parse_slash_command_input(command: str, args: str = "") -> tuple[str, str]:
    """Normalize a Web Studio slash command name and its argument string."""
    cmd = command.strip().lower()
    if cmd and not cmd.startswith("/"):
        cmd = f"/{cmd}"
    return cmd, args.strip()


def _exec_skills_command(
    host: _CommandHost,
    project_id: str,
    session_id: str,
    query_text: str,
) -> dict[str, object]:
    managed = host.get_or_load_session(project_id, session_id)
    proj = refresh_session_project(host, managed)
    tool_names = managed.agent.scope.tools.names()
    skills = serialize_project_skills(proj, tool_names=tool_names)
    trusted = bool(proj.trusted) if proj is not None else not managed.cfg.restrict_project
    md = format_skills_markdown(skills, query=query_text, trusted=trusted)
    return {
        "ok": True,
        "command": "/skills",
        "title": "已載入的 Skills",
        "markdown": md,
        "skills": skills,
        "refreshSession": False,
    }


async def _exec_recap_command(
    host: _CommandHost,
    project_id: str,
    session_id: str,
    focus: str,
) -> dict[str, object]:
    managed = host.get_or_load_session(project_id, session_id)
    session = managed.agent.scope.session
    messages = list(session.messages)
    if not messages:
        return {
            "ok": True,
            "command": "/recap",
            "title": RECAP_TITLE,
            "markdown": "目前還沒有對話可以整理摘要。",
            "fallbackReason": "",
            "refreshSession": False,
        }
    tasks_store = managed.agent.services.tasks
    tasks = tasks_store.list() if tasks_store is not None else ()
    pool = managed.agent.services.model_pool
    model = managed.agent.scope.model
    recap = await build_recap(
        messages,
        tasks,
        pick_models(pool, model),
        ev.stream_text,
        focus,
        edit_tools=managed.agent.scope.tools.edit_names(),
    )
    return {
        "ok": True,
        "command": "/recap",
        "title": RECAP_TITLE,
        "markdown": recap.text,
        "fallbackReason": recap.fallback_reason,
        "refreshSession": False,
    }


async def _exec_compact_command(
    host: _CommandHost,
    project_id: str,
    session_id: str,
    extra: str,
) -> dict[str, object]:
    managed = host.get_or_load_session(project_id, session_id)
    host.ensure_controller_writable(managed)
    if managed.running or managed.stopping:
        raise RuntimeError("Session is already generating; stop it first before compacting.")
    session = managed.agent.scope.session
    if not session.messages:
        return {
            "ok": True,
            "command": "/compact",
            "title": "脈絡壓縮",
            "markdown": "目前還沒有對話可以壓縮。",
            "notice": "",
            "refreshSession": False,
        }
    managed.running = True
    notices: list[str] = []
    errors: list[str] = []
    done_event: ev.CompactionDone | None = None
    lock_ctx = session_turn_lock(session.path) if session.persist else contextlib.nullcontext()
    try:
        with lock_ctx:
            if session.persist:
                session.reload_from_disk()
            async for event in compact_now(managed.agent, extra=extra):
                if isinstance(event, COMPACT_EVENTS):
                    broadcast_runtime_event(host.hub, managed, event)
                if isinstance(event, ev.Notice) and event.text:
                    notices.append(event.text)
                elif isinstance(event, ev.Error) and event.message:
                    errors.append(event.message)
                elif isinstance(event, ev.CompactionDone):
                    done_event = event
            with contextlib.suppress(OSError):
                session.flush()
    finally:
        managed.running = False
        managed.touch()
        with contextlib.suppress(OSError):
            session.flush_pending_disk()
        broadcast_session_idle(host, managed, reason="compact", include_queued=False)
    return format_compact_slash_result(done_event, notices, errors)


async def execute_slash_command(
    host: _CommandHost,
    project_id: str,
    session_id: str,
    *,
    command: str,
    args: str = "",
) -> dict[str, object]:
    """Execute a server-side Web Studio slash command (`/skills`, `/recap`, `/compact`)."""
    cmd, cleaned_args = parse_slash_command_input(command, args)
    if cmd == "/skills":
        return _exec_skills_command(host, project_id, session_id, cleaned_args)
    if cmd == "/recap":
        return await _exec_recap_command(host, project_id, session_id, cleaned_args)
    if cmd == "/compact":
        return await _exec_compact_command(host, project_id, session_id, cleaned_args)
    raise ValueError(f"Unsupported server slash command: {cmd!r}")
