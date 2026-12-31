"""On-demand pure-stdlib async JSON-RPC 2.0 LSP client, manager, and LspQuery tool."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import unquote, urlparse

from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils.path_safety import (
    is_secret_env_name,
    rel_path,
    resolve_path,
    validate_path_input,
)

LspAction = Literal["definition", "references", "hover", "diagnostics", "document_symbols"]

_VALID_ACTIONS: frozenset[str] = frozenset({
    "definition",
    "references",
    "hover",
    "diagnostics",
    "document_symbols",
})

_DEFAULT_IDLE_TTL_S = 300.0
_DEFAULT_QUERY_TIMEOUT_S = 5.0
_DEFAULT_EDIT_TIMEOUT_S = 0.3
_DEFAULT_MAX_EDIT_ERRORS = 10
_MAX_REFERENCES = 50
_MAX_DIAGNOSTICS_QUERY = 50
_MAX_HEADER_LINE_BYTES = 8 * 1024
_MAX_MESSAGE_BYTES = 16 * 1024 * 1024
_STDERR_TAIL_BYTES = 4 * 1024
_SHUTDOWN_TIMEOUT_S = 2.0
_TERMINATE_TIMEOUT_S = 1.0
_SYNC_TERMINATE_GRACE_S = 0.5

_SEVERITY_LABELS: dict[int, str] = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}

_SYMBOL_KIND_LABELS: dict[int, str] = {
    1: "file",
    2: "module",
    3: "namespace",
    4: "package",
    5: "class",
    6: "method",
    7: "property",
    8: "field",
    9: "constructor",
    10: "enum",
    11: "interface",
    12: "function",
    13: "variable",
    14: "constant",
    15: "string",
    16: "number",
    17: "boolean",
    18: "array",
    19: "object",
    20: "key",
    21: "null",
    22: "enum_member",
    23: "struct",
    24: "event",
    25: "operator",
    26: "type_parameter",
}


class LspError(RuntimeError):
    """Raised when an LSP server request fails, times out, or the server exits."""


@dataclass(frozen=True, slots=True)
class LspServerSpec:
    language_id: str
    extensions: tuple[str, ...]
    commands: tuple[tuple[str, ...], ...]


LSP_SERVER_SPECS: tuple[LspServerSpec, ...] = (
    LspServerSpec(
        language_id="python",
        extensions=(".py", ".pyi"),
        commands=(
            ("basedpyright-langserver", "--stdio"),
            ("pyright-langserver", "--stdio"),
            ("pylsp",),
        ),
    ),
    LspServerSpec(
        language_id="typescript",
        extensions=(".ts", ".tsx", ".mts", ".cts"),
        commands=(("typescript-language-server", "--stdio"),),
    ),
    LspServerSpec(
        language_id="javascript",
        extensions=(".js", ".jsx", ".mjs", ".cjs"),
        commands=(("typescript-language-server", "--stdio"),),
    ),
    LspServerSpec(
        language_id="go",
        extensions=(".go",),
        commands=(("gopls",),),
    ),
    LspServerSpec(
        language_id="rust",
        extensions=(".rs",),
        commands=(("rust-analyzer",),),
    ),
)

_SPEC_BY_EXT: dict[str, LspServerSpec] = {
    ext: spec for spec in LSP_SERVER_SPECS for ext in spec.extensions
}


@dataclass(frozen=True, slots=True)
class LspDiagnostic:
    path: str
    line: int
    character: int
    severity: int
    message: str
    source: str = ""
    code: str = ""


class LspProvider(Protocol):
    """Minimal contract used by Edit and LspQuery without coupling ToolContext to LspManager."""

    @property
    def auto_start_on_edit(self) -> bool: ...

    def has_warm_server(self, file_path: Path) -> bool: ...

    async def post_edit_diagnostics(
        self,
        file_path: Path,
        text: str,
        *,
        timeout_s: float = _DEFAULT_EDIT_TIMEOUT_S,
    ) -> list[LspDiagnostic]: ...

    def post_edit_diagnostics_sync(
        self,
        file_path: Path,
        text: str,
        *,
        timeout_s: float = _DEFAULT_EDIT_TIMEOUT_S,
    ) -> list[LspDiagnostic]: ...

    async def query(
        self,
        action: str,
        file_path: str,
        *,
        line: int | None = None,
        character: int | None = None,
        timeout_s: float = _DEFAULT_QUERY_TIMEOUT_S,
    ) -> str: ...

    async def close(self) -> None: ...


def _as_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return None


def _as_list(value: object) -> list[object] | None:
    return value if isinstance(value, list) else None


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    return default


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _normalize_uri(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "file":
        return uri
    decoded_path = unquote(parsed.path)
    if os.name == "nt" and len(decoded_path) >= 3 and decoded_path[0] == "/" and decoded_path[2] == ":":
        decoded_path = "/" + decoded_path[1].lower() + decoded_path[2:]
    return f"file://{parsed.netloc}{decoded_path}"


def _uri_to_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "file":
        return None
    decoded_path = unquote(parsed.path)
    if os.name == "nt" and len(decoded_path) >= 3 and decoded_path[0] == "/" and decoded_path[2] == ":":
        decoded_path = decoded_path[1:]
    return Path(decoded_path)


def _format_uri_location(uri: str, workspace_root: Path) -> str:
    p = _uri_to_path(uri)
    if p is None:
        return uri
    try:
        return rel_path(workspace_root.resolve(), p.resolve())
    except OSError:
        return p.as_posix()


def _parse_diagnostics(uri: str, raw_items: object, workspace_root: Path) -> list[LspDiagnostic]:
    items = _as_list(raw_items)
    if not items:
        return []
    display_path = _format_uri_location(uri, workspace_root)
    parsed: list[LspDiagnostic] = []
    for item in items:
        obj_item = _as_dict(item)
        if obj_item is None:
            continue
        rng = _as_dict(obj_item.get("range"))
        start = _as_dict(rng.get("start")) if rng is not None else None
        line_0 = _as_int(start.get("line"), 0) if start is not None else 0
        char_0 = _as_int(start.get("character"), 0) if start is not None else 0
        severity = _as_int(obj_item.get("severity"), 1)
        message = _as_str(obj_item.get("message")).strip()
        if not message:
            continue
        source = _as_str(obj_item.get("source")).strip()
        raw_code = obj_item.get("code")
        code = "" if raw_code is None else str(raw_code).strip()
        parsed.append(
            LspDiagnostic(
                path=display_path,
                line=max(1, line_0 + 1),
                character=max(1, char_0 + 1),
                severity=severity,
                message=message,
                source=source,
                code=code,
            )
        )
    return parsed


def format_lsp_diagnostics(diagnostics: Sequence[LspDiagnostic], workdir: Path) -> str:
    """Format LSP diagnostics as `[lsp diagnostics]` lines for Edit output."""
    if not diagnostics:
        return ""
    lines: list[str] = []
    resolved_root = workdir.resolve()
    for diag in diagnostics:
        display = diag.path
        if display and os.path.isabs(display):
            try:
                display = rel_path(resolved_root, Path(display).resolve())
            except OSError:
                pass
        sev = _SEVERITY_LABELS.get(diag.severity, f"sev{diag.severity}")
        suffix_parts: list[str] = []
        if diag.source:
            suffix_parts.append(diag.source)
        if diag.code:
            suffix_parts.append(diag.code)
        suffix = f" [{' '.join(suffix_parts)}]" if suffix_parts else ""
        lines.append(f"[lsp diagnostics] {display}:{diag.line}:{diag.character} {sev}: {diag.message}{suffix}")
    return "\n".join(lines)


def _format_locations(raw: object, workspace_root: Path, *, limit: int = _MAX_REFERENCES) -> str:
    entries: list[object]
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = [raw]
    else:
        return "(no locations found)"
    if not entries:
        return "(no locations found)"
    lines: list[str] = []
    for entry in entries[:limit]:
        loc = _as_dict(entry)
        if loc is None:
            continue
        uri = _as_str(loc.get("targetUri")) or _as_str(loc.get("uri"))
        rng = _as_dict(loc.get("targetSelectionRange")) or _as_dict(loc.get("range"))
        start = _as_dict(rng.get("start")) if rng is not None else None
        line_num = (_as_int(start.get("line"), 0) + 1) if start is not None else 1
        col_num = (_as_int(start.get("character"), 0) + 1) if start is not None else 1
        if uri:
            lines.append(f"{_format_uri_location(uri, workspace_root)}:{line_num}:{col_num}")
    if not lines:
        return "(no locations found)"
    if len(entries) > limit:
        lines.append(f"... ({len(entries) - limit} more locations omitted)")
    return "\n".join(lines)


def _extract_marked_text(item: object) -> str:
    if isinstance(item, str):
        return item.strip()
    obj_item = _as_dict(item)
    if obj_item is not None:
        return _as_str(obj_item.get("value")).strip()
    return ""


def _format_hover(raw: object) -> str:
    hover = _as_dict(raw)
    if hover is None:
        return "(no hover information)"
    contents = hover.get("contents")
    if isinstance(contents, list):
        parts = [txt for item in contents if (txt := _extract_marked_text(item))]
        return "\n\n".join(parts) if parts else "(no hover information)"
    text = _extract_marked_text(contents)
    return text if text else "(no hover information)"


def _format_document_symbols(raw: object) -> str:
    items = _as_list(raw)
    if not items:
        return "(no symbols found)"
    lines: list[str] = []

    def visit(item: object, depth: int) -> None:
        sym = _as_dict(item)
        if sym is None:
            return
        name = _as_str(sym.get("name"))
        if not name:
            return
        kind = _SYMBOL_KIND_LABELS.get(_as_int(sym.get("kind"), 0), "symbol")
        detail = _as_str(sym.get("detail")).strip()
        rng = _as_dict(sym.get("selectionRange")) or _as_dict(sym.get("range"))
        if rng is None:
            loc = _as_dict(sym.get("location"))
            rng = _as_dict(loc.get("range")) if loc is not None else None
        start = _as_dict(rng.get("start")) if rng is not None else None
        line_num = (_as_int(start.get("line"), 0) + 1) if start is not None else 1
        indent = "  " * depth
        detail_suffix = f" ({detail})" if detail else ""
        lines.append(f"{indent}L{line_num}: {kind} {name}{detail_suffix}")
        children = _as_list(sym.get("children"))
        if children:
            for child in children:
                visit(child, depth + 1)

    for top in items:
        visit(top, 0)
    return "\n".join(lines) if lines else "(no symbols found)"


def resolve_server_command(
    file_path: Path,
    *,
    server_overrides: Mapping[str, Sequence[str]] | None = None,
) -> tuple[LspServerSpec, tuple[str, ...]] | None:
    """Resolve the LSP spec and installed command argv for a file path."""
    ext = file_path.suffix.lower()
    spec = _SPEC_BY_EXT.get(ext)
    if server_overrides:
        override = server_overrides.get(ext)
        if override is None and spec is not None:
            override = server_overrides.get(spec.language_id)
        if override is not None:
            cmd = tuple(str(part) for part in override)
            if not cmd:
                return None
            if spec is None:
                lang = ext.lstrip(".") or "plaintext"
                spec = LspServerSpec(language_id=lang, extensions=(ext,), commands=(cmd,))
            return spec, cmd
    if spec is None:
        return None
    for candidate in spec.commands:
        if not candidate:
            continue
        exe = candidate[0]
        if shutil.which(exe) is not None:
            return spec, candidate
    return None


def _encode_message(payload: Mapping[str, object]) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


async def _read_message(reader: asyncio.StreamReader) -> dict[str, object] | None:
    content_length: int | None = None
    while True:
        raw_line = await reader.readline()
        if not raw_line:
            return None
        if len(raw_line) > _MAX_HEADER_LINE_BYTES:
            raise LspError("LSP header line exceeds maximum length")
        line = raw_line.decode("ascii", errors="replace").strip()
        if not line:
            break
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == "content-length":
            try:
                content_length = int(value.strip())
            except ValueError as err:
                raise LspError(f"Invalid Content-Length header: {value!r}") from err
    if content_length is None:
        raise LspError("Missing Content-Length header in LSP frame")
    if content_length < 0 or content_length > _MAX_MESSAGE_BYTES:
        raise LspError(f"Invalid LSP Content-Length: {content_length}")
    if content_length == 0:
        return {}
    body = await reader.readexactly(content_length)
    try:
        decoded: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise LspError(f"Malformed JSON in LSP frame: {err}") from err
    msg = _as_dict(decoded)
    if msg is None:
        raise LspError("LSP frame JSON payload must be an object")
    return msg


def _cancel_task_threadsafe(task: asyncio.Task[None]) -> None:
    """Cancel an asyncio task safely whether invoked on its loop thread or another thread."""
    if task.done():
        return
    try:
        loop = task.get_loop()
    except RuntimeError:
        return
    if loop.is_closed():
        return
    try:
        same_loop = asyncio.get_running_loop() is loop
    except RuntimeError:
        same_loop = False
    try:
        if same_loop:
            task.cancel()
        else:
            loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        return


class LspClient:
    """Async JSON-RPC 2.0 LSP client over stdio using Content-Length framing."""

    def __init__(self, command: Sequence[str], workspace_root: Path, *, language_id: str) -> None:
        self.command: tuple[str, ...] = tuple(command)
        self.workspace_root: Path = workspace_root.resolve()
        self.language_id: str = language_id
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._cancelled_tasks: list[asyncio.Task[None]] = []
        self._write_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[object]] = {}
        self._diagnostics: dict[str, list[LspDiagnostic]] = {}
        self._diag_seq: dict[str, int] = {}
        self._diag_events: dict[str, asyncio.Event] = {}
        self._doc_versions: dict[str, int] = {}
        self._doc_texts: dict[str, str] = {}
        self._stderr_tail = bytearray()
        self._supports_pull_diagnostics = False
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
        )

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @property
    def supports_pull_diagnostics(self) -> bool:
        return self._supports_pull_diagnostics

    def diagnostic_seq(self, uri: str) -> int:
        return self._diag_seq.get(_normalize_uri(uri), 0)

    def cached_diagnostics(self, uri: str) -> list[LspDiagnostic]:
        return list(self._diagnostics.get(_normalize_uri(uri), ()))

    async def start(self, *, timeout_s: float = _DEFAULT_QUERY_TIMEOUT_S) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace_root),
            )
        except OSError as err:
            self._closed = True
            raise LspError(f"Failed to start LSP server {self.command[0]!r}: {err}") from err
        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            root_uri = self.workspace_root.as_uri()
            init_params: dict[str, object] = {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "rootPath": str(self.workspace_root),
                "capabilities": {
                    "textDocument": {
                        "publishDiagnostics": {"relatedInformation": False},
                        "definition": {"dynamicRegistration": False},
                        "references": {"dynamicRegistration": False},
                        "hover": {"dynamicRegistration": False, "contentFormat": ["markdown", "plaintext"]},
                        "documentSymbol": {
                            "dynamicRegistration": False,
                            "hierarchicalDocumentSymbolSupport": True,
                        },
                        "diagnostic": {"dynamicRegistration": False},
                    },
                    "workspace": {"workspaceFolders": True},
                },
                "workspaceFolders": [{"uri": root_uri, "name": self.workspace_root.name or "workspace"}],
            }
            init_result = await self.request("initialize", init_params, timeout_s=timeout_s)
            init_dict = _as_dict(init_result)
            caps = _as_dict(init_dict.get("capabilities")) if init_dict is not None else None
            self._supports_pull_diagnostics = bool(caps is not None and caps.get("diagnosticProvider"))
            await self.notify("initialized", {})
        except (LspError, OSError, asyncio.CancelledError):
            await self.close()
            raise

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = await proc.stderr.read(1024)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > _STDERR_TAIL_BYTES:
                    del self._stderr_tail[: len(self._stderr_tail) - _STDERR_TAIL_BYTES]
        except (OSError, asyncio.CancelledError):
            return

    def _fail_all_pending(self, reason: str) -> None:
        self._closed = True
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(LspError(reason))
        for evt in self._diag_events.values():
            evt.set()

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                msg = await _read_message(proc.stdout)
                if msg is None:
                    break
                await self._dispatch_message(msg)
        except asyncio.CancelledError:
            return
        except (asyncio.IncompleteReadError, OSError, LspError) as err:
            tail = self._stderr_tail.decode("utf-8", errors="replace").strip()
            detail = f" ({tail})" if tail else ""
            self._fail_all_pending(f"LSP stream error: {err}{detail}")
            return
        tail = self._stderr_tail.decode("utf-8", errors="replace").strip()
        detail = f": {tail}" if tail else ""
        self._fail_all_pending(f"LSP server exited unexpectedly{detail}")

    async def _dispatch_message(self, msg: dict[str, object]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        method = _as_str(msg.get("method"))
        if has_id and method:
            # Server-to-client request: acknowledge cleanly so servers do not block.
            await self._send_raw({"jsonrpc": "2.0", "id": msg["id"], "result": None})
            return
        if has_id:
            req_id = _as_int(msg.get("id"), -1)
            fut = self._pending.pop(req_id, None)
            if fut is None or fut.done():
                return
            err = _as_dict(msg.get("error"))
            if err is not None:
                code = _as_int(err.get("code"), -1)
                message = _as_str(err.get("message"), "LSP error")
                fut.set_exception(LspError(f"LSP error {code}: {message}"))
            else:
                fut.set_result(msg.get("result"))
            return
        if method == "textDocument/publishDiagnostics":
            params = _as_dict(msg.get("params"))
            if params is None:
                return
            uri = _as_str(params.get("uri"))
            if not uri:
                return
            norm_uri = _normalize_uri(uri)
            self._diagnostics[norm_uri] = _parse_diagnostics(uri, params.get("diagnostics"), self.workspace_root)
            self._diag_seq[norm_uri] = self._diag_seq.get(norm_uri, 0) + 1
            evt = self._diag_events.get(norm_uri)
            if evt is not None:
                evt.set()

    async def _send_raw(self, payload: Mapping[str, object]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or self._closed:
            raise LspError("LSP server is not running")
        frame = _encode_message(payload)
        async with self._write_lock:
            try:
                proc.stdin.write(frame)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as err:
                self._fail_all_pending(f"LSP write failed: {err}")
                raise LspError(f"LSP write failed: {err}") from err

    async def notify(self, method: str, params: Mapping[str, object]) -> None:
        await self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout_s: float = _DEFAULT_QUERY_TIMEOUT_S,
    ) -> object:
        if not self.is_alive:
            raise LspError("LSP server is not running")
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[object] = loop.create_future()
        self._pending[req_id] = fut
        payload: dict[str, object] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._send_raw(payload)
        except (LspError, OSError, asyncio.CancelledError):
            self._pending.pop(req_id, None)
            raise
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as err:
            self._pending.pop(req_id, None)
            raise LspError(f"LSP request {method!r} timed out after {timeout_s:g}s") from err

    async def sync_document(self, uri: str, language_id: str, text: str) -> bool:
        """Send didOpen or didChange if text differs from the last synced version.

        Returns True when a notification was sent.
        """
        norm_uri = _normalize_uri(uri)
        prev_version = self._doc_versions.get(norm_uri)
        if prev_version is None:
            self._doc_versions[norm_uri] = 1
            self._doc_texts[norm_uri] = text
            await self.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": language_id,
                        "version": 1,
                        "text": text,
                    }
                },
            )
            return True
        if self._doc_texts.get(norm_uri) == text:
            return False
        next_version = prev_version + 1
        self._doc_versions[norm_uri] = next_version
        self._doc_texts[norm_uri] = text
        await self.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": next_version},
                "contentChanges": [{"text": text}],
            },
        )
        return True

    async def wait_for_diagnostics(
        self,
        uri: str,
        *,
        after_seq: int,
        timeout_s: float,
    ) -> tuple[bool, list[LspDiagnostic]]:
        """Wait for a publishDiagnostics notification newer than after_seq."""
        norm_uri = _normalize_uri(uri)
        if self._diag_seq.get(norm_uri, 0) > after_seq:
            return True, list(self._diagnostics.get(norm_uri, ()))
        if timeout_s <= 0 or not self.is_alive:
            return False, list(self._diagnostics.get(norm_uri, ()))
        evt = self._diag_events.get(norm_uri)
        if evt is None:
            evt = asyncio.Event()
            self._diag_events[norm_uri] = evt
        deadline = time.monotonic() + timeout_s
        while self._diag_seq.get(norm_uri, 0) <= after_seq and self.is_alive:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            evt.clear()
            if self._diag_seq.get(norm_uri, 0) > after_seq:
                break
            try:
                await asyncio.wait_for(evt.wait(), timeout=remaining)
            except TimeoutError:
                break
        fresh = self._diag_seq.get(norm_uri, 0) > after_seq
        return fresh, list(self._diagnostics.get(norm_uri, ()))

    async def pull_diagnostics(self, uri: str, *, timeout_s: float) -> list[LspDiagnostic]:
        result = await self.request(
            "textDocument/diagnostic",
            {"textDocument": {"uri": uri}},
            timeout_s=timeout_s,
        )
        report = _as_dict(result)
        if report is None:
            return []
        return _parse_diagnostics(uri, report.get("items"), self.workspace_root)

    async def close(self) -> None:
        """Gracefully shut down the LSP server and clean up subprocess handles."""
        async with self._close_lock:
            proc = self._proc
            if proc is None:
                self._closed = True
                await self._drain_cancelled_tasks()
                return
            if self.is_alive:
                try:
                    await self.request("shutdown", None, timeout_s=_SHUTDOWN_TIMEOUT_S)
                    await self.notify("exit", {})
                except (LspError, OSError):
                    pass
            self._fail_all_pending("LSP client closed")
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            await _stop_process(proc)
            for task in (self._reader_task, self._stderr_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self._reader_task = None
            self._stderr_task = None
            self._proc = None
            await self._drain_cancelled_tasks()

    async def _drain_cancelled_tasks(self) -> None:
        if not self._cancelled_tasks:
            return
        cancelled = list(self._cancelled_tasks)
        self._cancelled_tasks.clear()
        running = asyncio.get_running_loop()
        same_loop = [t for t in cancelled if not t.done() and t.get_loop() is running]
        if same_loop:
            await asyncio.gather(*same_loop, return_exceptions=True)

    def terminate_sync(self) -> None:
        """Best-effort synchronous child termination for interpreter exit (no event loop required)."""
        self._closed = True
        proc = self._proc
        self._proc = None
        reader_task = self._reader_task
        stderr_task = self._stderr_task
        self._reader_task = None
        self._stderr_task = None
        for task in (reader_task, stderr_task):
            if task is not None and not task.done():
                _cancel_task_threadsafe(task)
                self._cancelled_tasks.append(task)
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError):
                pass
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            return
        if os.name == "nt":
            return
        deadline = time.monotonic() + _SYNC_TERMINATE_GRACE_S
        while time.monotonic() < deadline:
            if proc.returncode is not None or _reap_pid_nonblocking(proc.pid):
                return
            try:
                os.kill(proc.pid, 0)
            except (ProcessLookupError, OSError):
                return
            time.sleep(0.02)
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            return
        reap_deadline = time.monotonic() + 0.3
        while time.monotonic() < reap_deadline:
            if _reap_pid_nonblocking(proc.pid):
                return
            time.sleep(0.02)


def _reap_pid_nonblocking(pid: int) -> bool:
    """Reap an exited POSIX child PID without blocking; return True if reaped or already gone."""
    if sys.platform == "win32":
        return False
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    except OSError:
        return False
    return waited_pid == pid


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_S)
        return
    except TimeoutError:
        pass
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_S)
        return
    except TimeoutError:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_S)
    except TimeoutError:
        pass


@dataclass(slots=True)
class _ManagedServer:
    client: LspClient
    command: tuple[str, ...]
    last_used: float


class LspManager:
    """Per-workspace lazy LSP server lifecycle manager with idle TTL shutdown.

    Post-edit diagnostics default to warm-only (`auto_start_on_edit=False`) so cold
    `Edit` calls incur 0ms server-boot overhead while active LSP sessions receive
    bounded error diagnostics immediately after edits.
    """

    def __init__(
        self,
        workspace_root: Path,
        *,
        server_overrides: Mapping[str, Sequence[str]] | None = None,
        idle_ttl_s: float = _DEFAULT_IDLE_TTL_S,
        auto_start_on_edit: bool = False,
        max_edit_errors: int = _DEFAULT_MAX_EDIT_ERRORS,
    ) -> None:
        self.workspace_root: Path = workspace_root.resolve()
        self._server_overrides: dict[str, tuple[str, ...]] = {
            k: tuple(str(part) for part in v) for k, v in (server_overrides or {}).items()
        }
        self.idle_ttl_s: float = max(0.0, float(idle_ttl_s))
        self._auto_start_on_edit: bool = bool(auto_start_on_edit)
        self.max_edit_errors: int = max(1, int(max_edit_errors))
        self._servers: dict[str, _ManagedServer] = {}
        self._lock = threading.Lock()
        self._reaper_task: asyncio.Task[None] | None = None
        self._cancelled_tasks: list[asyncio.Task[None]] = []

    @property
    def auto_start_on_edit(self) -> bool:
        return self._auto_start_on_edit

    def _language_id_for(self, file_path: Path) -> str | None:
        ext = file_path.suffix.lower()
        spec = _SPEC_BY_EXT.get(ext)
        if spec is not None:
            return spec.language_id
        if ext in self._server_overrides:
            return ext.lstrip(".") or "plaintext"
        return None

    def has_warm_server(self, file_path: Path) -> bool:
        """Return True if a live LSP server is already running for this file's language."""
        lang_id = self._language_id_for(file_path)
        if lang_id is None:
            return False
        with self._lock:
            entry = self._servers.get(lang_id)
            return entry is not None and entry.client.is_alive

    def active_languages(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(lang for lang, srv in self._servers.items() if srv.client.is_alive))

    def _ensure_reaper(self) -> None:
        if self.idle_ttl_s <= 0:
            return
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reaper_task = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        interval = max(0.05, min(30.0, self.idle_ttl_s / 2.0))
        try:
            while True:
                await asyncio.sleep(interval)
                await self.reap_idle()
                with self._lock:
                    if not self._servers:
                        return
        except asyncio.CancelledError:
            return

    async def reap_idle(self) -> int:
        """Shut down servers that have exceeded `idle_ttl_s`."""
        if self.idle_ttl_s <= 0:
            return 0
        now = time.monotonic()
        stale: list[LspClient] = []
        with self._lock:
            for lang_id, srv in list(self._servers.items()):
                if not srv.client.is_alive or (now - srv.last_used) >= self.idle_ttl_s:
                    stale.append(srv.client)
                    self._servers.pop(lang_id, None)
        for client in stale:
            await client.close()
        return len(stale)

    async def _evict(self, language_id: str, client: LspClient) -> None:
        with self._lock:
            current = self._servers.get(language_id)
            if current is not None and current.client is client:
                self._servers.pop(language_id, None)
        await client.close()

    async def _get_or_start(
        self,
        file_path: Path,
        *,
        timeout_s: float,
        start_if_missing: bool,
    ) -> tuple[LspServerSpec, LspClient] | None:
        await self.reap_idle()
        resolved = resolve_server_command(file_path, server_overrides=self._server_overrides)
        if resolved is None:
            return None
        spec, command = resolved
        with self._lock:
            existing = self._servers.get(spec.language_id)
            if existing is not None and existing.client.is_alive:
                existing.last_used = time.monotonic()
                return spec, existing.client
            if existing is not None:
                self._servers.pop(spec.language_id, None)
        if not start_if_missing:
            return None
        client = LspClient(command, self.workspace_root, language_id=spec.language_id)
        await client.start(timeout_s=timeout_s)
        with self._lock:
            self._servers[spec.language_id] = _ManagedServer(
                client=client,
                command=command,
                last_used=time.monotonic(),
            )
        self._ensure_reaper()
        return spec, client

    async def _collect_diagnostics(
        self,
        client: LspClient,
        uri: str,
        *,
        prev_seq: int,
        sent_change: bool,
        timeout_s: float,
    ) -> list[LspDiagnostic]:
        deadline = time.monotonic() + timeout_s
        if client.supports_pull_diagnostics and timeout_s > 0:
            try:
                return await client.pull_diagnostics(uri, timeout_s=max(0.05, deadline - time.monotonic()))
            except LspError:
                pass
        remaining = max(0.0, deadline - time.monotonic())
        if sent_change:
            fresh, diags = await client.wait_for_diagnostics(uri, after_seq=prev_seq, timeout_s=remaining)
            return diags if fresh else []
        if client.diagnostic_seq(uri) > 0:
            return client.cached_diagnostics(uri)
        _, diags = await client.wait_for_diagnostics(uri, after_seq=prev_seq, timeout_s=remaining)
        return diags

    async def post_edit_diagnostics(
        self,
        file_path: Path,
        text: str,
        *,
        timeout_s: float = _DEFAULT_EDIT_TIMEOUT_S,
    ) -> list[LspDiagnostic]:
        """Collect up to `max_edit_errors` error diagnostics after an edit.

        By default (`auto_start_on_edit=False`), this is a no-op unless the language
        server for `file_path` is already warm and running.
        """
        pair = await self._get_or_start(
            file_path,
            timeout_s=max(0.05, timeout_s),
            start_if_missing=self._auto_start_on_edit,
        )
        if pair is None:
            return []
        spec, client = pair
        uri = file_path.resolve().as_uri()
        prev_seq = client.diagnostic_seq(uri)
        try:
            sent = await client.sync_document(uri, spec.language_id, text)
            raw = await self._collect_diagnostics(
                client,
                uri,
                prev_seq=prev_seq,
                sent_change=sent,
                timeout_s=max(0.05, timeout_s),
            )
        except (LspError, OSError):
            if not client.is_alive:
                await self._evict(spec.language_id, client)
            return []
        with self._lock:
            srv = self._servers.get(spec.language_id)
            if srv is not None and srv.client is client:
                srv.last_used = time.monotonic()
        errors = [d for d in raw if d.severity == 1]
        return errors[: self.max_edit_errors]

    def post_edit_diagnostics_sync(
        self,
        file_path: Path,
        text: str,
        *,
        timeout_s: float = _DEFAULT_EDIT_TIMEOUT_S,
    ) -> list[LspDiagnostic]:
        """Thread-safe bridge allowing synchronous `edit_file` workers to query the LSP loop."""
        lang_id = self._language_id_for(file_path)
        if lang_id is None:
            return []
        with self._lock:
            entry = self._servers.get(lang_id)
            client = entry.client if entry is not None and entry.client.is_alive else None
        if client is None:
            return []
        loop = client.loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return []
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return []
        future = asyncio.run_coroutine_threadsafe(
            self.post_edit_diagnostics(file_path, text, timeout_s=timeout_s),
            loop,
        )
        try:
            return future.result(timeout=max(0.1, timeout_s + 0.5))
        except (concurrent.futures.TimeoutError, TimeoutError, OSError, RuntimeError, LspError):
            future.cancel()
            return []

    async def query(
        self,
        action: str,
        file_path: str,
        *,
        line: int | None = None,
        character: int | None = None,
        timeout_s: float = _DEFAULT_QUERY_TIMEOUT_S,
    ) -> str:
        """Execute a semantic LSP query inside `workspace_root`."""
        act = action.strip().lower()
        if act not in _VALID_ACTIONS:
            valid = ", ".join(sorted(_VALID_ACTIONS))
            return f"Error: unknown LSP action {action!r}. Expected one of: {valid}."
        if bad := validate_path_input(file_path):
            return f"Error: {bad}"
        try:
            resolved = resolve_path(self.workspace_root, file_path)
        except (OSError, ValueError) as err:
            return f"Error: {err}"
        if not resolved.is_relative_to(self.workspace_root):
            return f"Error: path {file_path!r} is outside workspace {self.workspace_root.as_posix()!r}."
        if is_secret_env_name(resolved.name):
            return f"Error: refusing to query secret env file {file_path!r} via LSP."
        if not resolved.exists():
            return f"Error: file not found: {file_path}"
        if not resolved.is_file():
            return f"Error: not a file: {file_path}"
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as err:
            return f"Error: failed to read {file_path}: {err}"

        try:
            pair = await self._get_or_start(resolved, timeout_s=timeout_s, start_if_missing=True)
        except LspError as err:
            return f"Error: {err}"
        if pair is None:
            ext = resolved.suffix.lower() or "(no extension)"
            spec = _SPEC_BY_EXT.get(ext)
            candidates = (
                ", ".join(" ".join(cmd) for cmd in spec.commands) if spec is not None else "none configured"
            )
            return (
                f"No language server available for {ext!r} files (candidates: {candidates}). "
                "Use SymbolOutline or Grep as a fallback."
            )

        spec, client = pair
        uri = resolved.as_uri()
        try:
            return await self._dispatch_query(
                spec,
                client,
                act,
                uri,
                text,
                line=line,
                character=character,
                timeout_s=timeout_s,
            )
        except LspError as err:
            if not client.is_alive:
                await self._evict(spec.language_id, client)
            return f"Error: {err}"

    async def _dispatch_query(
        self,
        spec: LspServerSpec,
        client: LspClient,
        action: str,
        uri: str,
        text: str,
        *,
        line: int | None,
        character: int | None,
        timeout_s: float,
    ) -> str:
        prev_seq = client.diagnostic_seq(uri)
        sent = await client.sync_document(uri, spec.language_id, text)
        with self._lock:
            srv = self._servers.get(spec.language_id)
            if srv is not None and srv.client is client:
                srv.last_used = time.monotonic()

        if action == "document_symbols":
            raw = await client.request(
                "textDocument/documentSymbol",
                {"textDocument": {"uri": uri}},
                timeout_s=timeout_s,
            )
            return _format_document_symbols(raw)

        if action == "diagnostics":
            diags = await self._collect_diagnostics(
                client,
                uri,
                prev_seq=prev_seq,
                sent_change=sent,
                timeout_s=min(timeout_s, 1.5),
            )
            if not diags:
                return "(no diagnostics)"
            shown = diags[:_MAX_DIAGNOSTICS_QUERY]
            out = format_lsp_diagnostics(shown, self.workspace_root)
            if len(diags) > _MAX_DIAGNOSTICS_QUERY:
                out += f"\n... ({len(diags) - _MAX_DIAGNOSTICS_QUERY} more diagnostics omitted)"
            return out

        if line is None or line < 1:
            return f"Error: action {action!r} requires a 1-based line number >= 1."
        char_1 = 1 if character is None else max(1, character)
        pos: dict[str, object] = {"line": line - 1, "character": char_1 - 1}

        if action == "definition":
            raw = await client.request(
                "textDocument/definition",
                {"textDocument": {"uri": uri}, "position": pos},
                timeout_s=timeout_s,
            )
            return _format_locations(raw, self.workspace_root)

        if action == "references":
            raw = await client.request(
                "textDocument/references",
                {
                    "textDocument": {"uri": uri},
                    "position": pos,
                    "context": {"includeDeclaration": True},
                },
                timeout_s=timeout_s,
            )
            return _format_locations(raw, self.workspace_root)

        raw = await client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": pos},
            timeout_s=timeout_s,
        )
        return _format_hover(raw)

    async def close(self) -> None:
        """Terminate all running language servers and cancel idle reaping."""
        unregister_active_manager(self.workspace_root, self)
        reaper = self._reaper_task
        self._reaper_task = None
        if reaper is not None and not reaper.done():
            reaper.cancel()
            try:
                await reaper
            except asyncio.CancelledError:
                pass
        with self._lock:
            clients = [srv.client for srv in self._servers.values()]
            self._servers.clear()
            cancelled = list(self._cancelled_tasks)
            self._cancelled_tasks.clear()
        for client in clients:
            await client.close()
        if cancelled:
            running = asyncio.get_running_loop()
            same_loop = [t for t in cancelled if not t.done() and t.get_loop() is running]
            if same_loop:
                await asyncio.gather(*same_loop, return_exceptions=True)

    def close_sync(self) -> int:
        """Best-effort synchronous shutdown of all warm servers in this manager."""
        unregister_active_manager(self.workspace_root, self)
        reaper = self._reaper_task
        self._reaper_task = None
        pending_cancelled: list[asyncio.Task[None]] = []
        if reaper is not None and not reaper.done():
            _cancel_task_threadsafe(reaper)
            pending_cancelled.append(reaper)
        with self._lock:
            clients = [srv.client for srv in self._servers.values()]
            self._servers.clear()
        for client in clients:
            client.terminate_sync()
            if client._cancelled_tasks:
                pending_cancelled.extend(client._cancelled_tasks)
                client._cancelled_tasks.clear()
        if pending_cancelled:
            with self._lock:
                self._cancelled_tasks.extend(pending_cancelled)
        return len(clients)


_ACTIVE_MANAGERS: dict[Path, LspManager] = {}
_ACTIVE_MANAGERS_LOCK = threading.Lock()


def close_all_active_managers_sync() -> int:
    """Synchronously terminate all live LSP server subprocesses across active managers."""
    with _ACTIVE_MANAGERS_LOCK:
        managers = list(_ACTIVE_MANAGERS.values())
        _ACTIVE_MANAGERS.clear()
    closed = 0
    for mgr in managers:
        closed += mgr.close_sync()
    return closed


atexit.register(close_all_active_managers_sync)


def get_active_manager(workspace_root: Path) -> LspManager | None:
    """Return an existing workspace-scoped LspManager without starting any server."""
    key = workspace_root.resolve()
    with _ACTIVE_MANAGERS_LOCK:
        return _ACTIVE_MANAGERS.get(key)


def get_or_create_manager(workspace_root: Path) -> LspManager:
    """Return or lazily register a workspace-scoped LspManager."""
    key = workspace_root.resolve()
    with _ACTIVE_MANAGERS_LOCK:
        existing = _ACTIVE_MANAGERS.get(key)
        if existing is not None:
            return existing
        created = LspManager(key)
        _ACTIVE_MANAGERS[key] = created
        return created


def unregister_active_manager(workspace_root: Path, manager: LspManager | None = None) -> None:
    key = workspace_root.resolve()
    with _ACTIVE_MANAGERS_LOCK:
        current = _ACTIVE_MANAGERS.get(key)
        if current is not None and (manager is None or current is manager):
            _ACTIVE_MANAGERS.pop(key, None)


def _lsp_manager_for(ctx: ToolContext) -> LspProvider:
    if ctx.lsp is not None:
        return ctx.lsp
    return get_or_create_manager(ctx.workdir)


async def _run_lsp_query(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
    if ctx.remote is not None:
        return ToolOutput(
            "Error: LspQuery is not supported on remote SSH targets in v1 (ADR 0011).",
            is_error=True,
        )
    action = str(args.get("action") or "").strip()
    file_path = str(args.get("file_path") or "").strip()
    if not action:
        return ToolOutput("Error: action is required", is_error=True)
    if not file_path:
        return ToolOutput("Error: file_path is required", is_error=True)
    raw_line = args.get("line")
    raw_char = args.get("character")
    line = int(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
    character = int(raw_char) if isinstance(raw_char, int) and not isinstance(raw_char, bool) else None
    raw_timeout = args.get("timeout_s")
    timeout_s = (
        max(0.1, min(30.0, float(raw_timeout)))
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool)
        else _DEFAULT_QUERY_TIMEOUT_S
    )
    manager = _lsp_manager_for(ctx)
    text = await manager.query(
        action,
        file_path,
        line=line,
        character=character,
        timeout_s=timeout_s,
    )
    return ToolOutput(text, is_error=text.startswith("Error:"))


def lsp_tools(*, defer: bool = False) -> list[Tool]:
    """Return the read-only LspQuery tool."""
    return [
        Tool(
            name="LspQuery",
            description=(
                "Query a live Language Server Protocol (LSP) server lazily started for the workspace "
                "(definition, references, hover, diagnostics, document_symbols). "
                "Line and character arguments are 1-based. Falls back with guidance to SymbolOutline/Grep "
                "when no language server is installed for the file extension."
            ),
            parameters=obj(
                {
                    "action": {
                        "type": "string",
                        "enum": sorted(_VALID_ACTIONS),
                        "description": "LSP query action to run.",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Source file path inside the workspace (relative or absolute).",
                    },
                    "line": {
                        "type": "integer",
                        "description": "1-based line number (required for definition, references, hover).",
                    },
                    "character": {
                        "type": "integer",
                        "description": "1-based column number (optional; defaults to 1).",
                    },
                    "timeout_s": {
                        "type": "number",
                        "description": "Query timeout in seconds (default 5.0, max 30.0).",
                    },
                },
                ["action", "file_path"],
            ),
            run=_run_lsp_query,
            kind="read",
            read_only=True,
            path_arg="file_path",
            defer=defer,
        )
    ]


__all__ = [
    "LSP_SERVER_SPECS",
    "LspAction",
    "LspClient",
    "LspDiagnostic",
    "LspError",
    "LspManager",
    "LspProvider",
    "LspServerSpec",
    "close_all_active_managers_sync",
    "format_lsp_diagnostics",
    "get_active_manager",
    "get_or_create_manager",
    "lsp_tools",
    "resolve_server_command",
    "unregister_active_manager",
]
