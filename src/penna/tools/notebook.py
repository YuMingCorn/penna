"""Deferred NotebookEdit tool for cell-level editing of Jupyter (.ipynb) files locally and over Remote SSH."""

from __future__ import annotations

import asyncio
import json
import stat
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from penna.context.memory.store import content_sha256
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.documents import MAX_IPYNB_BYTES
from penna.tools.files.read import (
    file_read_digests,
    remember_mtime,
    remember_remote_state,
    remote_read_digests,
    stale_read,
)
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.path_safety import resolve_path, validate_path_input
from penna.utils.remote import normalize_remote_posix, validate_remote_posix_input
from penna.utils.temp_files import write_atomic

__all__ = [
    "CellType",
    "EditMode",
    "NotebookEditOutcome",
    "NotebookEditRequest",
    "apply_notebook_edit_bytes",
    "notebook_tools",
    "parse_notebook_edit_args",
    "validate_notebook_edit_args",
]

EditMode = Literal["replace", "insert", "delete"]
CellType = Literal["code", "markdown"]

_REMOTE_NOTEBOOK_MAX_BYTES = 16 * 1024 * 1024
_DEFAULT_JSON_INDENT = 2


@dataclass(frozen=True, slots=True)
class NotebookEditRequest:
    """Validated parameters for a single NotebookEdit operation."""

    notebook_path: str
    edit_mode: EditMode
    new_source: str | None
    cell_id: str | None
    cell_number: int | None
    cell_type: CellType | None


@dataclass(frozen=True, slots=True)
class NotebookEditOutcome:
    """Pure result of applying a NotebookEditRequest to raw notebook bytes."""

    encoded: bytes
    summary: str
    cell_index: int
    cell_id: str | None
    total_cells: int


def _parse_edit_mode(raw: object) -> tuple[EditMode | None, str]:
    if raw is None or raw == "replace":
        return "replace", ""
    if raw == "insert":
        return "insert", ""
    if raw == "delete":
        return "delete", ""
    return None, "Error: edit_mode must be 'replace', 'insert', or 'delete'"


def _parse_cell_type(raw: object) -> tuple[CellType | None, str]:
    if raw is None:
        return None, ""
    if raw == "code":
        return "code", ""
    if raw == "markdown":
        return "markdown", ""
    return None, "Error: cell_type must be 'code' or 'markdown'"


def _parse_cell_id(raw: object) -> tuple[str | None, str]:
    if raw is None:
        return None, ""
    if not isinstance(raw, str):
        return None, "Error: cell_id must be a string"
    if not raw:
        return None, ""
    return raw, ""


def _parse_cell_number(raw: object) -> tuple[int | None, str]:
    if raw is None:
        return None, ""
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, "Error: cell_number must be an integer"
    if raw < 0:
        return None, "Error: cell_number must be >= 0"
    return raw, ""


def parse_notebook_edit_args(args: Mapping[str, object]) -> NotebookEditRequest | str:
    """Validate raw tool arguments at the boundary and construct a NotebookEditRequest."""
    raw_path = args.get("notebook_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return "Error: notebook_path is required"
    if not raw_path.strip().lower().endswith(".ipynb"):
        return "Error: notebook_path must end with .ipynb"

    mode, mode_err = _parse_edit_mode(args.get("edit_mode"))
    if mode_err or mode is None:
        return mode_err

    cell_type, cell_type_err = _parse_cell_type(args.get("cell_type"))
    if cell_type_err:
        return cell_type_err

    cell_id, cell_id_err = _parse_cell_id(args.get("cell_id"))
    if cell_id_err:
        return cell_id_err

    cell_number, cell_num_err = _parse_cell_number(args.get("cell_number"))
    if cell_num_err:
        return cell_num_err

    raw_source = args.get("new_source")
    new_source: str | None = None
    if mode in ("replace", "insert"):
        if not isinstance(raw_source, str):
            return f"Error: new_source is required for edit_mode={mode!r}"
        new_source = raw_source

    if mode == "insert" and cell_type is None:
        return "Error: cell_type ('code' or 'markdown') is required for edit_mode='insert'"

    if mode in ("replace", "delete") and cell_id is None and cell_number is None:
        return f"Error: either cell_id or cell_number is required for edit_mode={mode!r}"

    return NotebookEditRequest(
        notebook_path=raw_path,
        edit_mode=mode,
        new_source=new_source,
        cell_id=cell_id,
        cell_number=cell_number,
        cell_type=cell_type,
    )


def validate_notebook_edit_args(args: Mapping[str, object]) -> str | None:
    """Tool-level argument validator returning an error message or None."""
    parsed = parse_notebook_edit_args(args)
    return parsed if isinstance(parsed, str) else None


def _detect_json_style(text: str) -> tuple[int | str, str]:
    trailing = "\n" if text.endswith("\n") else ""
    saw_open_brace = False
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if not stripped:
            continue
        if not saw_open_brace:
            if stripped.startswith("{"):
                saw_open_brace = True
            continue
        leading = line[: len(line) - len(stripped)]
        if not leading:
            continue
        if set(leading) == {" "}:
            return len(leading), trailing
        return leading, trailing
    return _DEFAULT_JSON_INDENT, trailing


def _format_source_lines(new_source: str) -> list[str]:
    if not new_source:
        return []
    normalized = new_source.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.splitlines(keepends=True)


def _load_notebook_dict(text: str) -> tuple[dict[str, object], list[dict[str, object]]] | str:
    try:
        raw_obj: object = json.loads(text)
    except json.JSONDecodeError as err:
        return f"Error: invalid .ipynb JSON at line {err.lineno}, col {err.colno}: {err.msg}"
    if not isinstance(raw_obj, dict):
        return "Error: invalid .ipynb JSON: root must be a JSON object"
    notebook: dict[str, object] = {}
    for key, val in raw_obj.items():
        if not isinstance(key, str):
            return "Error: invalid .ipynb JSON: root keys must be strings"
        notebook[key] = val

    raw_cells = notebook.get("cells")
    if not isinstance(raw_cells, list):
        return "Error: invalid .ipynb JSON: 'cells' must be a list"
    cells: list[dict[str, object]] = []
    for idx, item in enumerate(raw_cells):
        if not isinstance(item, dict):
            return f"Error: invalid .ipynb JSON: cell {idx} must be a JSON object"
        cell_dict: dict[str, object] = {}
        for ck, cv in item.items():
            if not isinstance(ck, str):
                return f"Error: invalid .ipynb JSON: cell {idx} keys must be strings"
            cell_dict[ck] = cv
        cells.append(cell_dict)
    notebook["cells"] = cells
    return notebook, cells


def _find_cell_by_id(cells: list[dict[str, object]], cell_id: str) -> int | None:
    for idx, cell in enumerate(cells):
        if cell.get("id") == cell_id:
            return idx
    return None


def _resolve_target_index(
    cells: list[dict[str, object]],
    req: NotebookEditRequest,
) -> tuple[int | None, str]:
    if req.cell_id is not None:
        found = _find_cell_by_id(cells, req.cell_id)
        if found is None:
            return None, f"Error: cell with id={req.cell_id!r} not found in notebook (total cells: {len(cells)})"
        return found, ""
    if req.cell_number is not None:
        if req.cell_number < 0 or req.cell_number >= len(cells):
            return None, f"Error: cell_number {req.cell_number} out of range (notebook has {len(cells)} cell(s))"
        return req.cell_number, ""
    if req.edit_mode == "insert":
        return None, ""
    return None, f"Error: either cell_id or cell_number is required for edit_mode={req.edit_mode!r}"


def _should_generate_cell_id(
    notebook: Mapping[str, object],
    cells: list[dict[str, object]],
) -> bool:
    nbformat = notebook.get("nbformat")
    nbformat_minor = notebook.get("nbformat_minor")
    if (
        isinstance(nbformat, int)
        and not isinstance(nbformat, bool)
        and isinstance(nbformat_minor, int)
        and not isinstance(nbformat_minor, bool)
        and (nbformat, nbformat_minor) >= (4, 5)
    ):
        return True
    return any("id" in cell for cell in cells)


def _generate_unique_cell_id(cells: list[dict[str, object]]) -> str:
    existing = {cid for cell in cells if isinstance((cid := cell.get("id")), str)}
    while True:
        candidate = uuid.uuid4().hex[:8]
        if candidate not in existing:
            return candidate


def _apply_replace(
    cells: list[dict[str, object]],
    target_idx: int,
    req: NotebookEditRequest,
) -> tuple[str, int, str | None]:
    cell = cells[target_idx]
    old_type = cell.get("cell_type")
    resolved_type = req.cell_type if req.cell_type is not None else (
        old_type if isinstance(old_type, str) else "code"
    )
    cell["cell_type"] = resolved_type
    cell["source"] = _format_source_lines(req.new_source or "")
    if resolved_type == "code":
        cell["outputs"] = []
        cell["execution_count"] = None
    elif resolved_type == "markdown":
        cell.pop("outputs", None)
        cell.pop("execution_count", None)
    raw_id = cell.get("id")
    cell_id = raw_id if isinstance(raw_id, str) else None
    id_label = cell_id if cell_id is not None else "(none)"
    summary = (
        f"Replaced cell {target_idx} ({resolved_type}, id={id_label}) "
        f"in {req.notebook_path} (total cells: {len(cells)})"
    )
    return summary, target_idx, cell_id


def _apply_insert(
    notebook: Mapping[str, object],
    cells: list[dict[str, object]],
    target_idx: int | None,
    req: NotebookEditRequest,
) -> tuple[str, int, str | None]:
    insert_idx = 0 if target_idx is None else target_idx + 1
    cell_type = req.cell_type or "code"
    new_cell: dict[str, object] = {}
    new_cell_id: str | None = None
    if _should_generate_cell_id(notebook, cells):
        new_cell_id = _generate_unique_cell_id(cells)
        new_cell["id"] = new_cell_id
    new_cell["cell_type"] = cell_type
    new_cell["metadata"] = {}
    if cell_type == "code":
        new_cell["execution_count"] = None
        new_cell["outputs"] = []
    new_cell["source"] = _format_source_lines(req.new_source or "")
    cells.insert(insert_idx, new_cell)
    id_label = new_cell_id if new_cell_id is not None else "(none)"
    summary = (
        f"Inserted {cell_type} cell at index {insert_idx} (id={id_label}) "
        f"in {req.notebook_path} (total cells: {len(cells)})"
    )
    return summary, insert_idx, new_cell_id


def _apply_delete(
    cells: list[dict[str, object]],
    target_idx: int,
    req: NotebookEditRequest,
) -> tuple[str, int, str | None]:
    removed = cells.pop(target_idx)
    raw_type = removed.get("cell_type")
    removed_type = raw_type if isinstance(raw_type, str) else "unknown"
    raw_id = removed.get("id")
    removed_id = raw_id if isinstance(raw_id, str) else None
    id_label = removed_id if removed_id is not None else "(none)"
    summary = (
        f"Deleted cell {target_idx} ({removed_type}, id={id_label}) "
        f"from {req.notebook_path} (total cells: {len(cells)})"
    )
    return summary, target_idx, removed_id


def _serialize_and_verify(
    notebook: Mapping[str, object],
    indent: int | str,
    trailing: str,
) -> bytes | str:
    try:
        serialized = json.dumps(notebook, indent=indent, ensure_ascii=False) + trailing
        reloaded: object = json.loads(serialized)
    except (TypeError, ValueError) as err:
        return f"Error: failed to serialize edited notebook JSON: {err}"
    if not isinstance(reloaded, dict) or not isinstance(reloaded.get("cells"), list):
        return "Error: serialized notebook failed JSON structure validation"
    return serialized.encode("utf-8")


def apply_notebook_edit_bytes(
    raw_bytes: bytes,
    req: NotebookEditRequest,
) -> NotebookEditOutcome | str:
    """Purely parse, mutate, and re-serialize raw .ipynb bytes for a validated request."""
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        return f"Error: notebook is not valid UTF-8: {err}"

    indent, trailing = _detect_json_style(text)
    loaded = _load_notebook_dict(text)
    if isinstance(loaded, str):
        return loaded
    notebook, cells = loaded

    target_idx, target_err = _resolve_target_index(cells, req)
    if target_err:
        return target_err

    if req.edit_mode == "replace":
        if target_idx is None:
            return "Error: either cell_id or cell_number is required for edit_mode='replace'"
        summary, op_idx, op_id = _apply_replace(cells, target_idx, req)
    elif req.edit_mode == "insert":
        summary, op_idx, op_id = _apply_insert(notebook, cells, target_idx, req)
    else:
        if target_idx is None:
            return "Error: either cell_id or cell_number is required for edit_mode='delete'"
        summary, op_idx, op_id = _apply_delete(cells, target_idx, req)

    encoded = _serialize_and_verify(notebook, indent, trailing)
    if isinstance(encoded, str):
        return encoded

    return NotebookEditOutcome(
        encoded=encoded,
        summary=summary,
        cell_index=op_idx,
        cell_id=op_id,
        total_cells=len(cells),
    )


def _edit_notebook_local(args: Mapping[str, object], ctx: ToolContext) -> ToolOutput:
    req = parse_notebook_edit_args(args)
    if isinstance(req, str):
        return ToolOutput(req, is_error=True)
    if bad := validate_path_input(req.notebook_path):
        return ToolOutput(f"Error: {bad}", is_error=True)
    try:
        p = resolve_path(ctx.workdir, req.notebook_path)
    except (OSError, ValueError) as err:
        return ToolOutput(f"Error: {err}", is_error=True)
    try:
        st = p.stat()
    except FileNotFoundError:
        return ToolOutput(f"Error: notebook not found: {req.notebook_path}", is_error=True)
    except OSError as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    if stat.S_ISDIR(st.st_mode):
        return ToolOutput(f"Error: {req.notebook_path} is a directory", is_error=True)
    if not stat.S_ISREG(st.st_mode):
        return ToolOutput(f"Error: {req.notebook_path} is not a regular file", is_error=True)
    if st.st_size > MAX_IPYNB_BYTES:
        return ToolOutput(
            f"Error: .ipynb file is too large ({st.st_size:,} bytes; limit {MAX_IPYNB_BYTES:,} bytes)",
            is_error=True,
        )

    resolved = p.resolve()
    expected = file_read_digests(ctx).get(resolved)
    if resolved not in ctx.read_mtimes or expected is None:
        return ToolOutput(
            "Error: Read the notebook before editing it with NotebookEdit.",
            is_error=True,
        )

    try:
        raw_bytes = p.read_bytes()
    except OSError as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    current_digest = content_sha256(raw_bytes)
    if stale := stale_read(
        ctx,
        p,
        "NotebookEdit",
        raw_bytes=raw_bytes,
        resolved=resolved,
        digest=current_digest,
        stat_result=st,
    ):
        return ToolOutput(stale, is_error=True)
    if current_digest != expected:
        return ToolOutput(
            "Error: notebook was modified externally since last Read (SHA-256 mismatch); "
            "please Read it again before editing with NotebookEdit.",
            is_error=True,
        )

    outcome = apply_notebook_edit_bytes(raw_bytes, req)
    if isinstance(outcome, str):
        return ToolOutput(outcome, is_error=True)
    if len(outcome.encoded) > MAX_IPYNB_BYTES:
        return ToolOutput(
            f"Error: edited .ipynb file exceeds size limit ({MAX_IPYNB_BYTES:,} bytes)",
            is_error=True,
        )

    try:
        write_atomic(p, outcome.encoded)
    except OSError as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    new_digest = content_sha256(outcome.encoded)
    remember_mtime(ctx, p, raw_bytes=outcome.encoded, resolved=resolved, digest=new_digest)
    file_read_digests(ctx)[resolved] = new_digest
    return ToolOutput(outcome.summary)


async def _edit_notebook_remote(args: Mapping[str, object], ctx: ToolContext) -> ToolOutput:
    req = parse_notebook_edit_args(args)
    if isinstance(req, str):
        return ToolOutput(req, is_error=True)
    if bad := validate_remote_posix_input(req.notebook_path):
        return ToolOutput(f"Error: {bad}", is_error=True)
    remote = ctx.remote
    if remote is None:
        return ToolOutput("Error: remote workspace is not configured", is_error=True)

    try:
        info = await remote.ensure_connected()
        target_posix = normalize_remote_posix(remote.active_cwd, req.notebook_path, home=info.home)
        read_res = await remote.read_file(target_posix, max_bytes=_REMOTE_NOTEBOOK_MAX_BYTES)
    except (RemoteConnectionError, RemoteRpcError, ValueError) as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    if read_res.is_dir:
        return ToolOutput(f"Error: {req.notebook_path} is a directory", is_error=True)
    if read_res.too_large or read_res.data is None:
        return ToolOutput(
            f"Error: {req.notebook_path} is {read_res.size:,} bytes; "
            f"this tool handles remote notebooks up to {_REMOTE_NOTEBOOK_MAX_BYTES:,} bytes.",
            is_error=True,
        )

    digests = remote_read_digests(ctx)
    expected_sha = digests.get(read_res.resolved) or digests.get(target_posix)
    if not expected_sha:
        return ToolOutput(
            "Error: Read the notebook before editing it with NotebookEdit.",
            is_error=True,
        )

    actual_sha = read_res.sha256 or content_sha256(read_res.data)
    if actual_sha != expected_sha:
        return ToolOutput(
            "Error: notebook was modified externally since last Read (SHA-256 mismatch); "
            "please Read it again before editing with NotebookEdit.",
            is_error=True,
        )

    outcome = apply_notebook_edit_bytes(read_res.data, req)
    if isinstance(outcome, str):
        return ToolOutput(outcome, is_error=True)
    if len(outcome.encoded) > _REMOTE_NOTEBOOK_MAX_BYTES:
        return ToolOutput(
            f"Error: edited {req.notebook_path} is {len(outcome.encoded):,} bytes; "
            f"this tool handles remote notebooks up to {_REMOTE_NOTEBOOK_MAX_BYTES:,} bytes.",
            is_error=True,
        )

    try:
        write_res = await remote.write_file(
            read_res.resolved,
            outcome.encoded,
            create_parents=False,
            expected_sha256=expected_sha,
        )
    except RemoteRpcError as err:
        if err.code == "stale_file":
            return ToolOutput(
                "Error: notebook was modified externally since last Read (SHA-256 mismatch); "
                "please Read it again before editing with NotebookEdit.",
                is_error=True,
            )
        return ToolOutput(f"Error: {err}", is_error=True)
    except RemoteConnectionError as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    new_digest = write_res.sha256 or content_sha256(outcome.encoded)
    remember_remote_state(ctx, write_res.resolved, write_res.mtime, new_digest)
    if target_posix != write_res.resolved and target_posix in digests:
        digests[target_posix] = new_digest
    return ToolOutput(outcome.summary)


def _dispatch_notebook_tool(
    local_fn: Callable[[dict[str, object], ToolContext], ToolOutput],
    remote_fn: Callable[[dict[str, object], ToolContext], Awaitable[ToolOutput]],
) -> Callable[[dict[str, object], ToolContext], Awaitable[ToolOutput]]:
    async def run(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
        if ctx.remote is not None:
            return await remote_fn(args, ctx)
        return await asyncio.to_thread(local_fn, args, ctx)

    setattr(run, "sync_fn", local_fn)
    return run


def notebook_tools(*, defer: bool = True) -> list[Tool]:
    """Build the deferred NotebookEdit tool for local and remote SSH workspaces."""
    return [
        Tool(
            name="NotebookEdit",
            description=(
                "Edit cells in a Jupyter notebook (.ipynb) by replacing, inserting, or deleting a cell. "
                "Read the notebook first before editing. Target cells by cell_id (preferred) or 0-based "
                "cell_number (fallback for legacy nbformat <= 4.4). For edit_mode='insert', omitting both "
                "cell_id and cell_number inserts at the top (index 0); specifying a target inserts immediately "
                "after that cell. Preserves notebook metadata, indentation, and trailing newline."
            ),
            parameters=obj(
                {
                    "notebook_path": {
                        "type": "string",
                        "description": "Workspace-relative or absolute path to the .ipynb file.",
                    },
                    "new_source": {
                        "type": "string",
                        "description": "New source text for the cell (required for 'replace' and 'insert').",
                    },
                    "cell_id": {
                        "type": "string",
                        "description": "Target cell ID (primary selector).",
                    },
                    "cell_number": {
                        "type": "integer",
                        "description": "0-based cell index fallback when cell_id is omitted.",
                    },
                    "cell_type": {
                        "type": "string",
                        "enum": ["code", "markdown"],
                        "description": "Cell type ('code' or 'markdown'). Required for 'insert'; optional for 'replace'.",
                    },
                    "edit_mode": {
                        "type": "string",
                        "enum": ["replace", "insert", "delete"],
                        "description": "Edit operation: 'replace' (default), 'insert', or 'delete'.",
                    },
                },
                ["notebook_path"],
            ),
            run=_dispatch_notebook_tool(_edit_notebook_local, _edit_notebook_remote),
            kind="edit",
            read_only=False,
            path_arg="notebook_path",
            defer=defer,
            validate_args=validate_notebook_edit_args,
        ),
    ]
