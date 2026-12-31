"""Zero-mock real-subprocess tests for the pure-stdlib LSP client, manager, LspQuery, and Edit hook."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from penna.tools import default_tools
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files.edit import edit_file
from penna.tools.lsp import (
    LSP_SERVER_SPECS,
    LspClient,
    LspManager,
    close_all_active_managers_sync,
    get_active_manager,
    get_or_create_manager,
    lsp_tools,
    resolve_server_command,
    unregister_active_manager,
)

# Real Python stdio LSP server using binary stdin/stdout Content-Length framing.
_FAKE_LSP_SERVER_CODE = textwrap.dedent(
    """\
    import json
    import os
    import sys
    import time

    MARKER_ERROR = "BROKEN_TOKEN"
    MARKER_WARN = "WARN_TOKEN"
    MARKER_CRASH = "CRASH_SERVER_NOW"
    MARKER_HANG = "HANG_REQUEST_NOW"
    MODE = "pull" if "--pull" in sys.argv[1:] else os.environ.get("PENNA_TEST_LSP_MODE", "push")

    def read_msg():
        content_length = None
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                return None
            line = raw.decode("ascii", errors="replace").strip()
            if not line:
                break
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "content-length":
                    content_length = int(v.strip())
        if content_length is None:
            return None
        body = sys.stdin.buffer.read(content_length)
        if len(body) != content_length:
            return None
        return json.loads(body.decode("utf-8"))

    def send_msg(payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii")
        sys.stdout.buffer.write(header + body)
        sys.stdout.buffer.flush()

    def build_diagnostics(text):
        diags = []
        for idx, line in enumerate(text.splitlines()):
            if MARKER_ERROR in line:
                col = line.index(MARKER_ERROR)
                diags.append({
                    "range": {
                        "start": {"line": idx, "character": col},
                        "end": {"line": idx, "character": col + len(MARKER_ERROR)},
                    },
                    "severity": 1,
                    "source": "test-lsp",
                    "code": "E999",
                    "message": "Undefined symbol BROKEN_TOKEN",
                })
            if "MANY_ERRORS" in line:
                for n in range(15):
                    diags.append({
                        "range": {
                            "start": {"line": idx, "character": n},
                            "end": {"line": idx, "character": n + 1},
                        },
                        "severity": 1,
                        "source": "test-lsp",
                        "code": f"E{n:03d}",
                        "message": f"Bulk error {n}",
                    })
            if MARKER_WARN in line:
                col = line.index(MARKER_WARN)
                diags.append({
                    "range": {
                        "start": {"line": idx, "character": col},
                        "end": {"line": idx, "character": col + len(MARKER_WARN)},
                    },
                    "severity": 2,
                    "source": "test-lsp",
                    "code": "W001",
                    "message": "Warning token found",
                })
        return diags

    docs = {}

    def publish_diags(uri, text):
        if MODE == "pull":
            return
        send_msg({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "diagnostics": build_diagnostics(text)},
        })

    def main():
        while True:
            msg = read_msg()
            if msg is None:
                return
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                caps = {
                    "textDocumentSync": 1,
                    "definitionProvider": True,
                    "referencesProvider": True,
                    "hoverProvider": True,
                    "documentSymbolProvider": True,
                }
                if MODE == "pull":
                    caps["diagnosticProvider"] = {"interFileDependencies": False, "workspaceDiagnostics": False}
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"capabilities": caps, "serverInfo": {"name": "test-lsp", "version": "1.0"}},
                })
            elif method == "initialized":
                # Emit a server->client request to verify client responds without hanging.
                send_msg({"jsonrpc": "2.0", "id": 9001, "method": "workspace/configuration", "params": {"items": []}})
            elif method == "textDocument/didOpen":
                td = params.get("textDocument") or {}
                uri = td.get("uri", "")
                text = td.get("text", "")
                docs[uri] = text
                if MARKER_CRASH in text:
                    sys.exit(2)
                publish_diags(uri, text)
            elif method == "textDocument/didChange":
                td = params.get("textDocument") or {}
                uri = td.get("uri", "")
                changes = params.get("contentChanges") or []
                text = changes[-1].get("text", "") if changes else ""
                docs[uri] = text
                if MARKER_CRASH in text:
                    sys.exit(2)
                if MARKER_HANG in text:
                    continue
                publish_diags(uri, text)
            elif method == "textDocument/definition":
                uri = (params.get("textDocument") or {}).get("uri", "")
                pos = params.get("position") or {}
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "uri": uri,
                        "range": {
                            "start": {"line": 0, "character": 4},
                            "end": {"line": 0, "character": 4 + max(1, pos.get("character", 0))},
                        },
                    },
                })
            elif method == "textDocument/references":
                uri = (params.get("textDocument") or {}).get("uri", "")
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": [
                        {"uri": uri, "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}}},
                        {"uri": uri, "range": {"start": {"line": 3, "character": 8}, "end": {"line": 3, "character": 11}}},
                    ],
                })
            elif method == "textDocument/hover":
                pos = params.get("position") or {}
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": {
                            "kind": "markdown",
                            "value": f"```python\\ndef add(a: int, b: int) -> int\\n```\\n(line={pos.get('line', 0) + 1})",
                        }
                    },
                })
            elif method == "textDocument/documentSymbol":
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": [
                        {
                            "name": "Greeter",
                            "kind": 5,
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 5, "character": 0}},
                            "selectionRange": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 13}},
                            "children": [
                                {
                                    "name": "greet",
                                    "kind": 6,
                                    "detail": "(self) -> str",
                                    "range": {"start": {"line": 1, "character": 4}, "end": {"line": 2, "character": 20}},
                                    "selectionRange": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 13}},
                                }
                            ],
                        }
                    ],
                })
            elif method == "textDocument/diagnostic":
                uri = (params.get("textDocument") or {}).get("uri", "")
                text = docs.get(uri, "")
                if MARKER_HANG in text:
                    time.sleep(5)
                send_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"kind": "full", "items": build_diagnostics(text)},
                })
            elif method == "shutdown":
                send_msg({"jsonrpc": "2.0", "id": req_id, "result": None})
            elif method == "exit":
                return
            elif req_id is not None:
                send_msg({"jsonrpc": "2.0", "id": req_id, "result": None})

    if __name__ == "__main__":
        main()
    """
)


def _write_server_script(tmp_path: Path) -> Path:
    script = tmp_path / "mini_lsp_server.py"
    script.write_text(_FAKE_LSP_SERVER_CODE, encoding="utf-8")
    return script


def test_h8_importing_penna_tools_keeps_lsp_lazy() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import sys, penna.tools; print('penna.tools.lsp' in sys.modules)"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=20,
    )
    assert proc.stdout.strip() == "False"


def test_default_tools_registers_eager_lsp_only_locally() -> None:
    local_reg = default_tools(is_remote=False)
    tool = local_reg.get("LspQuery")
    assert tool is not None
    assert tool.defer is False
    assert tool.read_only is True
    assert tool.kind == "read"
    local_names = {s["function"]["name"] for s in local_reg.schemas(include_deferred=False)}
    assert "LspQuery" in local_names
    assert "ToolSearch" not in local_names
    assert lsp_tools(defer=True)[0].defer is True

    remote_reg = default_tools(is_remote=True)
    assert remote_reg.get("LspQuery") is None


def test_lsp_server_specs_cover_core_languages() -> None:
    langs = {spec.language_id for spec in LSP_SERVER_SPECS}
    assert {"python", "typescript", "javascript", "go", "rust"} <= langs


def test_resolve_server_command_override_and_missing_extension(tmp_path: Path) -> None:
    script = _write_server_script(tmp_path)
    resolved = resolve_server_command(
        tmp_path / "sample.py",
        server_overrides={".py": [sys.executable, "-u", str(script)]},
    )
    assert resolved is not None
    spec, cmd = resolved
    assert spec.language_id == "python"
    assert cmd == (sys.executable, "-u", str(script))

    assert resolve_server_command(tmp_path / "notes.unknownext") is None


@pytest.mark.asyncio
async def test_lsp_lazy_start_all_actions_and_clean_shutdown(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    sample = workspace / "app.py"
    sample.write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n"
        "x = add(1, 2)\n"
        "y = BROKEN_TOKEN\n"
        "z = WARN_TOKEN\n",
        encoding="utf-8",
    )

    manager = LspManager(
        workspace,
        server_overrides={".py": [sys.executable, "-u", str(script)]},
    )
    ctx = ToolContext(workdir=workspace, agent_name="lead", jobs=JobManager(), lsp=manager)
    query_tool = lsp_tools(defer=True)[0]

    # Lazy: zero running servers before the first query.
    assert manager.active_languages() == ()
    assert manager.has_warm_server(sample) is False

    try:
        # 1. definition
        defn = await query_tool.run(
            {"action": "definition", "file_path": "app.py", "line": 4, "character": 5},
            ctx,
        )
        assert not defn.is_error
        assert "app.py:1:5" in defn.content
        assert manager.active_languages() == ("python",)
        assert manager.has_warm_server(sample) is True

        # 2. references
        refs = await query_tool.run(
            {"action": "references", "file_path": "app.py", "line": 1, "character": 5},
            ctx,
        )
        assert not refs.is_error
        assert "app.py:1:5" in refs.content
        assert "app.py:4:9" in refs.content

        # 3. hover
        hover = await query_tool.run(
            {"action": "hover", "file_path": "app.py", "line": 4, "character": 5},
            ctx,
        )
        assert not hover.is_error
        assert "def add(a: int, b: int) -> int" in hover.content
        assert "(line=4)" in hover.content

        # 4. diagnostics (push publishDiagnostics includes error + warning)
        diags = await query_tool.run(
            {"action": "diagnostics", "file_path": "app.py"},
            ctx,
        )
        assert not diags.is_error
        assert "[lsp diagnostics] app.py:5:5 error: Undefined symbol BROKEN_TOKEN" in diags.content
        assert "warning: Warning token found" in diags.content

        # 5. document_symbols (hierarchical)
        syms = await query_tool.run(
            {"action": "document_symbols", "file_path": "app.py"},
            ctx,
        )
        assert not syms.is_error
        assert "L1: class Greeter" in syms.content
        assert "  L2: method greet ((self) -> str)" in syms.content

        # Missing line validation for positional queries
        bad_pos = await query_tool.run({"action": "definition", "file_path": "app.py"}, ctx)
        assert bad_pos.is_error
        assert "1-based line" in bad_pos.content
    finally:
        await manager.close()
        assert manager.active_languages() == ()
        assert manager.has_warm_server(sample) is False


@pytest.mark.asyncio
async def test_lsp_rejects_outside_workspace_and_missing_server(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    unknown = workspace / "README.xyzlang"
    unknown.write_text("hello\n", encoding="utf-8")

    manager = LspManager(workspace)
    ctx = ToolContext(workdir=workspace, agent_name="lead", jobs=JobManager(), lsp=manager)
    query_tool = lsp_tools(defer=True)[0]

    try:
        out_escape = await query_tool.run(
            {"action": "document_symbols", "file_path": str(outside)},
            ctx,
        )
        assert out_escape.is_error
        assert "outside workspace" in out_escape.content

        out_missing = await query_tool.run(
            {"action": "document_symbols", "file_path": "README.xyzlang"},
            ctx,
        )
        assert not out_missing.is_error
        assert "No language server available" in out_missing.content
        assert "SymbolOutline" in out_missing.content
        assert "Grep" in out_missing.content
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_edit_file_appends_warm_post_edit_lsp_errors_and_caps_at_ten(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    target = workspace / "mod.py"
    target.write_text("value = 1\n", encoding="utf-8")

    manager = LspManager(
        workspace,
        server_overrides={".py": [sys.executable, "-u", str(script)]},
    )
    ctx = ToolContext(workdir=workspace, agent_name="lead", jobs=JobManager(), lsp=manager)

    try:
        # Cold edit stays a no-op (default auto_start_on_edit=False).
        cold_out = await asyncio.to_thread(
            edit_file,
            {"file_path": "mod.py", "old_string": "value = 1", "new_string": "value = BROKEN_TOKEN"},
            ctx,
        )
        assert cold_out.startswith("Edited mod.py (1 replacement(s))")
        assert "[lsp diagnostics]" not in cold_out
        assert manager.has_warm_server(target) is False

        # Warm the server via a real LSP query.
        await manager.query("document_symbols", "mod.py")
        assert manager.has_warm_server(target) is True

        # Warm edit returns error diagnostics only (warnings filtered out).
        warm_out = await asyncio.to_thread(
            edit_file,
            {
                "file_path": "mod.py",
                "old_string": "value = BROKEN_TOKEN",
                "new_string": "value = BROKEN_TOKEN\nwarn = WARN_TOKEN",
            },
            ctx,
        )
        assert warm_out.startswith("Edited mod.py (1 replacement(s))")
        assert "[lsp diagnostics] mod.py:1:9 error: Undefined symbol BROKEN_TOKEN [test-lsp E999]" in warm_out
        assert "WARN_TOKEN" not in warm_out.split("[lsp diagnostics]", 1)[1]

        # Error cap: 15 errors emitted by server are capped to top 10.
        capped_out = await asyncio.to_thread(
            edit_file,
            {
                "file_path": "mod.py",
                "old_string": "warn = WARN_TOKEN",
                "new_string": "bulk = MANY_ERRORS",
            },
            ctx,
        )
        lsp_lines = [ln for ln in capped_out.splitlines() if ln.startswith("[lsp diagnostics]")]
        assert len(lsp_lines) == 10
    finally:
        await manager.close()
        unregister_active_manager(workspace, manager)


@pytest.mark.asyncio
async def test_lsp_resilience_on_server_crash_and_timeout(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    target = workspace / "resilience.py"
    target.write_text("ok = 1\n", encoding="utf-8")

    manager = LspManager(
        workspace,
        server_overrides={".py": [sys.executable, "-u", str(script)]},
    )
    ctx = ToolContext(workdir=workspace, agent_name="lead", jobs=JobManager(), lsp=manager)

    try:
        await manager.query("document_symbols", "resilience.py")
        assert manager.has_warm_server(target) is True

        # Timeout case: edit succeeds cleanly with no LSP error lines.
        timeout_out = await asyncio.to_thread(
            edit_file,
            {"file_path": "resilience.py", "old_string": "ok = 1", "new_string": "ok = HANG_REQUEST_NOW"},
            ctx,
        )
        assert timeout_out.startswith("Edited resilience.py (1 replacement(s))")
        assert "[lsp diagnostics]" not in timeout_out

        # Crash case: server exits(2) mid-session; edit still succeeds and dead client is evicted.
        crash_out = await asyncio.to_thread(
            edit_file,
            {"file_path": "resilience.py", "old_string": "ok = HANG_REQUEST_NOW", "new_string": "ok = CRASH_SERVER_NOW"},
            ctx,
        )
        assert crash_out.startswith("Edited resilience.py (1 replacement(s))")
        assert "[lsp diagnostics]" not in crash_out
        assert manager.has_warm_server(target) is False

        # Manager recovers by lazily starting a fresh server after crash eviction.
        target.write_text("recovered = 1\n", encoding="utf-8")
        recovered = await manager.query("document_symbols", "resilience.py")
        assert "class Greeter" in recovered
        assert manager.has_warm_server(target) is True
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_lsp_idle_ttl_reaps_inactive_server(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    target = workspace / "idle.py"
    target.write_text("x = 1\n", encoding="utf-8")

    manager = LspManager(
        workspace,
        server_overrides={".py": [sys.executable, "-u", str(script)]},
        idle_ttl_s=0.15,
    )
    try:
        out = await manager.query("document_symbols", "idle.py")
        assert "class Greeter" in out
        assert manager.has_warm_server(target) is True
        await asyncio.sleep(0.35)
        assert manager.has_warm_server(target) is False
        assert manager.active_languages() == ()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_lsp_client_handles_pull_diagnostics_and_clean_eof(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    target = workspace / "pull.py"
    target.write_text("x = BROKEN_TOKEN\n", encoding="utf-8")

    client = LspClient([sys.executable, "-u", str(script), "--pull"], workspace, language_id="python")
    try:
        await client.start(timeout_s=5.0)
        assert client.supports_pull_diagnostics is True
        uri = target.as_uri()
        await client.sync_document(uri, "python", target.read_text(encoding="utf-8"))
        diags = await client.pull_diagnostics(uri, timeout_s=2.0)
        assert len(diags) == 1
        assert diags[0].severity == 1
        assert diags[0].message == "Undefined symbol BROKEN_TOKEN"
    finally:
        await client.close()
        assert client.is_alive is False


def _wait_pid_exit(pid: int, timeout_s: float = 3.0) -> bool:
    if os.name == "nt":
        import ctypes

        synchronize = 0x00100000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return True
        try:
            wait_res = kernel32.WaitForSingleObject(handle, int(timeout_s * 1000))
            return wait_res == 0
        finally:
            kernel32.CloseHandle(handle)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return True
        except ChildProcessError:
            return True
        except OSError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_close_all_active_managers_sync_terminates_live_server_and_clears_registry(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws_atexit"
    workspace.mkdir()
    script = _write_server_script(tmp_path)
    target = workspace / "live.py"
    target.write_text("x = 1\n", encoding="utf-8")

    manager = get_or_create_manager(workspace)
    manager._server_overrides[".py"] = (sys.executable, "-u", str(script))
    try:
        out = await manager.query("document_symbols", "live.py")
        assert "class Greeter" in out
        assert get_active_manager(workspace) is manager
        assert manager.has_warm_server(target) is True
        client = manager._servers["python"].client
        assert client._proc is not None
        pid = client._proc.pid

        closed = close_all_active_managers_sync()
        assert closed >= 1
        assert get_active_manager(workspace) is None
        assert manager.has_warm_server(target) is False
        assert client.is_alive is False
        assert _wait_pid_exit(pid, timeout_s=3.0) is True
    finally:
        await manager.close()
        unregister_active_manager(workspace, manager)
        await asyncio.sleep(0)
