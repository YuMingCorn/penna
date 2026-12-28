"""Live end-to-end Playwright dogfood suite for Penna Web Studio.

Drives a real ``penna web`` server, a scripted loopback OpenAI SSE server, and
real Playwright Chromium across all 7 Web Studio verification scenarios with zero
mocks of the Penna runtime.

Usage:
    uv run python scripts/dogfood/dogfood_web.py [--out-dir DIR] [--chromium PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

SLOW_STREAM_MARKER = "DOGFOOD_SLOW_STREAM"
SPAWN_SUBAGENTS_MARKER = "DOGFOOD_SPAWN_SUBAGENTS"
SUB_FAST_MARKER = "DOGFOOD_SUB_FAST"
SUB_SLOW_MARKER = "DOGFOOD_SUB_SLOW"

API_KEY = "sk-dogfood-local-test"


def _default_out_dir() -> Path:
    return Path(tempfile.gettempdir()) / "penna-dogfood" / "web"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _msg_text(msg: dict[str, object]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _sse_chunk(
    delta: dict[str, object],
    finish_reason: str | None = None,
    model: str = "dogfood-model",
) -> bytes:
    payload = {
        "id": "chatcmpl-dogfood",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


@dataclass
class LLMState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    requests_log: list[str] = field(default_factory=list)
    slow_stream_started: threading.Event = field(default_factory=threading.Event)
    slow_stream_chunks_sent: int = 0
    sub_fast_started: threading.Event = field(default_factory=threading.Event)
    sub_slow_started: threading.Event = field(default_factory=threading.Event)
    sub_fast_done: threading.Event = field(default_factory=threading.Event)
    sub_slow_done: threading.Event = field(default_factory=threading.Event)
    sub_fast_done_at: float = 0.0
    sub_slow_done_at: float = 0.0


class LoopbackLLMServer:
    def __init__(self) -> None:
        self.state = LLMState()
        self.port = find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                if self.path.startswith("/v1/models"):
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": "dogfood-model",
                                    "object": "model",
                                    "max_model_len": 131072,
                                }
                            ],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if not self.path.startswith("/v1/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    loaded = json.loads(raw.decode("utf-8"))
                    req: dict[str, object] = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    req = {}
                raw_msgs = req.get("messages")
                messages = [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
                is_stream = bool(req.get("stream", False))
                all_text = "\n".join(_msg_text(m) for m in messages)
                last_user = ""
                for m in reversed(messages):
                    if m.get("role") == "user":
                        last_user = _msg_text(m)
                        break
                has_tool_result = any(m.get("role") == "tool" for m in messages)

                with owner.state.lock:
                    owner.state.requests_log.append(
                        f"stream={is_stream} has_tool={has_tool_result} len_msgs={len(messages)} last={last_user[:80]!r}"
                    )

                if "Pick at most" in last_user and "<memories>" in last_user:
                    owner._reply_text(self, "[]", is_stream=is_stream)
                    return

                has_spawn_marker = any(
                    SPAWN_SUBAGENTS_MARKER in _msg_text(m) for m in messages if m.get("role") == "user"
                )
                if SUB_FAST_MARKER in all_text and not has_spawn_marker:
                    owner.state.sub_fast_started.set()
                    time.sleep(0.3)
                    owner._reply_text(
                        self,
                        "Fast subagent finished inspection cleanly. Verified 1 module.",
                        is_stream=is_stream,
                    )
                    owner.state.sub_fast_done_at = time.monotonic()
                    owner.state.sub_fast_done.set()
                    return

                if SUB_SLOW_MARKER in all_text and not has_spawn_marker:
                    owner.state.sub_slow_started.set()
                    if is_stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        try:
                            self.wfile.write(
                                _sse_chunk({"role": "assistant", "content": "Slow analysis started. "})
                            )
                            self.wfile.flush()
                            for i in range(14):
                                time.sleep(0.5)
                                self.wfile.write(_sse_chunk({"content": f"Step {i + 1}/14. "}))
                                self.wfile.flush()
                            self.wfile.write(_sse_chunk({"content": "Slow subagent finished cleanly."}))
                            self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                    else:
                        time.sleep(7.0)
                        owner._reply_text(self, "Slow subagent finished cleanly.", is_stream=False)
                    owner.state.sub_slow_done_at = time.monotonic()
                    owner.state.sub_slow_done.set()
                    return

                if SPAWN_SUBAGENTS_MARKER in all_text:
                    if not has_tool_result:
                        owner._reply_tool_calls(
                            self,
                            [
                                {
                                    "id": "call_sub_fast",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Fast inspector",
                                        "prompt": f"{SUB_FAST_MARKER} inspect repo quickly",
                                        "background": True,
                                    },
                                },
                                {
                                    "id": "call_sub_slow",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Slow analyzer",
                                        "prompt": f"{SUB_SLOW_MARKER} run slow analysis",
                                        "background": True,
                                    },
                                },
                            ],
                            is_stream=is_stream,
                        )
                        return
                    owner._reply_text(
                        self,
                        "Both background subagents have been launched.",
                        is_stream=is_stream,
                    )
                    return

                if SLOW_STREAM_MARKER in last_user and not has_tool_result:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        intro_chunks: list[dict[str, object]] = [
                            {"role": "assistant", "content": "Streaming "},
                            {"content": "long "},
                            {"content": "analysis "},
                            {"content": "output: "},
                        ]
                        for ch in intro_chunks:
                            self.wfile.write(_sse_chunk(ch))
                            self.wfile.flush()
                            with owner.state.lock:
                                owner.state.slow_stream_chunks_sent += 1
                        owner.state.slow_stream_started.set()
                        for i in range(1, 80):
                            time.sleep(0.35)
                            self.wfile.write(_sse_chunk({"content": f"token_{i} "}))
                            self.wfile.flush()
                            with owner.state.lock:
                                owner.state.slow_stream_chunks_sent += 1
                        self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                owner._reply_text(self, "OK from dogfood server.", is_stream=is_stream)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def _reply_text(self, handler: BaseHTTPRequestHandler, text: str, *, is_stream: bool) -> None:
        if is_stream:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Connection", "close")
            handler.end_headers()
            try:
                handler.wfile.write(_sse_chunk({"role": "assistant", "content": text}))
                handler.wfile.write(_sse_chunk({}, finish_reason="stop"))
                handler.wfile.write(b"data: [DONE]\n\n")
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        body = json.dumps(
            {
                "id": "chatcmpl-dogfood",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "dogfood-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _reply_tool_calls(
        self,
        handler: BaseHTTPRequestHandler,
        calls: list[dict[str, object]],
        *,
        is_stream: bool,
    ) -> None:
        if is_stream:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Connection", "close")
            handler.end_headers()
            try:
                handler.wfile.write(_sse_chunk({"role": "assistant", "content": None}))
                for idx, call in enumerate(calls):
                    handler.wfile.write(
                        _sse_chunk(
                            {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": call["id"],
                                        "type": "function",
                                        "function": {
                                            "name": call["name"],
                                            "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                                        },
                                    }
                                ]
                            }
                        )
                    )
                handler.wfile.write(_sse_chunk({}, finish_reason="tool_calls"))
                handler.wfile.write(b"data: [DONE]\n\n")
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        body = json.dumps(
            {
                "id": "chatcmpl-dogfood-tc",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "dogfood-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": c["id"],
                                    "type": "function",
                                    "function": {
                                        "name": c["name"],
                                        "arguments": json.dumps(c["arguments"], ensure_ascii=False),
                                    },
                                }
                                for c in calls
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, object] | None = None,
    origin: str | None = None,
) -> tuple[int, object]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if origin:
        headers["Origin"] = origin
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body: object = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = raw
        return err.code, body


def wait_for_health(base_url: str, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _ = http_json(f"{base_url}/api/health")
            if status == 200:
                return
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for penna web at {base_url}/api/health")


def init_git_repo(work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    (work / "README.md").write_text("# Dogfood Workspace\n\nLive verification repo.\n", encoding="utf-8")
    (work / "src").mkdir(exist_ok=True)
    (work / "src" / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dogfood@example.com"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dogfood"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=work, check=True, capture_output=True)


def make_plugin_pack(root: Path, *, version: str, hook_msg: str) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "dogfood-pack",
                "version": version,
                "description": f"Dogfood plugin pack v{version} for toast & narrow viewport testing.",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    skill_dir = root / "skills" / "hello"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: hello\ndescription: Dogfood hello skill v{version}\n---\n\nHello v{version}!\n",
        encoding="utf-8",
    )
    hooks_dir = root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": f"echo {hook_msg}"}],
                        }
                    ]
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def populate_memory_store(penna_home: Path, work: Path, count: int = 25) -> Path:
    env = os.environ.copy()
    env["PENNA_HOME"] = str(penna_home)
    env["HOME"] = str(penna_home.parent)
    env["USERPROFILE"] = str(penna_home.parent)
    code = (
        "from penna.context.memory.store import resolve_stores; "
        f"print(resolve_stores({str(work)!r})[0].root)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    mem_root = Path(proc.stdout.strip())
    mem_root.mkdir(parents=True, exist_ok=True)

    index_lines = ["# Project Memory Index", ""]
    for i in range(1, count + 1):
        fname = f"topic_{i:02d}.md"
        tname = f"Topic {i:02d} Note"
        body = (
            f"---\n"
            f"name: {tname}\n"
            f"description: Dogfood memory topic number {i:02d}\n"
            f"type: project\n"
            f"---\n\n"
            f"# {tname}\n\n"
            f"Details for topic {i:02d}.\n"
        )
        (mem_root / fname).write_text(body, encoding="utf-8")
        index_lines.append(f"- [{tname}]({fname}): Dogfood memory topic {i:02d}")
    (mem_root / "MEMORY.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")

    rehash_code = (
        "from pathlib import Path; "
        "from penna.context.memory.store import FileMemoryStore, rehash_store; "
        f"store = FileMemoryStore(Path({str(mem_root)!r}), 'project', 'default'); "
        "print(rehash_store(store))"
    )
    subprocess.run(
        [sys.executable, "-c", rehash_code],
        env=env,
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return mem_root


def wait_for_app_ready(page: Page, timeout: int = 20000) -> None:
    page.locator(".composer-input").wait_for(state="visible", timeout=timeout)
    page.wait_for_timeout(400)


def click_nav(page: Page, label: str) -> None:
    btn = page.locator("nav.surface-nav button.surface-item", has_text=label).first
    btn.wait_for(state="visible", timeout=10000)
    btn.click()
    page.wait_for_timeout(350)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run live Playwright E2E dogfood scenarios against Penna Web Studio."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_default_out_dir(),
        help="Output directory for screenshots and dogfood_report.json (default: temp dir).",
    )
    parser.add_argument(
        "--chromium",
        type=Path,
        default=None,
        help="Optional explicit Chromium/Chrome executable path.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        print(
            "Playwright is required for dogfood_web.py. "
            "Install with: uv sync --extra browser --extra test && uv run playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc

    out_dir: Path = args.out_dir
    shots_dir = out_dir / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    def check(scenario: str, name: str, condition: bool, detail: object = None) -> None:
        results.setdefault(scenario, {})[name] = {"ok": bool(condition), "detail": detail}
        if not condition:
            failures.append(f"[{scenario}] {name}: {detail}")

    tmp_root = Path(tempfile.mkdtemp(prefix="penna_dogfood_web_"))
    llm = LoopbackLLMServer()
    web_proc: subprocess.Popen[str] | None = None
    web_log_path = tmp_root / "penna_web.log"
    web_log_file = None
    web_log_tail = ""

    try:
        home = tmp_root / "home"
        penna_home = home / ".penna"
        penna_home.mkdir(parents=True, exist_ok=True)
        work = tmp_root / "workspace"
        init_git_repo(work)

        big_file = work / "large_2_5mb.txt"
        line = "Dogfood large file line 0123456789abcdef0123456789abcdef\n"
        repeats = (2 * 1024 * 1024 + 512 * 1024) // len(line.encode("utf-8")) + 1
        big_content = (line * repeats).encode("utf-8")
        big_file.write_bytes(big_content)
        big_size_before = big_file.stat().st_size
        big_sha_before = hashlib.sha256(big_content).hexdigest()

        plugin_src = tmp_root / "dogfood_pack_src"
        make_plugin_pack(plugin_src, version="1.0.0", hook_msg="hook-v1")

        llm.start()
        (penna_home / ".env").write_text(f"DOGFOOD_API_KEY={API_KEY}\n", encoding="utf-8")
        settings_path = penna_home / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "models": {
                        "nodes": {
                            "dogfood": {
                                "provider": "openai",
                                "base_url": llm.base_url,
                                "model": "dogfood-model",
                                "api_key_env": "DOGFOOD_API_KEY",
                                "context_tokens": 131072,
                                "timeout_s": 60,
                            }
                        },
                        "routing": {
                            "lead": "dogfood",
                            "fast": "dogfood",
                            "subagent": "dogfood",
                        },
                    },
                    "config": {"permission_mode": "bypassPermissions"},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        mem_root = populate_memory_store(penna_home, work, count=25)

        web_port = find_free_port()
        web_url = f"http://127.0.0.1:{web_port}"
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
            and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        }
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PENNA_HOME=str(penna_home),
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
            AGENT_BROWSER="false",
        )
        web_log_file = web_log_path.open("w", encoding="utf-8")
        web_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "penna",
                "web",
                "--host",
                "127.0.0.1",
                "--port",
                str(web_port),
                "--workdir",
                str(work),
                "--no-browser",
            ],
            cwd=work,
            env=env,
            stdout=web_log_file,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        wait_for_health(web_url)

        st, projects_payload = http_json(f"{web_url}/api/projects")
        projects_list = (
            projects_payload.get("projects", []) if isinstance(projects_payload, dict) else []
        )
        check("setup", "projects_listed", st == 200 and len(projects_list) >= 1, projects_payload)
        project_id = str(projects_list[0]["id"])
        trust_st, trust_body = http_json(
            f"{web_url}/api/projects/{project_id}/trust",
            method="POST",
            payload={"decision": "remember"},
            origin=web_url,
        )
        check("setup", "workspace_trusted", trust_st == 200, {"status": trust_st, "body": trust_body})

        # Scenario 7: Model node API validation (temperature=100 and "NaN")
        st_100, body_100 = http_json(
            f"{web_url}/api/models/nodes",
            method="POST",
            payload={
                "name": "bad_temp_100",
                "provider": "openai",
                "baseUrl": llm.base_url,
                "model": "dogfood-model",
                "temperature": 100,
                "scope": "user",
            },
            origin=web_url,
        )
        st_nan, body_nan = http_json(
            f"{web_url}/api/models/nodes",
            method="POST",
            payload={
                "name": "bad_temp_nan",
                "provider": "openai",
                "baseUrl": llm.base_url,
                "model": "dogfood-model",
                "temperature": "NaN",
                "scope": "user",
            },
            origin=web_url,
        )
        raw_settings_after = settings_path.read_text(encoding="utf-8")
        try:
            parsed_settings = json.loads(raw_settings_after)
            settings_valid_json = True
            nodes_map = (parsed_settings.get("models", {}) or {}).get("nodes", {}) or {}
            bad_nodes_present = [k for k in ("bad_temp_100", "bad_temp_nan") if k in nodes_map]
        except json.JSONDecodeError as exc:
            settings_valid_json = False
            bad_nodes_present = [str(exc)]

        check("scenario7_model_validation", "temp_100_returns_400", st_100 == 400, {"status": st_100, "body": body_100})
        check("scenario7_model_validation", "temp_nan_returns_400", st_nan == 400, {"status": st_nan, "body": body_nan})
        check(
            "scenario7_model_validation",
            "settings_json_valid_and_clean",
            settings_valid_json and len(bad_nodes_present) == 0,
            {"valid_json": settings_valid_json, "bad_nodes_present": bad_nodes_present},
        )

        with sync_playwright() as pw:
            launch_kwargs: dict[str, object] = {"headless": True}
            if args.chromium is not None:
                launch_kwargs["executable_path"] = str(args.chromium)
            browser = pw.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1280, "height": 840}, locale="zh-TW")
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(web_url, wait_until="domcontentloaded", timeout=30000)
            wait_for_app_ready(page)

            # Scenario 1: Mid-stream Stop
            try:
                composer = page.locator(".composer-input")
                composer.fill(f"Please generate a long report ({SLOW_STREAM_MARKER})")
                composer.press("Enter")

                started = llm.state.slow_stream_started.wait(timeout=15.0)
                check(
                    "scenario1_midstream_stop",
                    "llm_stream_started",
                    started,
                    {"chunks": llm.state.slow_stream_chunks_sent},
                )
                stop_btn = page.locator("button.composer-send-btn.stop")
                stop_btn.wait_for(state="visible", timeout=10000)
                try:
                    page.locator("text=Streaming long analysis").wait_for(state="visible", timeout=10000)
                except Exception:
                    pass
                page.wait_for_timeout(800)
                chunks_before_stop = llm.state.slow_stream_chunks_sent
                stop_btn.click()

                try:
                    page.locator(".turn-status-notice").first.wait_for(state="visible", timeout=10000)
                except Exception:
                    page.wait_for_timeout(1000)
                page.wait_for_timeout(400)
                notice_count = page.locator(".turn-status-notice").count()
                notice_text = (
                    page.locator(".turn-status-notice").first.inner_text().strip() if notice_count > 0 else ""
                )
                body_text = page.locator("body").inner_text()
                transcript_preview = page.locator(
                    ".transcript, .messages-scroll, .chat-pane, .main-pane"
                ).first.inner_text()[:1200]
                stop_still_visible = stop_btn.is_visible() if stop_btn.count() > 0 else False

                page.screenshot(path=str(shots_dir / "01_web_midstream_stop.png"), full_page=False)

                wal_files = list(penna_home.rglob("*.jsonl"))
                wal_has_note = False
                wal_match_path = ""
                wal_tail = ""
                for wf in wal_files:
                    try:
                        txt = wf.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    wal_tail = txt[-1200:]
                    if "Interrupted: the user stopped this answer before it finished" in txt:
                        wal_has_note = True
                        wal_match_path = str(wf)
                        break

                check(
                    "scenario1_midstream_stop",
                    "notice_localized_zh",
                    notice_count > 0 and "已中斷生成" in notice_text,
                    {
                        "notice_count": notice_count,
                        "notice_text": notice_text,
                        "stop_still_visible": stop_still_visible,
                        "chunks_before_stop": chunks_before_stop,
                        "chunks_after_stop": llm.state.slow_stream_chunks_sent,
                        "transcript_text": transcript_preview,
                    },
                )
                check(
                    "scenario1_midstream_stop",
                    "no_leaked_english_prompt_note",
                    ("Interrupted: the user stopped" not in body_text)
                    and ("Do not continue it unless" not in body_text),
                    {"checked_body_len": len(body_text)},
                )
                check(
                    "scenario1_midstream_stop",
                    "wal_preserves_llm_note",
                    wal_has_note,
                    {"wal_files_count": len(wal_files), "matched_wal": wal_match_path, "wal_tail": wal_tail},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "01_web_midstream_stop.png"), full_page=False)
                check("scenario1_midstream_stop", "exception", False, repr(exc))

            # Scenario 2: SubagentsPanel live retention past 5s
            try:
                page.locator("button.new-chat-btn").click()
                page.wait_for_timeout(500)
                composer = page.locator(".composer-input")
                composer.fill(f"Launch two background subagents ({SPAWN_SUBAGENTS_MARKER})")
                composer.press("Enter")

                fast_started = llm.state.sub_fast_started.wait(timeout=15.0)
                slow_started = llm.state.sub_slow_started.wait(timeout=15.0)
                check(
                    "scenario2_subagents_retained",
                    "both_subagents_started",
                    fast_started and slow_started,
                    {"fast_started": fast_started, "slow_started": slow_started},
                )

                click_nav(page, "Subagents")
                fast_done = llm.state.sub_fast_done.wait(timeout=10.0)
                check("scenario2_subagents_retained", "fast_subagent_finished", fast_done, None)

                elapsed_since_fast = time.monotonic() - (llm.state.sub_fast_done_at or time.monotonic())
                wait_needed = max(0.0, 6.4 - elapsed_since_fast)
                if wait_needed > 0:
                    page.wait_for_timeout(int(wait_needed * 1000))

                sub_cards = page.locator(".split-left .card")
                card_count_mid = sub_cards.count()
                card_texts_mid = [
                    sub_cards.nth(i).inner_text().replace("\n", " | ") for i in range(card_count_mid)
                ]
                badge_text = (
                    page.locator(".topbar .badge").first.inner_text().strip()
                    if page.locator(".topbar .badge").count()
                    else ""
                )

                slow_done = llm.state.sub_slow_done.wait(timeout=10.0)
                page.wait_for_timeout(600)

                card_count_after = sub_cards.count()
                card_texts_after = [
                    sub_cards.nth(i).inner_text().replace("\n", " | ") for i in range(card_count_after)
                ]

                fast_card = page.locator(".split-left .card", has_text="Fast inspector").first
                fast_card_visible = fast_card.count() > 0 and fast_card.is_visible()
                if fast_card_visible:
                    fast_card.click()
                    page.wait_for_timeout(600)
                detail_panel_text = (
                    page.locator(".split-right").inner_text() if page.locator(".split-right").count() else ""
                )

                page.screenshot(path=str(shots_dir / "02_web_subagents_retained.png"), full_page=False)

                check(
                    "scenario2_subagents_retained",
                    "both_retained_past_5s",
                    card_count_mid >= 2 and card_count_after >= 2,
                    {
                        "elapsed_after_fast_at_mid": round(elapsed_since_fast + wait_needed, 2),
                        "badge": badge_text,
                        "count_mid": card_count_mid,
                        "cards_mid": card_texts_mid,
                        "count_after": card_count_after,
                        "cards_after": card_texts_after,
                        "slow_done": slow_done,
                    },
                )
                check(
                    "scenario2_subagents_retained",
                    "fast_subagent_detail_renders",
                    fast_card_visible and len(detail_panel_text.strip()) > 40,
                    {"fast_card_visible": fast_card_visible, "detail_preview": detail_panel_text[:400]},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "02_web_subagents_retained.png"), full_page=False)
                check("scenario2_subagents_retained", "exception", False, repr(exc))

            # Scenario 4: Plugin update + exec-approval revoked Toast
            try:
                click_nav(page, "插件")
                install_input = page.locator("input[placeholder*='本機路徑']")
                install_input.wait_for(state="visible", timeout=10000)
                install_input.fill(str(plugin_src))
                page.get_by_role("button", name="安裝").click()

                approve_btn = page.get_by_role("button", name="核准 Hooks/MCP").first
                approve_btn.wait_for(state="visible", timeout=15000)
                approve_btn.click()
                page.get_by_role("button", name="已核准執行").first.wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(4600)

                make_plugin_pack(plugin_src, version="1.1.0", hook_msg="hook-v2-modified")
                page.locator(".flat-row").first.get_by_role("button", name="更新").click()

                toast = page.locator(".toast").last
                toast.wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(300)
                toast_text = toast.inner_text().strip()
                toast_box = toast.bounding_box()
                all_toasts = [
                    page.locator(".toast").nth(i).inner_text().strip()
                    for i in range(page.locator(".toast").count())
                ]
                cards = page.locator(".panel-scroll .card")
                last_card_box = cards.nth(cards.count() - 1).bounding_box() if cards.count() > 0 else None
                overlap = False
                if toast_box and last_card_box:
                    ix = max(
                        0.0,
                        min(toast_box["x"] + toast_box["width"], last_card_box["x"] + last_card_box["width"])
                        - max(toast_box["x"], last_card_box["x"]),
                    )
                    iy = max(
                        0.0,
                        min(toast_box["y"] + toast_box["height"], last_card_box["y"] + last_card_box["height"])
                        - max(toast_box["y"], last_card_box["y"]),
                    )
                    overlap = (ix * iy) > 0

                reapproval_needed = page.get_by_role("button", name="核准 Hooks/MCP").count() > 0
                page.screenshot(path=str(shots_dir / "04_web_plugin_update_toast.png"), full_page=False)

                check(
                    "scenario4_plugin_update_toast",
                    "concise_zh_toast",
                    ("已更新" in toast_text) and ("請重新核准 Hooks/MCP" in toast_text),
                    {"toast_text": toast_text, "all_toasts": all_toasts},
                )
                check(
                    "scenario4_plugin_update_toast",
                    "no_duplicate_english",
                    ("exec approval revoked" not in toast_text.lower())
                    and ("start a new session" not in toast_text.lower()),
                    {"toast_text": toast_text},
                )
                check(
                    "scenario4_plugin_update_toast",
                    "toast_height_and_no_card_overlap",
                    bool(toast_box) and toast_box["height"] <= 90 and not overlap,
                    {"toast_box": toast_box, "last_card_box": last_card_box, "overlap": overlap},
                )
                check(
                    "scenario4_plugin_update_toast",
                    "approval_revoked_in_ui",
                    reapproval_needed,
                    {"reapproval_needed": reapproval_needed},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "04_web_plugin_update_toast.png"), full_page=False)
                check("scenario4_plugin_update_toast", "exception", False, repr(exc))

            # Scenario 3: 600px narrow viewport PluginsPanel
            try:
                page.wait_for_timeout(4200)
                page.set_viewport_size({"width": 600, "height": 800})
                page.wait_for_timeout(400)

                overflow_metrics = page.evaluate(
                    """() => ({
                        scrollWidth: document.documentElement.scrollWidth,
                        clientWidth: document.documentElement.clientWidth,
                        innerWidth: window.innerWidth,
                    })"""
                )
                refresh_btn = page.locator(".topbar").get_by_role("button", name="重新整理").first
                refresh_box = refresh_btn.bounding_box()
                topbar_box = page.locator(".topbar").first.bounding_box()
                notice_overflows = page.evaluate(
                    """() => Array.from(document.querySelectorAll('.panel-scroll .card')).map((el) => ({
                        text: (el.innerText || '').slice(0, 60),
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                    })).filter((x) => x.scrollWidth > x.clientWidth + 1)"""
                )

                page.screenshot(path=str(shots_dir / "03_web_narrow_600_plugins.png"), full_page=False)

                check(
                    "scenario3_narrow_600_plugins",
                    "no_horizontal_overflow",
                    overflow_metrics["scrollWidth"] <= overflow_metrics["clientWidth"],
                    overflow_metrics,
                )
                check(
                    "scenario3_narrow_600_plugins",
                    "refresh_btn_within_600",
                    bool(refresh_box)
                    and (refresh_box["x"] >= 0)
                    and (refresh_box["x"] + refresh_box["width"] <= 600.5),
                    {"refresh_box": refresh_box, "topbar_box": topbar_box},
                )
                check(
                    "scenario3_narrow_600_plugins",
                    "no_card_content_overflow",
                    len(notice_overflows) == 0,
                    {"overflowing_cards": notice_overflows},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "03_web_narrow_600_plugins.png"), full_page=False)
                check("scenario3_narrow_600_plugins", "exception", False, repr(exc))

            page.set_viewport_size({"width": 1280, "height": 840})
            page.wait_for_timeout(300)

            # Scenario 5: >2 MiB file read-only protection
            try:
                click_nav(page, "檔案 & 預覽")
                big_row = page.locator(".tree-row", has_text="large_2_5mb.txt").first
                big_row.wait_for(state="visible", timeout=10000)
                big_row.click()
                page.locator(".empty-pane-title", has_text="檔案過大").wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(300)

                save_btn = page.locator(".topbar").get_by_role("button", name="儲存")
                save_disabled = save_btn.is_disabled() if save_btn.count() > 0 else False
                textarea_count = page.locator(".split-right textarea.code-editor").count()
                notice_title = page.locator(".split-right .empty-pane-title").inner_text().strip()
                notice_sub = page.locator(".split-right .empty-pane-sub").inner_text().strip()

                big_size_after = big_file.stat().st_size
                big_sha_after = hashlib.sha256(big_file.read_bytes()).hexdigest()

                page.screenshot(path=str(shots_dir / "05_web_files_2mb_readonly.png"), full_page=False)

                check(
                    "scenario5_files_2mb_readonly",
                    "save_button_disabled",
                    save_disabled,
                    {"save_btn_count": save_btn.count(), "disabled": save_disabled},
                )
                check(
                    "scenario5_files_2mb_readonly",
                    "no_editable_textarea",
                    textarea_count == 0,
                    {"textarea_count": textarea_count, "title": notice_title, "sub": notice_sub},
                )
                check(
                    "scenario5_files_2mb_readonly",
                    "disk_file_untouched",
                    big_size_after == big_size_before and big_sha_after == big_sha_before,
                    {"size_before": big_size_before, "size_after": big_size_after},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "05_web_files_2mb_readonly.png"), full_page=False)
                check("scenario5_files_2mb_readonly", "exception", False, repr(exc))

            # Scenario 6: MemoryPanel with 25 topics
            try:
                click_nav(page, "記憶")
                page.locator(".tree-row", has_text="Topic 12 Note").wait_for(state="visible", timeout=10000)
                total_topics_before = page.locator(".split-left .tree-row").count() - 1

                filter_input = page.locator("input[aria-label='篩選記憶主題']")
                filter_input.fill("12")
                page.wait_for_timeout(200)
                filtered_count = page.locator(".split-left .tree-row").count() - 1

                filter_input.fill("")
                page.wait_for_timeout(200)
                restored_count = page.locator(".split-left .tree-row").count() - 1

                page.locator(".split-left .tree-row", has_text="Topic 12 Note").first.click()
                page.wait_for_timeout(350)
                tag_before = page.locator(".split-right .tag").first.inner_text().strip()

                page.locator(".topbar").get_by_role("button", name="驗證").click()
                page.wait_for_timeout(800)
                tag_after = page.locator(".split-right .tag").first.inner_text().strip()
                editor_val_after = page.locator(".split-right textarea.code-editor").input_value()

                page.screenshot(path=str(shots_dir / "06_web_memory_25_topics.png"), full_page=False)

                check(
                    "scenario6_memory_25_topics",
                    "topics_loaded_and_filter_works",
                    total_topics_before == 25 and filtered_count == 1 and restored_count == 25,
                    {
                        "total_before": total_topics_before,
                        "filtered_for_12": filtered_count,
                        "restored_after_clear": restored_count,
                        "mem_root": str(mem_root),
                    },
                )
                check(
                    "scenario6_memory_25_topics",
                    "verify_keeps_topic_12_selected",
                    tag_before == "topic_12.md"
                    and tag_after == "topic_12.md"
                    and "Topic 12 Note" in editor_val_after,
                    {"tag_before": tag_before, "tag_after": tag_after},
                )
            except Exception as exc:
                page.screenshot(path=str(shots_dir / "06_web_memory_25_topics.png"), full_page=False)
                check("scenario6_memory_25_topics", "exception", False, repr(exc))

            browser.close()
    finally:
        if web_proc is not None:
            web_proc.terminate()
            try:
                web_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                web_proc.kill()
        if web_log_file is not None:
            web_log_file.close()
        llm.close()
        if web_log_path.is_file():
            web_log_tail = web_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
        shutil.rmtree(tmp_root, ignore_errors=True)

    summary: dict[str, object] = {
        "ok": len(failures) == 0,
        "failures": failures,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "llm_requests": llm.state.requests_log,
        "results": results,
        "screenshots": sorted(str(p) for p in shots_dir.glob("*.png")),
    }
    if failures and web_log_tail:
        summary["web_log_tail"] = web_log_tail
    report_path = out_dir / "dogfood_report.json"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
