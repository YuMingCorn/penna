"""Slash command handler for browsing, reviewing, and exporting session Artifacts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from rich.text import Text

from penna.cli.commands.registry import (
    App,
    Result,
    active_screen,
    can_prompt,
    command,
)
from penna.cli.panels.artifact import (
    REVIEW_STATE_LABELS,
    ArtifactPanel,
    humanize_artifact_size,
)
from penna.cli.render import data_table, section
from penna.context.artifacts import (
    FORMAT_SPECS,
    ArtifactError,
    ArtifactRecord,
    ArtifactStore,
    resolve_session_artifacts_dir,
)
from penna.utils import events as ev
from penna.utils.attachments.codecs import image_dimensions
from penna.utils.path_safety import is_secret_env_name, validate_path_input
from penna.utils.temp_files import write_atomic

if TYPE_CHECKING:
    from penna.tools.remote import RemoteWriteResult

_SENSITIVE_SEGMENTS = frozenset({".git", ".ssh", ".aws", ".gnupg"})


@runtime_checkable
class _RemoteWriter(Protocol):
    canonical_uri: str
    cwd: str
    active_cwd: str

    async def write_file(
        self,
        path: str,
        data: bytes | str,
        *,
        create_parents: bool = True,
        expected_mtime: float | None = None,
        expected_sha256: str | None = None,
    ) -> RemoteWriteResult: ...


def _resolve_remote_writer(app: App) -> _RemoteWriter | None:
    scope = getattr(app.agent, "scope", None)
    scope_remote: object = getattr(scope, "remote", None) if scope is not None else None
    if isinstance(scope_remote, _RemoteWriter):
        return scope_remote
    services = getattr(app.agent, "services", None)
    svc_remote: object = getattr(services, "remote", None) if services is not None else None
    if isinstance(svc_remote, _RemoteWriter):
        return svc_remote
    if bool(getattr(app.agent, "is_remote", False)):
        agent_remote: object = getattr(app.agent, "remote", None)
        if isinstance(agent_remote, _RemoteWriter):
            return agent_remote
    return None


def _is_sensitive_export_target(rel_parts: tuple[str, ...], filename: str) -> bool:
    if is_secret_env_name(filename):
        return True
    for part in rel_parts:
        norm = part.rstrip(" .").lower()
        if norm in _SENSITIVE_SEGMENTS:
            return True
    return False


def _validate_local_export_path(workdir: Path, target_path: str) -> Path:
    err = validate_path_input(target_path)
    if err is not None:
        raise ValueError(f"不安全的匯出路徑：{err}")
    raw = target_path.strip()
    if not raw:
        raise ValueError("匯出路徑不可為空")
    root_resolved = workdir.resolve()
    candidate = Path(raw)
    dest = (candidate if candidate.is_absolute() else root_resolved / candidate).resolve()
    if not dest.is_relative_to(root_resolved):
        raise ValueError(f"匯出路徑必須位於工作區內：{workdir}")
    if dest == root_resolved:
        raise ValueError("匯出路徑不可指向工作區根目錄")
    rel = dest.relative_to(root_resolved)
    if _is_sensitive_export_target(rel.parts, dest.name):
        raise ValueError(f"禁止匯出覆寫敏感路徑：{rel.as_posix()}")
    if dest.exists() and dest.is_dir():
        raise ValueError(f"匯出路徑是資料夾：{rel.as_posix()}")
    return dest


def _validate_remote_export_path(target_path: str) -> str:
    err = validate_path_input(target_path)
    if err is not None:
        raise ValueError(f"不安全的遠端匯出路徑：{err}")
    raw = target_path.strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        raise ValueError("遠端匯出路徑必須為相對於遠端工作目錄的相對路徑")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError("遠端匯出路徑不可包含 '..'")
    if _is_sensitive_export_target(tuple(parts), parts[-1]):
        raise ValueError(f"禁止匯出覆寫遠端敏感路徑：{'/'.join(parts)}")
    return "/".join(parts)


def export_artifact_local(store: ArtifactStore, record: ArtifactRecord, workdir: Path, target_path: str) -> tuple[bool, str]:
    """Validate containment and atomically export an Artifact into the local workspace."""
    try:
        dest = _validate_local_export_path(workdir, target_path)
        loaded = store.read(record.id, version=record.version)
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(dest, loaded.raw_bytes)
    except (OSError, ValueError, ArtifactError) as exc:
        return False, str(exc)
    rel = dest.relative_to(workdir.resolve()).as_posix()
    return True, f"已匯出 {record.id} v{record.version} → {rel}"


async def export_artifact_remote(
    store: ArtifactStore,
    record: ArtifactRecord,
    remote: _RemoteWriter,
    target_path: str,
) -> tuple[bool, str]:
    """Validate path safety and export an Artifact to the active SSH Remote Target."""
    try:
        rel_posix = _validate_remote_export_path(target_path)
        loaded = store.read(record.id, version=record.version)
        await remote.write_file(rel_posix, loaded.raw_bytes, create_parents=True)
    except (OSError, ValueError, RuntimeError, ArtifactError) as exc:
        return False, str(exc)
    return True, f"已匯出 {record.id} v{record.version} → {remote.canonical_uri}:{rel_posix}"


def _emit_artifact_event(app: App, event: ev.Event) -> None:
    session = getattr(app.agent.scope, "session", None)
    record_fn = getattr(session, "record", None)
    if callable(record_fn):
        record_fn(event)
    renderer = getattr(app, "renderer", None)
    if renderer is not None and callable(getattr(renderer, "handle", None)):
        renderer.handle(event)


def _print_artifact_list(app: App, store: ArtifactStore) -> Result:
    c = app.console
    try:
        records = store.list_artifacts()
    except (OSError, ArtifactError) as exc:
        c.print(Text(f"無法讀取產出物：{exc}", style="red"))
        return Result(error=True)
    if not records:
        c.print(Text("此工作階段目前沒有產出物。", style="dim"))
        return Result()
    rows: list[list[str | Text]] = []
    for rec in records:
        label, _ = REVIEW_STATE_LABELS.get(rec.review_state, (rec.review_state, ""))
        style_map = {"pending_review": "yellow", "approved": "green", "changes_requested": "red"}
        pill = Text(label, style=style_map.get(rec.review_state, "dim")) if label else Text("—", style="dim")
        rows.append([
            rec.id,
            rec.title,
            f"{rec.kind}/{rec.format}",
            f"v{rec.version}",
            humanize_artifact_size(rec.size_bytes),
            pill,
        ])
    c.print(section(c, f"產出物（共 {len(records)} 筆）", data_table(["ID", "標題", "類型/格式", "版本", "大小", "狀態"], rows)))
    return Result()


def _print_artifact_detail(app: App, store: ArtifactStore, artifact_id: str) -> Result:
    c = app.console
    try:
        loaded = store.read(artifact_id)
    except (OSError, ArtifactError) as exc:
        c.print(Text(f"無法讀取產出物 {artifact_id!r}：{exc}", style="red"))
        return Result(error=True)
    rec = loaded.record
    if FORMAT_SPECS[rec.format].is_binary:
        dims = image_dimensions(loaded.raw_bytes, rec.mime)
        dim_str = f"{dims[0]} × {dims[1]} px" if (dims[0] is not None and dims[1] is not None) else "未知尺寸"
        c.print(
            Text(
                f"{rec.id} v{loaded.version} · {rec.title} ({rec.kind}/{rec.format}, {dim_str}, "
                f"{humanize_artifact_size(len(loaded.raw_bytes))})",
                style="bold",
            )
        )
        c.print(Text(f"檔案路徑：{loaded.path}", style="dim"))
        return Result()
    c.print(section(c, f"{rec.id} v{loaded.version} · {rec.title}", Text(loaded.text)))
    return Result()


def _build_artifact_panel(app: App, store: ArtifactStore, initial_id: str | None) -> ArtifactPanel:
    remote = _resolve_remote_writer(app)
    workdir = app.agent.scope.workdir
    session = getattr(app.agent.scope, "session", None)
    read_only = bool(getattr(session, "controller_read_only", False))
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if remote is not None:
        return ArtifactPanel(
            store,
            export_artifact=lambda rec, target: export_artifact_remote(store, rec, remote, target),
            emit_event=lambda e: _emit_artifact_event(app, e),
            initial_artifact_id=initial_id,
            loop=loop,
            read_only=read_only,
        )
    return ArtifactPanel(
        store,
        export_artifact=lambda rec, target: export_artifact_local(store, rec, workdir, target),
        emit_event=lambda e: _emit_artifact_event(app, e),
        initial_artifact_id=initial_id,
        loop=loop,
        read_only=read_only,
    )


@command(
    "/artifact",
    "[id]",
    "檢視、審閱與匯出工作階段產出物",
    "context",
    aliases=("/artifacts",),
)
async def cmd_artifact(app: App, args: str) -> Result | None:
    """Open the fullscreen Artifact modal or print artifact summaries in non-interactive mode."""
    session = app.agent.scope.session
    artifacts_dir = resolve_session_artifacts_dir(session)
    store = ArtifactStore(artifacts_dir)
    initial_id = args.strip() or None

    opener = getattr(app.input_layer, "open_panel", None)
    if opener is not None and can_prompt(app):
        panel = _build_artifact_panel(app, store, initial_id)
        if await opener(panel):
            screen = active_screen(app)
            if screen is not None:
                screen.invalidate_status()
            if panel.pending_feedback_prompt:
                return Result(run_prompt=panel.pending_feedback_prompt)
            return Result()

    if initial_id is not None:
        return _print_artifact_detail(app, store, initial_id)
    return _print_artifact_list(app, store)


__all__ = [
    "cmd_artifact",
    "export_artifact_local",
    "export_artifact_remote",
]
