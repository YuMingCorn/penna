"""Live end-to-end dogfood suite for Penna TUI, CLI, Read tool, overflow calibration, and Tier-1 routing.

Runs real Penna subprocesses (fullscreen PTY/ConPTY via ``tests.terminal.driver`` and ``penna -p``),
plus a real ``ModelPool`` hitting local loopback HTTP OpenAI SSE servers. Zero mocks of Penna runtime or TUI.

Usage:
    uv run python scripts/dogfood/dogfood_tui.py [--out-dir DIR] [1 2 3 4 5]
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tests.terminal.driver import TerminalSession
from tests.terminal.keys import DOWN, ENTER, ESC

from penna.context.config import sanitize_path_key
from penna.model.endpoint import SlotReservation
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.utils.gitroot import git_repo_root


def _default_out_dir() -> Path:
    return Path(tempfile.gettempdir()) / "penna-dogfood" / "tui"


# ---------------------------------------------------------------------------
# Helpers: isolated env & real loopback OpenAI SSE server
# ---------------------------------------------------------------------------


def make_env(
    home: Path,
    base_url: str,
    *,
    model: str = "dogfood-model",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_"))
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home),
        AGENT_MODEL=model,
        OPENAI_BASE_URL=base_url,
        OPENAI_API_KEY="local-dogfood-key",
        PYTHONUTF8="1",
        TERM="xterm-256color",
    )
    if extra:
        env.update(extra)
    return env


def sse_chunk(
    content: str = "",
    *,
    tool_calls: list[dict[str, object]] | None = None,
    finish_reason: str | None = None,
    model: str = "dogfood-model",
) -> bytes:
    delta: dict[str, object] = {}
    if content:
        delta["content"] = content
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    payload = {
        "id": "chatcmpl-dogfood",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def sse_text_chunks(
    text: str,
    *,
    model: str = "dogfood-model",
    chunk_size: int = 12,
    delay_s: float = 0.0,
) -> list[tuple[bytes, float]]:
    out: list[tuple[bytes, float]] = []
    for i in range(0, len(text), chunk_size):
        out.append((sse_chunk(text[i : i + chunk_size], model=model), delay_s))
    out.append((sse_chunk("", finish_reason="stop", model=model), 0.0))
    out.append((b"data: [DONE]\n\n", 0.0))
    return out


def sse_tool_call_chunks(
    calls: list[tuple[str, str, dict[str, object]]],
    *,
    model: str = "dogfood-model",
) -> list[tuple[bytes, float]]:
    out: list[tuple[bytes, float]] = []
    for idx, (call_id, name, args) in enumerate(calls):
        out.append(
            (
                sse_chunk(
                    tool_calls=[
                        {
                            "index": idx,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                        }
                    ],
                    model=model,
                ),
                0.0,
            )
        )
    out.append((sse_chunk("", finish_reason="tool_calls", model=model), 0.0))
    out.append((b"data: [DONE]\n\n", 0.0))
    return out


@dataclass
class RecordedRequest:
    method: str
    path: str
    body: dict[str, object] | None
    timestamp: float
    status: int = 200


@dataclass
class ScriptedResponse:
    status: int = 200
    json_body: dict[str, object] | None = None
    sse_events: list[tuple[bytes, float]] | None = None
    delay_before_s: float = 0.0


class LoopbackOpenAIServer:
    def __init__(
        self,
        handler_fn: Callable[[dict[str, object], int], ScriptedResponse],
        *,
        model_id: str = "dogfood-model",
        models_delay_s: float = 0.0,
        slots_total: int | None = None,
        context_length: int | None = None,
        name: str = "srv",
    ) -> None:
        self.name = name
        self.model_id = model_id
        self.models_delay_s = models_delay_s
        self.slots_total = slots_total
        self.context_length = context_length
        self.handler_fn = handler_fn
        self.requests: list[RecordedRequest] = []
        self.chat_count = 0
        self.aborted_streams = 0
        self._lock = threading.Lock()
        self._server = self._build_server()
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_server(self) -> ThreadingHTTPServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/v1/models", "/models"):
                    if parent.models_delay_s > 0:
                        time.sleep(parent.models_delay_s)
                    model_entry: dict[str, object] = {
                        "id": parent.model_id,
                        "object": "model",
                        "owned_by": "local",
                    }
                    if parent.context_length is not None:
                        model_entry["context_length"] = parent.context_length
                        model_entry["max_model_len"] = parent.context_length
                    body = json.dumps({"object": "list", "data": [model_entry]}).encode("utf-8")
                    self._send_json(200, body)
                    return
                if path == "/slots" and parent.slots_total is not None:
                    slots = [{"id": i, "is_processing": False} for i in range(parent.slots_total)]
                    self._send_json(200, json.dumps(slots).encode("utf-8"))
                    return
                if path == "/props" and parent.context_length is not None:
                    body_obj: dict[str, object] = {
                        "default_generation_settings": {"n_ctx": parent.context_length}
                    }
                    if parent.slots_total is not None:
                        body_obj["total_slots"] = parent.slots_total
                    self._send_json(200, json.dumps(body_obj).encode("utf-8"))
                    return
                self._send_json(404, b'{"error":{"message":"not found"}}')

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    loaded = json.loads(raw.decode("utf-8")) if raw else {}
                    data: dict[str, object] = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    self._send_json(400, b'{"error":{"message":"invalid json"}}')
                    return

                with parent._lock:
                    parent.chat_count += 1
                    idx = parent.chat_count
                    rec = RecordedRequest(
                        method="POST",
                        path=path,
                        body=data,
                        timestamp=time.monotonic(),
                    )
                    parent.requests.append(rec)

                if path not in ("/v1/chat/completions", "/chat/completions"):
                    rec.status = 404
                    self._send_json(404, b'{"error":{"message":"not found"}}')
                    return

                resp = parent.handler_fn(data, idx)
                rec.status = resp.status
                if resp.delay_before_s > 0:
                    time.sleep(resp.delay_before_s)

                if resp.sse_events is not None and resp.status == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        for chunk, delay in resp.sse_events:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            if delay > 0:
                                time.sleep(delay)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        with parent._lock:
                            parent.aborted_streams += 1
                    return

                payload = json.dumps(resp.json_body or {}, ensure_ascii=False).encode("utf-8")
                self._send_json(resp.status, payload)

            def _send_json(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass

        return ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def start(self) -> LoopbackOpenAIServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)

    def __enter__(self) -> LoopbackOpenAIServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def _messages_list(body: dict[str, object]) -> list[dict[str, object]]:
    raw = body.get("messages")
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, dict)]


def last_user_text(body: dict[str, object]) -> str:
    for msg in reversed(_messages_list(body)):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    str(p.get("text", "")) for p in content if isinstance(p, dict)
                )
    return ""


def approx_tokens_of_body(body: dict[str, object]) -> int:
    serialized = json.dumps(body.get("messages", []), ensure_ascii=False)
    tools = json.dumps(body.get("tools", []), ensure_ascii=False)
    return (len(serialized) + len(tools)) // 4


def dump_nonempty(term: TerminalSession, max_lines: int = 30) -> str:
    lines = [f"{i:02d}| {ln}" for i, ln in enumerate(term.screen_lines()) if ln]
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(lines)


def wait_for_prompt(term: TerminalSession, timeout: float = 45.0) -> None:
    term.wait_until(
        lambda: any(ln.startswith("❯") or ln.startswith("> ") or ln == ">" for ln in term.screen_lines()),
        timeout,
        "ready prompt",
    )
    term.wait_stable(0.6, timeout=15.0)


def run_penna_print(
    env: dict[str, str],
    workdir: Path,
    prompt: str,
    extra_args: list[str] | None = None,
    timeout: float = 90.0,
) -> tuple[int, str, str]:
    cmd = [sys.executable, "-m", "penna", "--trust", "--workdir", str(workdir), "-p", prompt]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(
        cmd,
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# Artifact builders: 1M-char .txt, .docx, .docs, 50-page ASCII-header .pdf
# ---------------------------------------------------------------------------


def make_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>" + text + "</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def make_pdf_bytes(num_pages: int = 50) -> bytes:
    objects: list[bytes] = []
    kids_refs = " ".join(f"{4 + 2 * i} 0 R" for i in range(num_pages))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids_refs}] /Count {num_pages} >>".encode("ascii"))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i in range(num_pages):
        page_num = i + 1
        content_obj_id = 4 + 2 * i + 1
        stream_data = (
            f"BT /F1 12 Tf 72 720 Td (Dogfood PDF Page {page_num} of {num_pages} - ASCII Header Content) Tj ET"
        ).encode("ascii")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_id} 0 R >>".encode(
                "ascii"
            )
        )
        objects.append(
            f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# Scenario 1: Fullscreen TUI boot, streaming chat turn & mid-stream interrupt
# ---------------------------------------------------------------------------


def scenario_1_tui_stream_and_interrupt() -> dict[str, object]:
    print("\n=== SCENARIO 1: Fullscreen TUI boot, streaming & mid-stream interrupt ===")

    def handler(body: dict[str, object], _idx: int) -> ScriptedResponse:
        prompt = last_user_text(body)
        if "SLOW_TEST" in prompt:
            events: list[tuple[bytes, float]] = [
                (sse_chunk(f"[CHUNK_{i:02d}] "), 0.25) for i in range(1, 31)
            ]
            events.append((sse_chunk("SLOW_FINISHED_ALL", finish_reason="stop"), 0.0))
            events.append((b"data: [DONE]\n\n", 0.0))
            return ScriptedResponse(sse_events=events)
        if "FOLLOWUP_TEST" in prompt:
            return ScriptedResponse(sse_events=sse_text_chunks("FOLLOWUP_REPLY_OK_99"))
        return ScriptedResponse(sse_events=sse_text_chunks("FAST_STREAM_HELLO_42"))

    with tempfile.TemporaryDirectory(prefix="penna_df1_") as td:
        root = Path(td)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        with LoopbackOpenAIServer(handler, name="s1") as srv:
            env = make_env(home, srv.base_url)
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work)],
                env,
                work,
                rows=30,
                cols=100,
            ) as term:
                t0 = time.monotonic()
                wait_for_prompt(term, timeout=60.0)
                boot_s = time.monotonic() - t0
                print(f"TUI booted in {boot_s:.2f}s (100x30)")

                term.send("FAST_TEST" + ENTER)
                term.wait_for("FAST_STREAM_HELLO_42", timeout=30.0)
                term.wait_stable(0.5, timeout=15.0)
                print("1a. Normal streaming reply visible!")

                term.send("SLOW_TEST" + ENTER)
                term.wait_for("[CHUNK_02]", timeout=20.0)
                mid_screen = dump_nonempty(term, max_lines=12)
                term.send(ESC)
                time.sleep(1.2)
                after_esc_text = term.screen_text()
                stopped_early = "SLOW_FINISHED_ALL" not in after_esc_text
                print(f"1b. After Esc: stopped_early={stopped_early}, aborted_streams={srv.aborted_streams}")
                after_esc_dump = dump_nonempty(term, max_lines=15)

                if stopped_early:
                    time.sleep(1.0)
                    stopped_early = "SLOW_FINISHED_ALL" not in term.screen_text()
                else:
                    print("    [NOTE] Esc did not prevent SLOW_FINISHED_ALL!")

                term.send("FOLLOWUP_TEST" + ENTER)
                term.wait_for("FOLLOWUP_REPLY_OK_99", timeout=30.0)
                term.wait_stable(0.5, timeout=15.0)
                followup_dump = dump_nonempty(term, max_lines=15)
                print("1c. Follow-up prompt succeeded cleanly!")

                term.send("/exit" + ENTER)
                exit_code = term.wait_exit(timeout=20.0)
                print(f"1d. /exit code={exit_code}")

                return {
                    "ok": stopped_early and exit_code == 0,
                    "boot_s": round(boot_s, 2),
                    "stopped_early_on_esc": stopped_early,
                    "aborted_streams": srv.aborted_streams,
                    "chat_requests": srv.chat_count,
                    "exit_code": exit_code,
                    "mid_stream_snippet": mid_screen,
                    "after_esc_snippet": after_esc_dump,
                    "followup_snippet": followup_dump,
                }


# ---------------------------------------------------------------------------
# Scenario 2: TUI /memory panel with 25+ memory files
# ---------------------------------------------------------------------------


def scenario_2_memory_panel() -> dict[str, object]:
    print("\n=== SCENARIO 2: TUI /memory panel with 25+ memory files ===")

    def handler(_body: dict[str, object], _idx: int) -> ScriptedResponse:
        return ScriptedResponse(sse_events=sse_text_chunks("unused"))

    with tempfile.TemporaryDirectory(prefix="penna_df2_") as td:
        root = Path(td)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()

        mem_dir = home / "projects" / sanitize_path_key(str(git_repo_root(work))) / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        index_lines = ["# Project Memory", ""]
        for i in range(1, 31):
            fname = f"topic_{i:02d}.md"
            content = (
                f"---\n"
                f"name: Topic {i:02d}\n"
                f"description: Dogfood memory entry number {i:02d}\n"
                f"type: project\n"
                f"---\n\n"
                f"PREVIEW_BODY_MARKER_{i:02d}: Detailed verified note for topic {i:02d}.\n"
                f"Second line of topic {i:02d} preview.\n"
            )
            (mem_dir / fname).write_text(content, encoding="utf-8")
            index_lines.append(f"- [Topic {i:02d}]({fname}) — Dogfood memory entry number {i:02d}")
        (mem_dir / "MEMORY.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")

        with LoopbackOpenAIServer(handler, name="s2") as srv:
            env = make_env(home, srv.base_url)
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work)],
                env,
                work,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send("/memory" + ENTER)
                term.wait_for("記憶管理", timeout=15.0)
                term.wait_stable(0.5, timeout=10.0)
                initial_screen = term.screen_text()
                initial_dump = dump_nonempty(term, max_lines=30)

                indicator_rx = re.compile(r"第\s*(\d+)[–-](\d+)\s*/\s*(\d+)\s*筆")
                m_init = indicator_rx.search(initial_screen)
                print(f"2a. Initial indicator: {m_init.group(0) if m_init else 'NOT FOUND'}")

                for _ in range(28):
                    term.send(DOWN)
                    time.sleep(0.05)
                term.wait_stable(0.4, timeout=10.0)
                scrolled_screen = term.screen_text()
                scrolled_dump = dump_nonempty(term, max_lines=30)
                m_scroll = indicator_rx.search(scrolled_screen)
                print(
                    f"2b. Scrolled indicator (after 28x DOWN): {m_scroll.group(0) if m_scroll else 'NOT FOUND'}"
                )

                term.send(ENTER)
                time.sleep(0.5)
                term.wait_stable(0.4, timeout=10.0)
                preview_screen = term.screen_text()
                preview_dump = dump_nonempty(term, max_lines=30)
                preview_opened = "預覽" in preview_screen and "PREVIEW_BODY_MARKER_" in preview_screen
                print(f"2c. Preview opened: {preview_opened}")

                term.send(ESC)
                time.sleep(0.6)
                after_esc1 = term.screen_text()
                preview_closed = "預覽：" not in after_esc1 and "記憶管理" in after_esc1
                term.send(ESC)
                time.sleep(0.6)
                after_esc2 = term.screen_text()
                panel_closed = "記憶管理" not in after_esc2
                print(f"2d. Esc1 closed preview={preview_closed}, Esc2 closed panel={panel_closed}")

                term.send("/exit" + ENTER)
                exit_code = term.wait_exit(timeout=20.0)

                advanced = False
                if m_init and m_scroll:
                    advanced = int(m_scroll.group(1)) > int(m_init.group(1)) or int(
                        m_scroll.group(2)
                    ) > int(m_init.group(2))

                return {
                    "ok": bool(
                        m_init
                        and m_scroll
                        and advanced
                        and preview_opened
                        and preview_closed
                        and panel_closed
                        and exit_code == 0
                    ),
                    "mem_dir": str(mem_dir),
                    "initial_indicator": m_init.group(0) if m_init else None,
                    "scrolled_indicator": m_scroll.group(0) if m_scroll else None,
                    "scroll_advanced": advanced,
                    "preview_opened": preview_opened,
                    "preview_closed_on_esc1": preview_closed,
                    "panel_closed_on_esc2": panel_closed,
                    "exit_code": exit_code,
                    "initial_snippet": initial_dump,
                    "scrolled_snippet": scrolled_dump,
                    "preview_snippet": preview_dump,
                }


# ---------------------------------------------------------------------------
# Scenario 3: /model & /config parameter injection defense
# ---------------------------------------------------------------------------


def scenario_3_param_injection() -> dict[str, object]:
    print("\n=== SCENARIO 3: Parameter injection defense ===")

    def handler(_body: dict[str, object], _idx: int) -> ScriptedResponse:
        return ScriptedResponse(sse_events=sse_text_chunks("TEMP_CHECK_OK"))

    with tempfile.TemporaryDirectory(prefix="penna_df3_") as td:
        root = Path(td)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()

        with LoopbackOpenAIServer(handler, name="s3") as srv:
            env = make_env(home, srv.base_url)

            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work)],
                env,
                work,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send(f"/model add badnode {srv.base_url} fake --timeout inf" + ENTER)
                term.wait_for("--timeout", timeout=15.0)
                term.wait_stable(0.4, timeout=10.0)
                timeout_inf_dump = dump_nonempty(term, max_lines=12)
                scr_t = term.screen_text()
                timeout_inf_rejected = any(
                    w in scr_t for w in ("大於 0", "有限", "錯誤", "無效", "不能")
                )
                print(f"3a. /model add --timeout inf rejected={timeout_inf_rejected}")

                term.send("/config set temperature 100" + ENTER)
                time.sleep(0.8)
                term.wait_stable(0.4, timeout=10.0)
                config_temp_dump = dump_nonempty(term, max_lines=12)
                scr_c = term.screen_text()
                config_temp_rejected = "temperature" in scr_c and any(
                    w in scr_c
                    for w in (
                        "不可",
                        "無效",
                        "錯誤",
                        "必須",
                        "範圍",
                        "2",
                        "超過",
                        "之間",
                        "最大",
                        "不合法",
                        "<=",
                        "≤",
                    )
                )
                print(f"3b. /config set temperature 100 rejected={config_temp_rejected}")

                term.send("/exit" + ENTER)
                tui_exit = term.wait_exit(timeout=20.0)

            settings_path = home / "settings.json"
            settings_path.write_text(
                json.dumps(
                    {
                        "config": {"temperature": 100},
                        "models": {
                            "nodes": {
                                "injected": {
                                    "base_url": srv.base_url,
                                    "model": "dogfood-model",
                                    "tier": "tier1",
                                    "temperature": 100,
                                    "extra_body": {"temperature": 100, "top_p": 99, "custom_ok": "yes"},
                                }
                            },
                            "routing": {"lead": "injected"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            rc_3c, out_3c, err_3c = run_penna_print(env, work, "Say hi for param injection check")
            seen_temps = [
                r.body.get("temperature") for r in srv.requests if r.body is not None and "temperature" in r.body
            ]
            seen_top_p = [
                r.body.get("top_p") for r in srv.requests if r.body is not None and "top_p" in r.body
            ]
            leaked_bad_temp = any(
                t == 100 or (isinstance(t, (int, float)) and not isinstance(t, bool) and t > 2.0)
                for t in seen_temps
            )
            leaked_bad_top_p = any(
                p == 99 or (isinstance(p, (int, float)) and not isinstance(p, bool) and p > 1.0)
                for p in seen_top_p
            )
            print(
                f"3c. settings.json injection: rc={rc_3c}, requests={len(srv.requests)}, "
                f"seen_temps={seen_temps}, seen_top_p={seen_top_p}, "
                f"leaked_bad_temp={leaked_bad_temp}, leaked_bad_top_p={leaked_bad_top_p}"
            )

            srv.requests.clear()
            settings_path.write_text(
                json.dumps(
                    {
                        "config": {"temperature": 100},
                        "models": {
                            "nodes": {
                                "clean": {
                                    "base_url": srv.base_url,
                                    "model": "dogfood-model",
                                    "tier": "tier1",
                                    "extra_body": {"temperature": 100, "top_p": 99},
                                }
                            },
                            "routing": {"lead": "clean"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            rc_3d, out_3d, err_3d = run_penna_print(env, work, "Say hi for extra_body check")
            seen_temps_3d = [
                r.body.get("temperature") for r in srv.requests if r.body is not None and "temperature" in r.body
            ]
            seen_top_p_3d = [
                r.body.get("top_p") for r in srv.requests if r.body is not None and "top_p" in r.body
            ]
            leaked_3d = any(t == 100 for t in seen_temps_3d) or any(p == 99 for p in seen_top_p_3d)
            print(
                f"3d. extra_body/config injection: rc={rc_3d}, requests={len(srv.requests)}, "
                f"seen_temps={seen_temps_3d}, seen_top_p={seen_top_p_3d}, leaked={leaked_3d}"
            )

            return {
                "ok": (
                    timeout_inf_rejected
                    and config_temp_rejected
                    and (not leaked_bad_temp)
                    and (not leaked_bad_top_p)
                    and (not leaked_3d)
                ),
                "timeout_inf_rejected": timeout_inf_rejected,
                "timeout_inf_snippet": timeout_inf_dump,
                "config_temp_rejected": config_temp_rejected,
                "config_temp_snippet": config_temp_dump,
                "tui_exit": tui_exit,
                "case_3c": {
                    "rc": rc_3c,
                    "requests": len(srv.requests),
                    "seen_temps": seen_temps,
                    "seen_top_p": seen_top_p,
                    "leaked_bad_temp": leaked_bad_temp,
                    "leaked_bad_top_p": leaked_bad_top_p,
                    "stderr_tail": err_3c[-400:],
                    "stdout_tail": out_3c[-400:],
                },
                "case_3d": {
                    "rc": rc_3d,
                    "requests": len(srv.requests),
                    "seen_temps": seen_temps_3d,
                    "seen_top_p": seen_top_p_3d,
                    "leaked": leaked_3d,
                    "stderr_tail": err_3d[-400:],
                    "stdout_tail": out_3d[-400:],
                },
            }


# ---------------------------------------------------------------------------
# Scenario 4: Live agent exam — 1M-char docs/pdf + 4096 overflow calibration
# ---------------------------------------------------------------------------


def scenario_4_docs_and_overflow() -> dict[str, object]:
    print("\n=== SCENARIO 4: 1M-char .txt/.docx/.docs + 50p .pdf + 4096 overflow calibration ===")

    tool_outputs: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="penna_df4a_") as td:
        root = Path(td)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()

        big_1m = "A" * 1_000_000
        (work / "big.txt").write_text(big_1m, encoding="utf-8")
        docx_bytes = make_docx_bytes(big_1m)
        (work / "big.docx").write_bytes(docx_bytes)
        (work / "big.docs").write_bytes(docx_bytes)
        (work / "big50.pdf").write_bytes(make_pdf_bytes(50))

        def handler_4a(body: dict[str, object], idx: int) -> ScriptedResponse:
            for m in _messages_list(body):
                if m.get("role") == "tool":
                    cid = str(m.get("tool_call_id") or "")
                    tool_outputs[cid] = str(m.get("content") or "")
            if idx == 1:
                return ScriptedResponse(
                    sse_events=sse_tool_call_chunks(
                        [
                            ("call_txt", "Read", {"file_path": "big.txt"}),
                            ("call_docx", "Read", {"file_path": "big.docx"}),
                            ("call_docs", "Read", {"file_path": "big.docs"}),
                            ("call_pdf", "Read", {"file_path": "big50.pdf"}),
                        ]
                    )
                )
            return ScriptedResponse(sse_events=sse_text_chunks("ALL_FOUR_FILES_READ_OK"))

        with LoopbackOpenAIServer(handler_4a, name="s4a", context_length=128000) as srv:
            env = make_env(home, srv.base_url)
            rc_4a, out_4a, err_4a = run_penna_print(
                env, work, "Read big.txt, big.docx, big.docs, and big50.pdf", timeout=120.0
            )

        checks_4a: dict[str, dict[str, object]] = {}
        for cid, label in [
            ("call_txt", "big.txt"),
            ("call_docx", "big.docx"),
            ("call_docs", "big.docs"),
            ("call_pdf", "big50.pdf"),
        ]:
            txt = tool_outputs.get(cid, "")
            is_err = txt.startswith("Error") or "Traceback" in txt
            checks_4a[label] = {
                "present": cid in tool_outputs,
                "len_chars": len(txt),
                "bounded": 0 < len(txt) < 100_000,
                "is_error": is_err,
                "head": txt[:140],
                "tail": txt[-180:],
            }
            print(f"4a. {label}: len={len(txt)}, bounded={0 < len(txt) < 100_000}, is_error={is_err}")

        ok_4a = (
            rc_4a == 0
            and all(
                bool(v["present"]) and bool(v["bounded"]) and not bool(v["is_error"])
                for v in checks_4a.values()
            )
            and ('pages="21-40"' in tool_outputs.get("call_pdf", ""))
        )

    overflow_log: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="penna_df4b_") as td:
        root = Path(td)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()

        big_notes = "\n".join(f"Line {i:04d}: " + ("important fact " * 4) for i in range(1, 350))
        (work / "notes.txt").write_text(big_notes, encoding="utf-8")

        def handler_4b(body: dict[str, object], idx: int) -> ScriptedResponse:
            est = approx_tokens_of_body(body)
            is_stream = bool(body.get("stream"))
            msgs = _messages_list(body)
            entry: dict[str, object] = {
                "idx": idx,
                "est_tokens": est,
                "stream": is_stream,
                "n_msgs": len(msgs),
            }
            overflow_log.append(entry)
            if est > 4096:
                entry["status"] = 400
                return ScriptedResponse(
                    status=400,
                    json_body={
                        "error": {
                            "message": "prompt exceeds the model limit (4096)",
                            "type": "invalid_request_error",
                        }
                    },
                )
            entry["status"] = 200
            if not any(m.get("role") == "tool" for m in msgs):
                u_text = last_user_text(body)
                if "summarize" in u_text.lower() or "summary" in u_text.lower() or "摘要" in u_text:
                    return ScriptedResponse(
                        sse_events=sse_text_chunks("Compacted summary of previous context.")
                    )
                return ScriptedResponse(
                    sse_events=sse_tool_call_chunks([("call_notes", "Read", {"file_path": "notes.txt"})])
                )
            return ScriptedResponse(sse_events=sse_text_chunks("OVERFLOW_CALIBRATED_AND_RECOVERED"))

        (home / "settings.json").write_text(
            json.dumps({"config": {"context_tokens": 64000}}),
            encoding="utf-8",
        )

        with LoopbackOpenAIServer(handler_4b, name="s4b", context_length=64000) as srv:
            env = make_env(home, srv.base_url, extra={"AGENT_CONTEXT_TOKENS": "64000"})
            rc_4b, out_4b, err_4b = run_penna_print(
                env, work, "Read notes.txt and answer done.", timeout=120.0
            )

        saw_400 = any(e.get("status") == 400 for e in overflow_log)
        recovered = "OVERFLOW_CALIBRATED_AND_RECOVERED" in out_4b
        print(f"4b. rc={rc_4b}, saw_400={saw_400}, recovered={recovered}, requests={len(overflow_log)}")

        return {
            "ok": ok_4a and saw_400 and recovered and rc_4b == 0,
            "case_4a": {
                "ok": ok_4a,
                "rc": rc_4a,
                "files": checks_4a,
                "stdout_tail": out_4a[-250:],
                "stderr_tail": err_4a[-250:],
            },
            "case_4b": {
                "rc": rc_4b,
                "saw_400": saw_400,
                "recovered": recovered,
                "requests": overflow_log,
                "stdout_tail": out_4b[-300:],
                "stderr_tail": err_4b[-300:],
            },
        }


# ---------------------------------------------------------------------------
# Scenario 5: Live Tier-1 10x speed skew check
# ---------------------------------------------------------------------------


async def _run_tier1_skew_async() -> dict[str, object]:
    def slow_handler(_body: dict[str, object], _idx: int) -> ScriptedResponse:
        return ScriptedResponse(delay_before_s=1.5, sse_events=sse_text_chunks("SLOW_T1_OK"))

    def fast_handler(_body: dict[str, object], _idx: int) -> ScriptedResponse:
        return ScriptedResponse(delay_before_s=0.05, sse_events=sse_text_chunks("FAST_T1_OK"))

    with (
        LoopbackOpenAIServer(
            slow_handler, slots_total=4, context_length=32768, name="slow_t1"
        ) as slow_srv,
        LoopbackOpenAIServer(
            fast_handler, slots_total=4, context_length=32768, name="fast_t1"
        ) as fast_srv,
    ):
        nodes = {
            "slow_t1": ModelNodeConfig(
                name="slow_t1",
                base_url=slow_srv.base_url,
                model="dogfood-model",
                tier="tier1",
                timeout_s=30.0,
            ),
            "fast_t1": ModelNodeConfig(
                name="fast_t1",
                base_url=fast_srv.base_url,
                model="dogfood-model",
                tier="tier1",
                timeout_s=30.0,
            ),
        }
        pool = ModelPool(nodes=nodes, routing=RoleRouting(lead="slow_t1"))

        await asyncio.gather(
            pool.models["slow_t1"].refresh_probe(),
            pool.models["fast_t1"].refresh_probe(),
        )

        async def _call_model(model: object, prompt: str) -> str:
            chunks: list[str] = []
            msgs = [
                {"role": "system", "content": "You are concise."},
                {"role": "user", "content": prompt},
            ]
            stream_fn = getattr(model, "stream")
            async for event in stream_fn(messages=msgs, tools=[]):
                text = getattr(event, "text", None)
                if isinstance(text, str) and text:
                    chunks.append(text)
            return "".join(chunks)

        await asyncio.gather(
            _call_model(pool.models["slow_t1"], "warmup slow"),
            _call_model(pool.models["fast_t1"], "warmup fast"),
        )

        async def _run_workload(workload: str) -> dict[str, object]:
            slow_srv.chat_count = 0
            fast_srv.chat_count = 0
            chosen_counts: dict[str, int] = {"slow_t1": 0, "fast_t1": 0}
            errors: list[str] = []

            async def _dispatch_one(i: int) -> None:
                decision = await pool.dispatch_auxiliary(workload, probe_slots=False)
                if decision is None:
                    errors.append(f"{workload} req {i}: decision was None")
                    return
                chosen_counts[decision.node_name] = chosen_counts.get(decision.node_name, 0) + 1
                res = decision.reservation
                try:
                    if isinstance(res, SlotReservation):
                        async with res.hold():
                            await _call_model(decision.model, f"aux {workload} {i}")
                    else:
                        await _call_model(decision.model, f"aux {workload} {i}")
                except Exception as exc:
                    errors.append(f"{workload} req {i} on {decision.node_name}: {exc}")

            for wave in range(5):
                await asyncio.gather(*(_dispatch_one(wave * 4 + j) for j in range(4)))
            return {
                "chosen_counts": chosen_counts,
                "server_chat_counts": {"slow_t1": slow_srv.chat_count, "fast_t1": fast_srv.chat_count},
                "errors": errors,
            }

        subagent_res = await _run_workload("subagent")
        summary_res = await _run_workload("summary")

        slow_lat = pool.models["slow_t1"].endpoint.estimated_latency_ms(None)
        fast_lat = pool.models["fast_t1"].endpoint.estimated_latency_ms(None)
        sub_counts = subagent_res["server_chat_counts"]
        fast_sub_hits = sub_counts["fast_t1"] if isinstance(sub_counts, dict) else 0
        result: dict[str, object] = {
            "ok": (
                fast_sub_hits >= 16
                and not subagent_res["errors"]
                and not summary_res["errors"]
            ),
            "lead_node": pool.lead_node_name(),
            "slow_t1_ema_ms": round(slow_lat, 1) if slow_lat is not None else None,
            "fast_t1_ema_ms": round(fast_lat, 1) if fast_lat is not None else None,
            "subagent": subagent_res,
            "summary": summary_res,
        }
        print(
            f"5. EMA ms: fast_t1={result['fast_t1_ema_ms']} slow_t1={result['slow_t1_ema_ms']} "
            f"(lead={result['lead_node']})"
        )
        print(f"5. subagent: {subagent_res['server_chat_counts']} errors={len(subagent_res['errors'])}")
        print(f"5. summary:  {summary_res['server_chat_counts']} errors={len(summary_res['errors'])}")
        return result


def scenario_5_tier1_speed_skew() -> dict[str, object]:
    print("\n=== SCENARIO 5: Live Tier-1 10x speed skew check ===")
    return asyncio.run(_run_tier1_skew_async())


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run live end-to-end TUI/CLI/ModelPool dogfood scenarios."
    )
    parser.add_argument(
        "scenarios",
        nargs="*",
        help="Scenario numbers to run (default: 1 2 3 4 5).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_default_out_dir(),
        help="Directory to write dogfood_results.json (default: temp dir).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    selected = set(args.scenarios) or {"1", "2", "3", "4", "5"}
    summary: dict[str, dict[str, object]] = {}
    scenarios: list[tuple[str, Callable[[], dict[str, object]]]] = [
        ("1", scenario_1_tui_stream_and_interrupt),
        ("2", scenario_2_memory_panel),
        ("3", scenario_3_param_injection),
        ("4", scenario_4_docs_and_overflow),
        ("5", scenario_5_tier1_speed_skew),
    ]
    for key, fn in scenarios:
        if key not in selected:
            continue
        try:
            summary[key] = fn()
        except Exception as exc:
            print(f"SCENARIO {key} CRASHED: {exc}")
            traceback.print_exc()
            summary[key] = {"ok": False, "exception": repr(exc), "traceback": traceback.format_exc()}

    out_path = out_dir / "dogfood_results.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    for k, v in summary.items():
        print(f"Scenario {k}: {'PASS' if v.get('ok') else 'FAIL'}")
    print(f"Full results saved to: {out_path}")
    return 0 if all(v.get("ok") for v in summary.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
