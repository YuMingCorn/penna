"""Standalone UI preview gallery capturer for Penna Web Studio and fullscreen TUI.

Captures every Web Studio state live via ``penna web`` + loopback OpenAI SSE server +
real Playwright Chromium (zero dependence on pre-existing screenshots), plus live
PTY/ConPTY TUI states rendered with ANSI fg/bg/bold/CJK fidelity to 2x dark-theme PNGs.

Usage:
    uv run python scripts/dogfood/ui_previews.py [--out-dir DIR] [--chromium PATH]
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, TYPE_CHECKING

from wcwidth import wcwidth

if TYPE_CHECKING:
    from playwright.sync_api import Page

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tests.terminal.driver import TerminalSession
from tests.terminal.keys import DOWN, ENTER, ESC, UP

from penna.context.config import sanitize_path_key
from penna.utils.gitroot import git_repo_root

API_KEY = "sk-preview-local-test"

LIVE_STREAM_MARKER = "PREVIEW_LIVE_STREAM"
SLOW_STOP_MARKER = "PREVIEW_SLOW_STOP"
FOLDED_TOOLS_MARKER = "PREVIEW_FOLDED_TOOLS"
APPROVAL_EDIT_MARKER = "PREVIEW_APPROVAL_EDIT"
SPAWN_SUBAGENTS_MARKER = "PREVIEW_SPAWN_SUBAGENTS"
SPAWN_SUBAGENT_FAIL_MARKER = "PREVIEW_SPAWN_SUBAGENT_FAIL"
SPAWN_SUBAGENTS_ALL_MARKER = "PREVIEW_SPAWN_SUBAGENTS_ALL"
SUB_FAST_MARKER = "PREVIEW_SUB_FAST"
SUB_SLOW_MARKER = "PREVIEW_SUB_SLOW"
SUB_LIVE_MARKER = "PREVIEW_SUB_LIVE"
SUB_FAIL_MARKER = "PREVIEW_SUB_FAIL"
COMPACT_SEED_1 = "PREVIEW_COMPACT_SEED_1"
COMPACT_SEED_2 = "PREVIEW_COMPACT_SEED_2"
COMPACT_SEED_3 = "PREVIEW_COMPACT_SEED_3"
COMPACT_HOLD_MARKER = "COMPACT_HOLD"
COMPACT_FAIL_MARKER = "COMPACT_FAIL"
COMPACT_INFLATE_MARKER = "COMPACT_INFLATE"
COMPACT_OK_MARKER = "COMPACT_OK"
OVERFLOW_TURN_MARKER = "PREVIEW_OVERFLOW_TURN"
MEMORY_RECALL_MARKER = "PREVIEW_MEMORY_RECALL"


def _default_out_dir() -> Path:
    return Path(tempfile.gettempdir()) / "penna-dogfood" / "ui-previews"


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
    delta: Mapping[str, object],
    finish_reason: str | None = None,
    model: str = "sunset-coder-pro",
) -> bytes:
    payload = {
        "id": "chatcmpl-preview",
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
    thinking_only_ready: threading.Event = field(default_factory=threading.Event)
    thinking_only_release: threading.Event = field(default_factory=threading.Event)
    live_stream_ready: threading.Event = field(default_factory=threading.Event)
    live_stream_release: threading.Event = field(default_factory=threading.Event)
    slow_stop_started: threading.Event = field(default_factory=threading.Event)
    sub_fast_started: threading.Event = field(default_factory=threading.Event)
    sub_slow_started: threading.Event = field(default_factory=threading.Event)
    sub_slow_release: threading.Event = field(default_factory=threading.Event)
    sub_fast_done: threading.Event = field(default_factory=threading.Event)
    sub_slow_done: threading.Event = field(default_factory=threading.Event)
    sub_fast_done_at: float = 0.0
    sub_live_started: threading.Event = field(default_factory=threading.Event)
    sub_live_release: threading.Event = field(default_factory=threading.Event)
    sub_live_done: threading.Event = field(default_factory=threading.Event)
    sub_fail_done: threading.Event = field(default_factory=threading.Event)
    compact_started: threading.Event = field(default_factory=threading.Event)
    compact_release: threading.Event = field(default_factory=threading.Event)
    overflow_fired: bool = False
    edit_approval_called: threading.Event = field(default_factory=threading.Event)
    aborted_streams: int = 0
    consolidation_seq: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reset_subagents(self) -> None:
        self.sub_fast_started.clear()
        self.sub_slow_started.clear()
        self.sub_slow_release.clear()
        self.sub_fast_done.clear()
        self.sub_slow_done.clear()
        self.sub_fast_done_at = 0.0
        self.sub_live_started.clear()
        self.sub_live_release.clear()
        self.sub_live_done.clear()
        self.sub_fail_done.clear()

    def reset_compaction(self) -> None:
        self.compact_started.clear()
        self.compact_release.clear()
        with self.lock:
            self.overflow_fired = False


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
                path = self.path.split("?", 1)[0]
                if path in ("/v1/models", "/models"):
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [
                                {"id": "sunset-coder-pro", "object": "model", "max_model_len": 131072},
                                {"id": "qwen-fast-local", "object": "model", "max_model_len": 32768},
                            ],
                        }
                    ).encode("utf-8")
                    self._send_json(200, body)
                    return
                self._send_json(404, b'{"error":"not found"}')

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                if path not in ("/v1/chat/completions", "/chat/completions"):
                    self._send_json(404, b'{"error":"not found"}')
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
                last_user_idx = -1
                for idx in range(len(messages) - 1, -1, -1):
                    if messages[idx].get("role") == "user":
                        last_user = _msg_text(messages[idx])
                        last_user_idx = idx
                        break
                has_tool_result = (
                    any(m.get("role") == "tool" for m in messages[last_user_idx + 1 :])
                    if last_user_idx >= 0
                    else False
                )

                if "Pick at most" in last_user and "<memories>" in last_user:
                    if MEMORY_RECALL_MARKER in last_user:
                        picked: list[str] = []
                        for candidate in ("topic_01.md", "topic_02.md", "topic_03.md", "topic_04.md"):
                            if candidate in last_user and len(picked) < 3:
                                picked.append(candidate)
                        owner._reply_text(
                            self,
                            json.dumps({"selected": picked}, ensure_ascii=False),
                            is_stream=is_stream,
                        )
                        return
                    owner._reply_text(self, "[]", is_stream=is_stream)
                    return

                if "You consolidate a project Memory Store" in all_text:
                    with owner.state.lock:
                        owner.state.consolidation_seq += 1
                        seq = owner.state.consolidation_seq
                    consolidated = json.dumps(
                        {
                            "updates": [
                                {
                                    "filename": "topic_02.md",
                                    "name": "Topic 02 Note",
                                    "description": f"Consolidated preview memory topic 02 (rev {seq})",
                                    "type": "project",
                                    "body": f"# Topic 02 Note\n\nConsolidated details verified by preview server (rev {seq}).",
                                }
                            ],
                            "deletes": [],
                        },
                        ensure_ascii=False,
                    )
                    owner._reply_text(self, consolidated, is_stream=is_stream)
                    return

                if (
                    "You extract durable, reusable PROJECT memories" in all_text
                    or "Merge an existing project memory topic" in all_text
                ):
                    owner._reply_text(self, '{"operations": []}', is_stream=is_stream)
                    return

                if "## Context Compaction" in all_text:
                    if COMPACT_FAIL_MARKER in all_text:
                        err_body = json.dumps(
                            {
                                "error": {
                                    "message": "Upstream summary gateway failed (500_SIMULATED_ERROR)",
                                    "type": "server_error",
                                }
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")
                        self._send_json(400, err_body)
                        return
                    if COMPACT_INFLATE_MARKER in all_text:
                        bloated = "\n".join(
                            f"- Expanded redundant diagnostic entry {idx:03d}: "
                            "Full trace dump of runtime loop, memory store hashes, "
                            "streaming deltas, and auxiliary endpoint telemetry "
                            "intentionally inflated beyond original token budget."
                            for idx in range(1, 220)
                        )
                        owner._reply_text(
                            self,
                            f"### Bloated Summary\n\n{bloated}",
                            is_stream=is_stream,
                        )
                        return
                    if COMPACT_HOLD_MARKER in all_text:
                        owner.state.compact_started.set()
                        owner.state.compact_release.wait(timeout=20.0)
                    owner._reply_text(
                        self,
                        "### 對話摘要\n"
                        "- 已盤點核心模組執行邊界、Session WAL 同步與 ModelPool 節點排程。\n"
                        "- 已記錄壓測數據與延遲分位數。\n"
                        "- 接下來等待使用者指定進一步優化項目。",
                        is_stream=is_stream,
                    )
                    return

                has_spawn = any(
                    (
                        SPAWN_SUBAGENTS_MARKER in _msg_text(m)
                        or SPAWN_SUBAGENT_FAIL_MARKER in _msg_text(m)
                        or SPAWN_SUBAGENTS_ALL_MARKER in _msg_text(m)
                    )
                    for m in messages
                    if m.get("role") == "user"
                )
                if SUB_FAIL_MARKER in all_text and not has_spawn:
                    err_body = json.dumps(
                        {
                            "error": {
                                "message": "Subagent upstream rejected prompt (err_code=400_POLICY_DENIED)",
                                "type": "invalid_request_error",
                            }
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._send_json(400, err_body)
                    owner.state.sub_fail_done.set()
                    return

                if SUB_FAST_MARKER in all_text and not has_spawn:
                    owner.state.sub_fast_started.set()
                    time.sleep(0.25)
                    owner._reply_text(
                        self,
                        "Fast subagent finished inspection cleanly. Verified 1 module.",
                        is_stream=is_stream,
                    )
                    owner.state.sub_fast_done_at = time.monotonic()
                    owner.state.sub_fast_done.set()
                    return

                if SUB_LIVE_MARKER in all_text and not has_spawn:
                    owner.state.sub_live_started.set()
                    if is_stream:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        try:
                            self.wfile.write(
                                _sse_chunk({"role": "assistant", "content": "Live verifier running checks. "})
                            )
                            self.wfile.flush()
                            for i in range(45):
                                if owner.state.sub_live_release.wait(timeout=0.4):
                                    break
                                self.wfile.write(_sse_chunk({"content": f"Check {i + 1}. "}))
                                self.wfile.flush()
                            self.wfile.write(_sse_chunk({"content": "Live verifier finished cleanly."}))
                            self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                    else:
                        owner.state.sub_live_release.wait(timeout=18.0)
                        owner._reply_text(self, "Live verifier finished cleanly.", is_stream=False)
                    owner.state.sub_live_done.set()
                    return

                if SUB_SLOW_MARKER in all_text and not has_spawn:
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
                            for i in range(50):
                                if owner.state.sub_slow_release.wait(timeout=0.4):
                                    break
                                self.wfile.write(_sse_chunk({"content": f"Step {i + 1}/50. "}))
                                self.wfile.flush()
                            self.wfile.write(_sse_chunk({"content": "Slow subagent finished cleanly."}))
                            self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                    else:
                        owner.state.sub_slow_release.wait(timeout=20.0)
                        owner._reply_text(self, "Slow subagent finished cleanly.", is_stream=False)
                    owner.state.sub_slow_done.set()
                    return

                if SPAWN_SUBAGENTS_ALL_MARKER in last_user:
                    if not has_tool_result:
                        owner._reply_tool_calls(
                            self,
                            [
                                {
                                    "id": "call_sub_fast_all",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Fast inspector",
                                        "prompt": f"{SUB_FAST_MARKER} inspect repo quickly",
                                        "background": True,
                                        "isolation": "shared",
                                    },
                                },
                                {
                                    "id": "call_sub_fail_all",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Failing auditor",
                                        "prompt": f"{SUB_FAIL_MARKER} audit payment ledger",
                                        "background": True,
                                        "isolation": "shared",
                                    },
                                },
                                {
                                    "id": "call_sub_slow_all",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Slow analyzer",
                                        "prompt": f"{SUB_SLOW_MARKER} run slow analysis",
                                        "background": True,
                                        "isolation": "shared",
                                    },
                                },
                            ],
                            is_stream=is_stream,
                        )
                        return
                    owner._reply_text(
                        self,
                        "已派出 3 個背景子代理（Fast inspector / Slow analyzer / Failing auditor）。",
                        is_stream=is_stream,
                    )
                    return

                if SPAWN_SUBAGENT_FAIL_MARKER in last_user:
                    if not has_tool_result:
                        owner._reply_tool_calls(
                            self,
                            [
                                {
                                    "id": "call_sub_fail_web",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Failing auditor",
                                        "prompt": f"{SUB_FAIL_MARKER} audit payment ledger",
                                        "background": True,
                                        "isolation": "shared",
                                    },
                                },
                                {
                                    "id": "call_sub_live_web",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Live verifier",
                                        "prompt": f"{SUB_LIVE_MARKER} verify runtime invariants",
                                        "background": True,
                                        "isolation": "shared",
                                    },
                                },
                            ],
                            is_stream=is_stream,
                        )
                        return
                    owner._reply_text(
                        self,
                        "已派出 Failing auditor 與 Live verifier 背景子代理。",
                        is_stream=is_stream,
                    )
                    return

                if SPAWN_SUBAGENTS_MARKER in last_user:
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
                                        "isolation": "shared",
                                    },
                                },
                                {
                                    "id": "call_sub_slow",
                                    "name": "Agent",
                                    "arguments": {
                                        "description": "Slow analyzer",
                                        "prompt": f"{SUB_SLOW_MARKER} run slow analysis",
                                        "background": True,
                                        "isolation": "shared",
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

                if COMPACT_SEED_1 in last_user:
                    lines = [
                        f"- 模組 {i:02d} 盤點：檢查事件佇列背壓、WAL 寫入原子性、前綴快取對齊與錯誤邊界重試預算（checksum={i * 17:04x}）。"
                        for i in range(1, 75)
                    ]
                    owner._reply_text(
                        self,
                        "### 第一階段架構盤點\n\n" + "\n".join(lines) + "\n\n模組盤點結束。",
                        is_stream=is_stream,
                    )
                    return

                if COMPACT_SEED_2 in last_user:
                    lines = [
                        f"- 壓測指標 {i:02d}：p50={12 + (i % 7)}ms、p95={45 + (i % 19)}ms、p99={98 + (i % 23)}ms、記憶體穩定無洩漏（batch={i:03d}）。"
                        for i in range(1, 75)
                    ]
                    owner._reply_text(
                        self,
                        "### 第二階段壓測紀錄\n\n" + "\n".join(lines) + "\n\n壓測紀錄結束。",
                        is_stream=is_stream,
                    )
                    return

                if COMPACT_SEED_3 in last_user:
                    owner._reply_text(
                        self,
                        "已彙整上述兩份分析結果，對話上下文已就緒，可執行壓縮。",
                        is_stream=is_stream,
                    )
                    return

                if OVERFLOW_TURN_MARKER in last_user:
                    should_fail = False
                    with owner.state.lock:
                        if not owner.state.overflow_fired:
                            owner.state.overflow_fired = True
                            should_fail = True
                    if should_fail:
                        err_body = json.dumps(
                            {
                                "error": {
                                    "message": (
                                        "This model's maximum context length is 4096 tokens. "
                                        "However, your messages resulted in 5400 tokens."
                                    ),
                                    "type": "invalid_request_error",
                                }
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")
                        self._send_json(400, err_body)
                        return
                    owner._reply_text(
                        self,
                        "已透過溢位壓縮恢復上下文並完成本輪回應。",
                        is_stream=is_stream,
                    )
                    return

                if SLOW_STOP_MARKER in last_user and not has_tool_result:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        for ch in (
                            {"role": "assistant", "content": "Streaming "},
                            {"content": "long "},
                            {"content": "analysis "},
                            {"content": "output: "},
                        ):
                            self.wfile.write(_sse_chunk(ch))
                            self.wfile.flush()
                        owner.state.slow_stop_started.set()
                        for i in range(1, 80):
                            time.sleep(0.35)
                            self.wfile.write(_sse_chunk({"content": f"token_{i} "}))
                            self.wfile.flush()
                        self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        with owner.state.lock:
                            owner.state.aborted_streams += 1
                    return

                if LIVE_STREAM_MARKER in last_user and not has_tool_result:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        reasoning_parts = [
                            "先檢查 Penna 的核心執行鏈路與狀態管理邊界。\n",
                            "比對 SessionLedger 串流同步、ModelPool 並發排程、以及 ExplorationGroup 唯讀收折條件。\n",
                            "確認完畢，準備輸出精簡結構化的架構盤點報告。",
                        ]
                        self.wfile.write(
                            _sse_chunk({"role": "assistant", "reasoning_content": reasoning_parts[0]})
                        )
                        self.wfile.flush()
                        for rpart in reasoning_parts[1:]:
                            time.sleep(0.18)
                            self.wfile.write(_sse_chunk({"reasoning_content": rpart}))
                            self.wfile.flush()
                        owner.state.thinking_only_ready.set()
                        owner.state.thinking_only_release.wait(timeout=10.0)

                        parts = [
                            "### 架構盤點報告\n\n",
                            "正在逐一驗證 **Penna** 的核心執行路徑：\n\n",
                            "- `SessionLedger`：即時同步串流 delta 與工具狀態\n",
                            "- `ModelPool`：依 Tier 1 / Tier 2 節點進行並發排程與溢位校準\n",
                            "- `ExplorationGroup`：自動收折連續唯讀工具呼叫（`Read` / `Grep` / `Glob`）\n\n",
                            "正在整理剩餘模組的錯誤邊界與效能指標… ",
                        ]
                        for part in parts:
                            time.sleep(0.08)
                            self.wfile.write(_sse_chunk({"content": part}))
                            self.wfile.flush()
                        owner.state.live_stream_ready.set()
                        for idx in range(1, 25):
                            if owner.state.live_stream_release.wait(timeout=0.45):
                                break
                            self.wfile.write(_sse_chunk({"content": f"`check_{idx}` "}))
                            self.wfile.flush()
                        self.wfile.write(_sse_chunk({"content": "\n\n盤點完成。"}))
                        self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        with owner.state.lock:
                            owner.state.aborted_streams += 1
                    return

                if FOLDED_TOOLS_MARKER in last_user:
                    if not has_tool_result:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        try:
                            self.wfile.write(
                                _sse_chunk(
                                    {
                                        "role": "assistant",
                                        "reasoning_content": (
                                            "使用者想唯讀盤點專案進入點。先平行讀取 src/app.py 與 README.md，"
                                            "同時用 Grep 與 Glob 搜尋 greet 定義與所有 Python 檔案。"
                                        ),
                                    }
                                )
                            )
                            self.wfile.flush()
                            time.sleep(0.15)
                            for idx, call in enumerate(
                                [
                                    {"id": "call_read_app", "name": "Read", "arguments": {"file_path": "src/app.py"}},
                                    {"id": "call_read_readme", "name": "Read", "arguments": {"file_path": "README.md"}},
                                    {"id": "call_grep_greet", "name": "Grep", "arguments": {"pattern": "def greet"}},
                                    {"id": "call_glob_py", "name": "Glob", "arguments": {"pattern": "**/*.py"}},
                                ]
                            ):
                                self.wfile.write(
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
                            self.wfile.write(_sse_chunk({}, finish_reason="tool_calls"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        return
                    answer = (
                        "已透過唯讀探索確認專案結構與進入點（2 個 `Read` + 2 個搜尋呼叫已自動收折）：\n\n"
                        "- **`src/app.py`**：定義 `greet(name: str = 'Penna') -> str`\n"
                        "- **`README.md`**：記錄專案用途與驗證指令\n\n"
                        "建議的擴充寫法如下：\n\n"
                        "```python\n"
                        "def greet(name: str = \"Penna\") -> str:\n"
                        "    \"\"\"Return a localized greeting string.\"\"\"\n"
                        "    clean = name.strip() or \"Penna\"\n"
                        "    return f\"Hello, {clean}!\"\n"
                        "```\n\n"
                        "需要我直接套用這個變更並建立 Git Checkpoint 嗎？"
                    )
                    owner._reply_text(self, answer, is_stream=is_stream)
                    return

                if APPROVAL_EDIT_MARKER in last_user:
                    if not has_tool_result:
                        owner.state.edit_approval_called.set()
                        owner._reply_tool_calls(
                            self,
                            [
                                {
                                    "id": "call_edit_app",
                                    "name": "Edit",
                                    "arguments": {
                                        "file_path": "src/app.py",
                                        "old_string": "def greet() -> str:\n    return 'hello'\n",
                                        "new_string": (
                                            "def greet(name: str = \"Penna\") -> str:\n"
                                            "    \"\"\"Return a friendly greeting.\"\"\"\n"
                                            "    return f\"Hello, {name}!\"\n\n\n"
                                            "def farewell(name: str = \"Penna\") -> str:\n"
                                            "    return f\"Goodbye, {name}!\"\n"
                                        ),
                                    },
                                }
                            ],
                            is_stream=is_stream,
                        )
                        return
                    owner._reply_text(
                        self,
                        "已成功更新 `src/app.py`，新增 `greet(name)` 與 `farewell(name)`，並保存 Git Checkpoint。",
                        is_stream=is_stream,
                    )
                    return

                if "SLOW_TEST" in last_user:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        reasoning = [
                            "先盤點專案依賴圖與串流狀態機邊界，",
                            "確認取消訊號 Esc 是否能即時中斷 SSE 連線，",
                            "再比對 ToolCall / Result 配對一致性。",
                        ]
                        self.wfile.write(_sse_chunk({"role": "assistant", "reasoning_content": reasoning[0]}))
                        self.wfile.flush()
                        for rchunk in reasoning[1:]:
                            time.sleep(0.35)
                            self.wfile.write(_sse_chunk({"reasoning_content": rchunk}))
                            self.wfile.flush()
                        for i in range(1, 14):
                            time.sleep(0.35)
                            self.wfile.write(_sse_chunk({"reasoning_content": f" 檢查步驟 {i}/14…"}))
                            self.wfile.flush()
                        self.wfile.write(_sse_chunk({"content": "正在分析專案依賴與串流狀態機，請稍候…"}))
                        self.wfile.flush()
                        for i in range(1, 40):
                            time.sleep(0.28)
                            self.wfile.write(_sse_chunk({"content": f" [STEP_{i:02d}]"}))
                            self.wfile.flush()
                        self.wfile.write(_sse_chunk({}, finish_reason="stop"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        with owner.state.lock:
                            owner.state.aborted_streams += 1
                    return

                if MEMORY_RECALL_MARKER in last_user:
                    owner._reply_text(
                        self,
                        "已參照召回的專案記憶完成模組邊界檢核，確認 Session WAL 與記憶雜湊一致。",
                        is_stream=is_stream,
                    )
                    return

                if "FOLLOWUP_TEST" in last_user:
                    owner._reply_text(
                        self,
                        "已收到後續指令：工作區狀態正常，所有檢查皆已通過。",
                        is_stream=is_stream,
                    )
                    return

                owner._reply_text(self, "OK from Penna preview server.", is_stream=is_stream)

            def _send_json(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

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
                "id": "chatcmpl-preview",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "sunset-coder-pro",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 64, "total_tokens": 184},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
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
                "id": "chatcmpl-preview-tc",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "sunset-coder-pro",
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
        handler.send_header("Content-Type", "application/json; charset=utf-8")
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
    (work / "README.md").write_text(
        "# Penna Demo Workspace\n\nInteractive preview repository for Penna.\n",
        encoding="utf-8",
    )
    (work / "src").mkdir(exist_ok=True)
    (work / "src" / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    (work / "src" / "utils.py").write_text(
        "def format_label(tag: str, count: int) -> str:\n    return f'[{tag}] {count} items'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "preview@example.com"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Penna Preview"], cwd=work, check=True, capture_output=True)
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
            f"description: Preview memory topic number {i:02d}\n"
            f"type: project\n"
            f"---\n\n"
            f"# {tname}\n\n"
            f"Details for topic {i:02d}.\n"
        )
        (mem_root / fname).write_text(body, encoding="utf-8")
        index_lines.append(f"- [{tname}]({fname}): Preview memory topic {i:02d}")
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


def tamper_memory_store(mem_root: Path) -> None:
    """Introduce real integrity anomalies: 1 modified topic, 1 missing/broken-link topic, 1 untracked orphan."""
    topic_01 = mem_root / "topic_01.md"
    if topic_01.is_file():
        original = topic_01.read_text(encoding="utf-8")
        topic_01.write_text(
            original.rstrip() + "\n\nExternal manual edit triggering SHA-256 mismatch.\n",
            encoding="utf-8",
        )
    topic_03 = mem_root / "topic_03.md"
    if topic_03.is_file():
        topic_03.unlink()
    orphan = mem_root / "orphan_untracked.md"
    orphan.write_text(
        "---\n"
        "name: Orphan Untracked Note\n"
        "description: Unindexed topic file added outside hash manifest\n"
        "type: project\n"
        "---\n\n"
        "# Orphan Untracked Note\n\n"
        "Not listed in MEMORY.md and absent from .hashes.json.\n",
        encoding="utf-8",
    )


def make_tui_settings_env(home: Path, penna_home: Path) -> dict[str, str]:
    """TUI environment that loads settings.json (Tier 1 + Tier 2 model pool) without env overrides."""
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
        TERM="xterm-256color",
    )
    return env


def seed_web_compact_turns(page: Page) -> None:
    """Seed three turns with bulky assistant prose so /compact achieves real token reduction."""
    composer = page.locator(".composer-input")
    for prompt, sentinel in (
        (f"Run phase 1 audit ({COMPACT_SEED_1})", "模組盤點結束"),
        (f"Run phase 2 benchmark ({COMPACT_SEED_2})", "壓測紀錄結束"),
        (f"Summarize readiness ({COMPACT_SEED_3})", "可執行壓縮"),
    ):
        composer.fill(prompt)
        composer.press("Enter")
        page.locator(".turn-prose", has_text=sentinel).last.wait_for(state="visible", timeout=20000)
        page.locator("button.composer-send-btn.stop").wait_for(state="hidden", timeout=15000)
        page.wait_for_timeout(200)


def seed_tui_compact_turns(term: TerminalSession) -> None:
    """Seed three turns in TUI so /compact achieves real token reduction and truncation fallback."""
    for prompt, sentinel in (
        (COMPACT_SEED_1, "模組盤點結束"),
        (COMPACT_SEED_2, "壓測紀錄結束"),
        (COMPACT_SEED_3, "可執行壓縮"),
    ):
        term.send(prompt + ENTER)
        term.wait_for(sentinel, timeout=30.0)
        wait_for_prompt(term, timeout=20.0)


def make_web_env(home: Path, penna_home: Path) -> dict[str, str]:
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
    return env


def launch_penna_web(
    work: Path,
    env: dict[str, str],
    log_path: Path,
) -> tuple[subprocess.Popen[str], str, IO[str]]:
    web_port = find_free_port()
    web_url = f"http://127.0.0.1:{web_port}"
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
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
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    wait_for_health(web_url)
    return proc, web_url, log_file


def stop_proc(proc: subprocess.Popen[str] | None, log_file: IO[str] | None) -> None:
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    if log_file is not None:
        log_file.close()


def wait_for_app_ready(page: Page, timeout: int = 20000) -> None:
    page.locator(".composer-input").wait_for(state="visible", timeout=timeout)
    page.wait_for_timeout(450)


def click_nav(page: Page, label: str) -> None:
    btn = page.locator("nav.surface-nav button.surface-item", has_text=label).first
    btn.wait_for(state="visible", timeout=10000)
    btn.click()
    page.wait_for_timeout(400)


def write_settings(penna_home: Path, llm_base_url: str, *, permission_mode: str = "default") -> None:
    (penna_home / ".env").write_text(f"PREVIEW_API_KEY={API_KEY}\n", encoding="utf-8")
    settings = {
        "models": {
            "nodes": {
                "sunset-pro": {
                    "provider": "openai",
                    "base_url": llm_base_url,
                    "model": "sunset-coder-pro",
                    "api_key_env": "PREVIEW_API_KEY",
                    "tier": "tier1",
                    "context_tokens": 131072,
                    "timeout_s": 60,
                    "max_concurrency": 2,
                },
                "local-fast": {
                    "provider": "openai",
                    "base_url": llm_base_url,
                    "model": "qwen-fast-local",
                    "api_key_env": "PREVIEW_API_KEY",
                    "tier": "tier2",
                    "context_tokens": 32768,
                    "timeout_s": 45,
                    "max_concurrency": 4,
                },
            },
            "routing": {
                "lead": "sunset-pro",
                "fast": "local-fast",
                "subagent": "local-fast",
            },
        },
        "config": {"permission_mode": permission_mode},
    }
    (penna_home / "settings.json").write_text(
        json.dumps(settings, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# ANSI -> HTML renderer for crisp 2x Penna Sunset dark-theme TUI PNGs
# ---------------------------------------------------------------------------

ANSI_NAMED_COLORS: dict[str, str | None] = {
    "black": "#1c1917",
    "red": "#f87171",
    "green": "#34d399",
    "brown": "#fbbf24",
    "yellow": "#fbbf24",
    "blue": "#60a5fa",
    "magenta": "#c084fc",
    "cyan": "#22d3ee",
    "white": "#d6d3d1",
    "brightblack": "#78716c",
    "brightred": "#fca5a5",
    "brightgreen": "#6ee7b7",
    "brightyellow": "#fde047",
    "brightblue": "#93c5fd",
    "brightmagenta": "#e879f9",
    "brightcyan": "#67e8f9",
    "brightwhite": "#f5f5f4",
    "default": None,
}


def _xterm256_to_hex(n: int) -> str:
    base16 = [
        "#1c1917", "#f87171", "#34d399", "#fbbf24",
        "#60a5fa", "#c084fc", "#22d3ee", "#d6d3d1",
        "#78716c", "#fca5a5", "#6ee7b7", "#fde047",
        "#93c5fd", "#e879f9", "#67e8f9", "#f5f5f4",
    ]
    if 0 <= n < 16:
        return base16[n]
    if 16 <= n < 232:
        n -= 16
        r = (n // 36) % 6
        g = (n // 6) % 6
        b = n % 6
        levels = [0, 95, 135, 175, 215, 255]
        return f"#{levels[r]:02x}{levels[g]:02x}{levels[b]:02x}"
    if 232 <= n < 256:
        v = 8 + (n - 232) * 10
        return f"#{v:02x}{v:02x}{v:02x}"
    return "#f3f1ef"


def _resolve_color(color: str | None, *, default: str) -> str | None:
    if not color or color == "default":
        return None
    if color in ANSI_NAMED_COLORS:
        return ANSI_NAMED_COLORS[color]
    if color.startswith("#") and len(color) in (4, 7):
        return color
    if re.fullmatch(r"[0-9a-fA-F]{6}", color):
        return f"#{color}"
    if color.isdigit():
        return _xterm256_to_hex(int(color))
    return default


def _flush_span(spans: list[str], cur_style: tuple[str, ...] | None, cur_text: list[str]) -> None:
    if not cur_text:
        return
    txt = html.escape("".join(cur_text))
    if cur_style:
        spans.append(f'<span style="{";".join(cur_style)}">{txt}</span>')
    else:
        spans.append(txt)
    cur_text.clear()


def render_terminal_html(
    term: TerminalSession,
    *,
    title: str,
    subtitle: str = "100×30 · PTY · Penna Sunset",
) -> str:
    default_fg = "#f3f1ef"
    default_bg = "#0e0c0b"
    lines_html: list[str] = []

    with term._lock:
        scr = term._screen
        cols, rows = scr.columns, scr.lines
        for y in range(rows):
            row_buf = scr.buffer[y]
            spans: list[str] = []
            cur_style: tuple[str, ...] | None = None
            cur_text: list[str] = []
            skip = False

            for x in range(cols):
                ch = row_buf[x]
                data = ch.data
                if skip:
                    skip = False
                    continue
                if data == "":
                    continue
                w = wcwidth(data[0]) if data else 1
                if w == 2:
                    skip = True

                fg = _resolve_color(ch.fg, default=default_fg)
                bg = _resolve_color(ch.bg, default=default_bg)
                if ch.reverse:
                    fg, bg = bg or default_bg, fg or default_fg
                styles: list[str] = []
                if fg:
                    styles.append(f"color:{fg}")
                if bg:
                    styles.append(f"background:{bg}")
                if ch.bold:
                    styles.append("font-weight:700")
                if ch.italics:
                    styles.append("font-style:italic")
                if ch.underscore:
                    styles.append("text-decoration:underline")
                st_key = tuple(styles)
                if st_key != cur_style:
                    _flush_span(spans, cur_style, cur_text)
                    cur_style = st_key
                cur_text.append(data)
            _flush_span(spans, cur_style, cur_text)
            lines_html.append("".join(spans) or " ")

    body = "\n".join(lines_html)
    return f"""<!doctype html>
<html lang="zh-TW">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    background: #070606;
    display: inline-block;
    padding: 18px;
    font-family: "JetBrains Mono", "Cascadia Code", "Consolas", "Noto Sans TC", "Microsoft JhengHei UI", monospace;
  }}
  .win {{
    background: {default_bg};
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 12px;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.65), inset 0 1px 0 rgba(255, 255, 255, 0.04);
    overflow: hidden;
  }}
  .bar {{
    height: 36px;
    padding: 0 14px;
    background: #141211;
    border-bottom: 1px solid rgba(255, 255, 255, 0.075);
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-family: "Inter", "Segoe UI Variable", "Noto Sans TC", "Microsoft JhengHei UI", system-ui, sans-serif;
    font-size: 12px;
    color: #a8a29e;
  }}
  .bar-left {{ display: flex; align-items: center; gap: 10px; }}
  .dots {{ display: flex; gap: 6px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; }}
  .dot.r {{ background: #f87171; opacity: 0.85; }}
  .dot.y {{ background: #fbbf24; opacity: 0.85; }}
  .dot.g {{ background: #34d399; opacity: 0.85; }}
  .title {{ color: #f3f1ef; font-weight: 600; }}
  .meta {{ font-size: 11px; color: #706b67; font-family: "JetBrains Mono", "Cascadia Code", Consolas, monospace; }}
  pre.term {{
    padding: 14px 16px;
    margin: 0;
    color: {default_fg};
    background: {default_bg};
    font-family: "JetBrains Mono", "Cascadia Code", "Consolas", "Noto Sans TC", "Microsoft JhengHei UI", monospace;
    font-size: 13.5px;
    line-height: 1.42;
    letter-spacing: 0;
    white-space: pre;
    overflow: hidden;
    font-variant-ligatures: none;
  }}
</style>
</head>
<body>
  <div class="win">
    <div class="bar">
      <div class="bar-left">
        <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
        <span class="title">{html.escape(title)}</span>
      </div>
      <span class="meta">{html.escape(subtitle)}</span>
    </div>
    <pre class="term">{body}</pre>
  </div>
</body>
</html>"""


def screenshot_terminal(page: Page, term: TerminalSession, out_path: Path, *, title: str) -> None:
    doc = render_terminal_html(term, title=title)
    page.set_content(doc, wait_until="load")
    page.wait_for_timeout(120)
    page.locator("body").screenshot(path=str(out_path))


def wait_for_prompt(term: TerminalSession, timeout: float = 45.0) -> None:
    term.wait_until(
        lambda: any(ln.startswith("❯") or ln.startswith("> ") or ln == ">" for ln in term.screen_lines()),
        timeout,
        "ready prompt",
    )
    term.wait_stable(0.6, timeout=15.0)


def make_tui_env(home: Path, base_url: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_"))
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home),
        AGENT_MODEL="sunset-coder-pro",
        OPENAI_BASE_URL=base_url,
        OPENAI_API_KEY="local-preview-key",
        PYTHONUTF8="1",
        TERM="xterm-256color",
    )
    return env


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture standalone Web Studio + 2x TUI preview screenshots."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_default_out_dir(),
        help="Output directory for PNG screenshots and manifest.json (default: temp dir).",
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
            "Playwright is required for ui_previews.py. "
            "Install with: uv sync --extra browser --extra test && uv run playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, object]] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    issues: list[str] = []

    def record(
        filename: str,
        title: str,
        category: str,
        viewport: str,
        state_verified: str,
        observation: str,
    ) -> None:
        fpath = out_dir / filename
        manifest.append(
            {
                "filename": filename,
                "title": title,
                "category": category,
                "viewport": viewport,
                "state_verified": state_verified,
                "observation": observation,
                "bytes": fpath.stat().st_size if fpath.is_file() else 0,
            }
        )

    llm = LoopbackLLMServer()
    llm.start()
    tmp_root = Path(tempfile.mkdtemp(prefix="penna_ui_previews_"))

    web_a_proc: subprocess.Popen[str] | None = None
    web_a_log: IO[str] | None = None
    web_b_proc: subprocess.Popen[str] | None = None
    web_b_log: IO[str] | None = None
    web_c_proc: subprocess.Popen[str] | None = None
    web_c_log: IO[str] | None = None

    try:
        with sync_playwright() as pw:
            browser = (
                pw.chromium.launch(headless=True, executable_path=str(args.chromium))
                if args.chromium is not None
                else pw.chromium.launch(headless=True)
            )

            # ----------------------------------------------------------
            # Server A: trusted workspace in default permission mode
            # ----------------------------------------------------------
            home_a = tmp_root / "home_a"
            penna_home_a = home_a / ".penna"
            penna_home_a.mkdir(parents=True, exist_ok=True)
            work_a = tmp_root / "workspace_a"
            init_git_repo(work_a)
            write_settings(penna_home_a, llm.base_url, permission_mode="default")

            web_a_proc, web_a_url, web_a_log = launch_penna_web(
                work_a, make_web_env(home_a, penna_home_a), tmp_root / "web_a.log"
            )
            _, projs_a = http_json(f"{web_a_url}/api/projects")
            pid_a = str((projs_a["projects"] if isinstance(projs_a, dict) else [])[0]["id"])
            http_json(
                f"{web_a_url}/api/projects/{pid_a}/trust",
                method="POST",
                payload={"decision": "remember"},
                origin=web_a_url,
            )

            ctx = browser.new_context(viewport={"width": 1280, "height": 820}, locale="zh-TW")
            page = ctx.new_page()
            page.on("console", lambda m: console_errors.append(f"[web_a] {m.text}") if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(f"[web_a] {e}"))

            page.goto(web_a_url, wait_until="domcontentloaded", timeout=30000)
            wait_for_app_ready(page)

            page.screenshot(path=str(out_dir / "01_web_welcome_idle.png"), full_page=False)
            record(
                "01_web_welcome_idle.png",
                "Web Welcome Idle",
                "web",
                "1280x820",
                "Fresh workspace welcome screen with idle composer, sidebar navigation, and active model pill",
                "Clean empty state ready for input",
            )
            print("[OK] 01_web_welcome_idle.png")

            composer = page.locator(".composer-input")
            composer.fill(f"請產生 Penna 架構盤點報告 ({LIVE_STREAM_MARKER})")
            composer.press("Enter")
            llm.state.thinking_only_ready.wait(timeout=15.0)
            stop_btn = page.locator("button.composer-send-btn.stop")
            stop_btn.wait_for(state="visible", timeout=10000)
            try:
                page.locator(".thinking-line, .thinking-content").first.wait_for(state="visible", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(300)
            page.screenshot(path=str(out_dir / "02b_web_thinking_live.png"), full_page=False)
            record(
                "02b_web_thinking_live.png",
                "Web Thinking Live",
                "web",
                "1280x820",
                "Pure active thinking/reasoning phase from real delta.reasoning_content SSE chunks before answer text begins",
                f"Stop button visible={stop_btn.is_visible()}",
            )
            print(f"[OK] 02b_web_thinking_live.png (stop_visible={stop_btn.is_visible()})")
            llm.state.thinking_only_release.set()

            llm.state.live_stream_ready.wait(timeout=15.0)
            try:
                page.locator("text=正在整理剩餘模組").wait_for(state="visible", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(350)
            page.screenshot(path=str(out_dir / "02_web_streaming_live.png"), full_page=False)
            stop_visible = stop_btn.is_visible()
            record(
                "02_web_streaming_live.png",
                "Web Streaming Live (Thinking + Text)",
                "web",
                "1280x820",
                "Mid-stream active generation with real reasoning_content thinking block and live Markdown text",
                f"Stop button visible={stop_visible}",
            )
            print(f"[OK] 02_web_streaming_live.png (stop_visible={stop_visible})")
            llm.state.live_stream_release.set()
            try:
                stop_btn.wait_for(state="hidden", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(300)

            # 03_web_tool_folded_done.png
            page.locator("button.new-chat-btn").click()
            page.wait_for_timeout(450)
            composer = page.locator(".composer-input")
            composer.fill(f"請先唯讀盤點專案進入點 ({FOLDED_TOOLS_MARKER})")
            composer.press("Enter")
            page.locator("text=需要我直接套用這個變更並建立").wait_for(state="visible", timeout=20000)
            page.wait_for_timeout(450)
            group_labels = [
                page.locator(".spine-group-label").nth(i).inner_text().strip()
                for i in range(page.locator(".spine-group-label").count())
            ]
            page.screenshot(path=str(out_dir / "03_web_tool_folded_done.png"), full_page=False)
            record(
                "03_web_tool_folded_done.png",
                "Web Tool Folded Done",
                "web",
                "1280x820",
                "Completed turn with consecutive read-only tools folded into ExplorationToolGroup cards plus code block",
                f"Folded groups: {group_labels}",
            )
            print(f"[OK] 03_web_tool_folded_done.png (groups={group_labels})")

            # 04_web_midstream_stopped.png
            page.locator("button.new-chat-btn").click()
            page.wait_for_timeout(450)
            composer = page.locator(".composer-input")
            composer.fill(f"Please generate a long report ({SLOW_STOP_MARKER})")
            composer.press("Enter")
            llm.state.slow_stop_started.wait(timeout=15.0)
            stop_btn = page.locator("button.composer-send-btn.stop")
            stop_btn.wait_for(state="visible", timeout=10000)
            page.wait_for_timeout(600)
            stop_btn.click()
            try:
                page.locator(".turn-status-notice").first.wait_for(state="visible", timeout=10000)
            except Exception:
                issues.append("Mid-stream stop notice did not appear in 04_web_midstream_stopped.png")
            page.wait_for_timeout(350)
            page.screenshot(path=str(out_dir / "04_web_midstream_stopped.png"), full_page=False)
            record(
                "04_web_midstream_stopped.png",
                "Web Mid-Stream Stopped",
                "web",
                "1280x820",
                "After clicking Stop mid-stream showing localized status pill without leaking internal prompt notes",
                "Captured live",
            )
            print("[OK] 04_web_midstream_stopped.png")

            # 05_web_approval_prompt.png
            page.locator("button.new-chat-btn").click()
            page.wait_for_timeout(450)
            composer = page.locator(".composer-input")
            composer.fill(f"請更新 src/app.py 新增 farewell 函式 ({APPROVAL_EDIT_MARKER})")
            composer.press("Enter")
            approval_dock = page.locator(".approval-dock")
            approval_dock.wait_for(state="visible", timeout=20000)
            page.wait_for_timeout(350)
            page.screenshot(path=str(out_dir / "05_web_approval_prompt.png"), full_page=False)
            approval_text = approval_dock.inner_text().replace("\n", " | ")[:160]
            record(
                "05_web_approval_prompt.png",
                "Web Interactive Approval Prompt",
                "web",
                "1280x820",
                "Active ApprovalBar paused on Edit tool call in default mode",
                approval_text,
            )
            print("[OK] 05_web_approval_prompt.png")

            page.locator(".approval-dock").get_by_role("button", name="允許這次").click()
            page.locator("text=已成功更新").wait_for(state="visible", timeout=20000)
            page.wait_for_timeout(500)

            # 10_web_rewind_timeline.png
            click_nav(page, "Rewind 時間軸")
            page.locator("text=對話輪次與對應檔案快照").wait_for(state="visible", timeout=10000)
            page.wait_for_timeout(500)
            rewind_text = page.locator(".panel-scroll").inner_text().replace("\n", " | ")[:180]
            page.screenshot(path=str(out_dir / "10_web_rewind_timeline.png"), full_page=False)
            record(
                "10_web_rewind_timeline.png",
                "Web Rewind Timeline",
                "web",
                "1280x820",
                "RewindPanel displaying completed edit turn and associated Git file checkpoint",
                rewind_text,
            )
            print("[OK] 10_web_rewind_timeline.png")

            # 07_web_files_editor.png
            click_nav(page, "檔案 & 預覽")
            src_dir = page.locator(".tree-row", has_text="src").first
            src_dir.wait_for(state="visible", timeout=10000)
            if page.locator(".tree-row", has_text="app.py").count() == 0:
                src_dir.click()
                page.wait_for_timeout(300)
            page.locator(".tree-row", has_text="app.py").first.click()
            editor = page.locator(".split-right textarea.code-editor")
            editor.wait_for(state="visible", timeout=10000)
            editor.fill(editor.input_value().rstrip() + "\n# preview edit\n")
            page.wait_for_timeout(300)
            save_btn = page.locator(".topbar").get_by_role("button", name="儲存")
            save_enabled = save_btn.is_enabled() if save_btn.count() else False
            page.screenshot(path=str(out_dir / "07_web_files_editor.png"), full_page=False)
            record(
                "07_web_files_editor.png",
                "Web Files Code Editor",
                "web",
                "1280x820",
                "FilesView displaying edited src/app.py in code editor with Save button enabled",
                f"Save enabled={save_enabled}",
            )
            print(f"[OK] 07_web_files_editor.png (save_enabled={save_enabled})")

            # 13_web_models_settings.png
            page.locator("button", has_text="設定與模型").first.click()
            page.locator("text=模型與路由").wait_for(state="visible", timeout=10000)
            page.wait_for_timeout(500)
            page.screenshot(path=str(out_dir / "13_web_models_settings.png"), full_page=False)
            record(
                "13_web_models_settings.png",
                "Web Models & Routing Settings",
                "web",
                "1280x820",
                "ModelsSettingsPanel showing Tier 1 (sunset-pro) and Tier 2 (local-fast) nodes and role routing",
                "Both Tier 1 and Tier 2 nodes visible with lead/fast/subagent bindings",
            )
            print("[OK] 13_web_models_settings.png")

            ctx.close()
            stop_proc(web_a_proc, web_a_log)
            web_a_proc = None
            web_a_log = None

            # ----------------------------------------------------------
            # Server C: bypassPermissions for subagents, >2MB file, memory, plugins
            # ----------------------------------------------------------
            home_c = tmp_root / "home_c"
            penna_home_c = home_c / ".penna"
            penna_home_c.mkdir(parents=True, exist_ok=True)
            work_c = tmp_root / "workspace_c"
            init_git_repo(work_c)
            big_file = work_c / "large_2_5mb.txt"
            line = "Dogfood large file line 0123456789abcdef0123456789abcdef\n"
            repeats = (2 * 1024 * 1024 + 512 * 1024) // len(line.encode("utf-8")) + 1
            big_file.write_bytes((line * repeats).encode("utf-8"))
            plugin_src = tmp_root / "dogfood_pack_src"
            make_plugin_pack(plugin_src, version="1.0.0", hook_msg="hook-v1")
            write_settings(penna_home_c, llm.base_url, permission_mode="bypassPermissions")
            mem_root_c = populate_memory_store(penna_home_c, work_c, count=25)

            web_c_proc, web_c_url, web_c_log = launch_penna_web(
                work_c, make_web_env(home_c, penna_home_c), tmp_root / "web_c.log"
            )
            _, projs_c = http_json(f"{web_c_url}/api/projects")
            pid_c = str((projs_c["projects"] if isinstance(projs_c, dict) else [])[0]["id"])
            http_json(
                f"{web_c_url}/api/projects/{pid_c}/trust",
                method="POST",
                payload={"decision": "remember"},
                origin=web_c_url,
            )

            ctx_c = browser.new_context(viewport={"width": 1280, "height": 840}, locale="zh-TW")
            page_c = ctx_c.new_page()
            page_c.on("console", lambda m: console_errors.append(f"[web_c] {m.text}") if m.type == "error" else None)
            page_c.on("pageerror", lambda e: page_errors.append(f"[web_c] {e}"))
            page_c.goto(web_c_url, wait_until="domcontentloaded", timeout=30000)
            wait_for_app_ready(page_c)

            # 06b_web_subagent_chat_live.png + 06_web_subagents_retained.png
            llm.state.reset_subagents()
            composer_c = page_c.locator(".composer-input")
            composer_c.fill(f"Launch two background subagents ({SPAWN_SUBAGENTS_MARKER})")
            composer_c.press("Enter")
            llm.state.sub_fast_started.wait(timeout=15.0)
            llm.state.sub_slow_started.wait(timeout=15.0)
            page_c.locator(".turn-prose", has_text="Both background subagents").wait_for(
                state="visible", timeout=15000
            )
            page_c.locator("button.composer-send-btn.stop").wait_for(state="hidden", timeout=15000)
            page_c.wait_for_timeout(400)
            bg_placeholder = composer_c.get_attribute("placeholder") or ""
            page_c.screenshot(path=str(out_dir / "06b_web_subagent_chat_live.png"), full_page=False)
            record(
                "06b_web_subagent_chat_live.png",
                "Web Chat Background Subagent Live",
                "web",
                "1280x840",
                "Chat view after main turn completes while Slow analyzer runs in background with Agent steps + composer hint",
                f"composer_placeholder={bg_placeholder}",
            )
            print(f"[OK] 06b_web_subagent_chat_live.png (placeholder={bg_placeholder[:40]})")

            click_nav(page_c, "Subagents")
            llm.state.sub_fast_done.wait(timeout=10.0)
            llm.state.sub_slow_release.set()
            elapsed_since_fast = time.monotonic() - (llm.state.sub_fast_done_at or time.monotonic())
            wait_needed = max(0.0, 6.4 - elapsed_since_fast)
            if wait_needed > 0:
                page_c.wait_for_timeout(int(wait_needed * 1000))
            llm.state.sub_slow_done.wait(timeout=10.0)
            page_c.wait_for_timeout(500)
            fast_card = page_c.locator(".split-left .card", has_text="Fast inspector").first
            if fast_card.count() > 0 and fast_card.is_visible():
                fast_card.click()
                page_c.wait_for_timeout(500)
            page_c.screenshot(path=str(out_dir / "06_web_subagents_retained.png"), full_page=False)
            record(
                "06_web_subagents_retained.png",
                "Web Subagents Retained",
                "web",
                "1280x840",
                "SubagentsPanel with retained completed fast/slow subagents past 5s and detail timeline open",
                "Captured live",
            )
            print("[OK] 06_web_subagents_retained.png")

            # 06c_web_subagent_failed_and_system.png
            click_nav(page_c, "對話")
            composer_c = page_c.locator(".composer-input")
            composer_c.wait_for(state="visible", timeout=10000)
            composer_c.fill(f"Launch failing & live subagents ({SPAWN_SUBAGENT_FAIL_MARKER})")
            composer_c.press("Enter")
            llm.state.sub_fail_done.wait(timeout=15.0)
            llm.state.sub_live_started.wait(timeout=15.0)
            page_c.locator(".turn-prose", has_text="Failing auditor").wait_for(
                state="visible", timeout=15000
            )
            click_nav(page_c, "Subagents")
            fail_card = page_c.locator(".split-left .card", has_text="Failing auditor").first
            fail_card.wait_for(state="visible", timeout=15000)
            fail_card.click()
            page_c.locator(".split-right .badge-danger", has_text="錯誤：").wait_for(
                state="visible", timeout=10000
            )
            page_c.wait_for_timeout(350)
            page_c.screenshot(path=str(out_dir / "06c_web_subagent_failed_and_system.png"), full_page=False)
            record(
                "06c_web_subagent_failed_and_system.png",
                "Web Subagents Failed & Active",
                "web",
                "1280x840",
                "SubagentsPanel showing failed subagent (red error badge + detail error banner) alongside active and completed rows",
                "Captured live",
            )
            print("[OK] 06c_web_subagent_failed_and_system.png")
            llm.state.sub_live_release.set()
            llm.state.sub_live_done.wait(timeout=10.0)

            # 08_web_files_2mb_readonly.png
            click_nav(page_c, "檔案 & 預覽")
            page_c.locator(".tree-row", has_text="large_2_5mb.txt").first.click()
            page_c.locator(".empty-pane-title", has_text="檔案過大").wait_for(state="visible", timeout=10000)
            page_c.wait_for_timeout(300)
            page_c.screenshot(path=str(out_dir / "08_web_files_2mb_readonly.png"), full_page=False)
            record(
                "08_web_files_2mb_readonly.png",
                "Web Files >2MB Read-Only",
                "web",
                "1280x840",
                "FilesView protecting a 2.50 MiB file in read-only mode with Save disabled",
                "Captured live",
            )
            print("[OK] 08_web_files_2mb_readonly.png")

            # 09_web_memory_25_topics.png
            click_nav(page_c, "記憶")
            page_c.locator(".split-left .tree-row", has_text="Topic 12 Note").first.wait_for(
                state="visible", timeout=10000
            )
            page_c.locator(".split-left .tree-row", has_text="Topic 12 Note").first.click()
            page_c.wait_for_timeout(350)
            page_c.locator(".topbar").get_by_role("button", name="驗證").click()
            page_c.wait_for_timeout(700)
            page_c.screenshot(path=str(out_dir / "09_web_memory_25_topics.png"), full_page=False)
            record(
                "09_web_memory_25_topics.png",
                "Web Memory 25 Topics",
                "web",
                "1280x840",
                "MemoryPanel displaying 25 project memory topics with Topic 12 selected and verified",
                "Captured live",
            )
            print("[OK] 09_web_memory_25_topics.png")

            # 09b_web_memory_integrity_and_consolidate.png
            page_c.wait_for_timeout(4200)
            tamper_memory_store(mem_root_c)
            page_c.locator(".split-left .tree-row", has_text="MEMORY.md").first.click()
            page_c.wait_for_timeout(250)
            page_c.locator(".topbar").get_by_role("button", name="驗證").click()
            page_c.locator(".topbar .badge-warn", has_text="雜湊差異").wait_for(
                state="visible", timeout=10000
            )
            page_c.locator(".split-right .card", has_text="失效連結").wait_for(
                state="visible", timeout=10000
            )
            page_c.locator(".toast.error", has_text="發現差異").last.wait_for(
                state="visible", timeout=10000
            )
            page_c.wait_for_timeout(300)
            page_c.screenshot(path=str(out_dir / "09b_web_memory_integrity_and_consolidate.png"), full_page=False)
            # Also exercise live consolidation endpoint end-to-end
            page_c.locator(".topbar").get_by_role("button", name="整理合併").click()
            page_c.locator(".toast", has_text="記憶整併完成").last.wait_for(
                state="visible", timeout=15000
            )
            consolidate_toast = page_c.locator(".toast", has_text="記憶整併完成").last.inner_text().strip()
            record(
                "09b_web_memory_integrity_and_consolidate.png",
                "Web Memory Integrity Anomalies & Consolidate",
                "web",
                "1280x840",
                "MemoryPanel showing SHA-256 mismatch badge, broken-link + orphan warning card, and verify error toast (consolidate also verified live)",
                f"consolidate_toast={consolidate_toast}",
            )
            print(f"[OK] 09b_web_memory_integrity_and_consolidate.png ({consolidate_toast})")

            # 15a_web_compact_running.png, 15b_web_compact_done.png, 15c_web_compact_error.png
            page_c.wait_for_timeout(4500)
            click_nav(page_c, "對話")
            composer_c = page_c.locator(".composer-input")
            composer_c.wait_for(state="visible", timeout=10000)
            composer_c.fill("/new")
            composer_c.press("Enter")
            page_c.wait_for_timeout(600)
            seed_web_compact_turns(page_c)

            llm.state.reset_compaction()
            composer_c.fill(f"/compact {COMPACT_HOLD_MARKER}")
            composer_c.press("Enter")
            llm.state.compact_started.wait(timeout=15.0)
            slash_card = page_c.locator(".slash-result-card")
            slash_card.locator(".slash-result-loading").wait_for(
                state="visible", timeout=10000
            )
            page_c.wait_for_timeout(300)
            page_c.screenshot(path=str(out_dir / "15a_web_compact_running.png"), full_page=False)
            record(
                "15a_web_compact_running.png",
                "Web Manual /compact Running",
                "web",
                "1280x840",
                "SlashResultCard showing live spinner auto-scrolled into view while loopback summary endpoint is held open on Event",
                "Captured live",
            )
            print("[OK] 15a_web_compact_running.png")

            llm.state.compact_release.set()
            slash_card.locator(".slash-result-loading").wait_for(
                state="hidden", timeout=15000
            )
            slash_card.filter(has_text="→").wait_for(
                state="visible", timeout=10000
            )
            page_c.wait_for_timeout(350)
            compact_done_text = (
                slash_card.inner_text().replace("\n", " | ").strip()
            )
            page_c.screenshot(path=str(out_dir / "15b_web_compact_done.png"), full_page=False)
            record(
                "15b_web_compact_done.png",
                "Web Manual /compact Done",
                "web",
                "1280x840",
                "SlashResultCard displaying completed compaction token reduction (tokens_before -> tokens_after) auto-scrolled into view",
                compact_done_text[:160],
            )
            print(f"[OK] 15b_web_compact_done.png ({compact_done_text[:60]})")

            # 09c_web_memory_pills_and_compaction_reload.png
            # Use a fresh session with 1 bulky turn + 2 compact turns so compaction summarizes
            # the bulky turn while keeping only concise tail turns — ensuring the reloaded
            # CompactionBoundaryDivider and MemoryEventPills fit together in one viewport.
            composer_c.fill("/new")
            composer_c.press("Enter")
            page_c.wait_for_timeout(600)
            composer_c = page_c.locator(".composer-input")
            for prompt, sentinel in (
                (f"Run phase 1 audit ({COMPACT_SEED_1})", "模組盤點結束"),
                (f"Summarize readiness ({COMPACT_SEED_3})", "可執行壓縮"),
                (
                    f"請參照既有專案記憶檢核 Topic 01 Note 與 Topic 02 Note 架構邊界 ({MEMORY_RECALL_MARKER})",
                    "完成模組邊界檢核",
                ),
            ):
                composer_c.fill(prompt)
                composer_c.press("Enter")
                page_c.locator(".turn-prose", has_text=sentinel).last.wait_for(
                    state="visible", timeout=20000
                )
                page_c.locator("button.composer-send-btn.stop").wait_for(
                    state="hidden", timeout=15000
                )
                page_c.wait_for_timeout(200)

            composer_c.fill(f"/compact {COMPACT_OK_MARKER}")
            composer_c.press("Enter")
            slash_card_09c = page_c.locator(".slash-result-card").filter(has_text="→")
            slash_card_09c.wait_for(state="visible", timeout=15000)
            page_c.wait_for_timeout(350)

            page_c.reload(wait_until="domcontentloaded", timeout=30000)
            wait_for_app_ready(page_c)
            compaction_div = page_c.locator(".compaction-divider-block").first
            recall_pill = page_c.locator(".harness-memory-pill", has_text="MemoryRecall").first
            compaction_div.wait_for(state="visible", timeout=15000)
            recall_pill.wait_for(state="visible", timeout=15000)
            page_c.wait_for_timeout(300)

            # Trigger live manual consolidation so a compact MemoryConsolidate pill also arrives over WS.
            consolidate_status, _ = http_json(
                f"{web_c_url}/api/projects/{pid_c}/memory/consolidate",
                method="POST",
                payload={},
                origin=web_c_url,
            )
            consolidate_pill = page_c.locator(
                ".harness-memory-pill", has_text="MemoryConsolidate"
            ).first
            if consolidate_status == 200:
                try:
                    consolidate_pill.wait_for(state="visible", timeout=10000)
                except Exception:
                    pass

            compaction_btn = compaction_div.locator("button.compaction-pill").first
            if compaction_btn.count() > 0 and compaction_btn.is_visible():
                compaction_btn.click()
                page_c.wait_for_timeout(200)
            recall_pill.click()
            page_c.wait_for_timeout(250)

            pill_count = page_c.locator(".harness-memory-pill").count()
            divider_count = page_c.locator(".compaction-divider-block").count()
            div_box = compaction_div.bounding_box()
            recall_box = recall_pill.bounding_box()
            vp = page_c.viewport_size or {"width": 1280, "height": 840}
            if (
                pill_count == 0
                or divider_count == 0
                or div_box is None
                or recall_box is None
                or div_box["y"] < 0
                or recall_box["y"] + recall_box["height"] > vp["height"]
            ):
                issues.append(
                    f"09c viewport framing issue: pills={pill_count}, dividers={divider_count}, "
                    f"div_box={div_box}, recall_box={recall_box}"
                )
            page_c.screenshot(
                path=str(out_dir / "09c_web_memory_pills_and_compaction_reload.png"),
                full_page=False,
            )
            record(
                "09c_web_memory_pills_and_compaction_reload.png",
                "Web MemoryEventPill & Reloaded CompactionBoundaryDivider",
                "web",
                "1280x840",
                "After page.reload() on compacted session: expanded CompactionBoundaryDivider (restored summary preview), expanded MemoryRecall pill, and compact MemoryConsolidate pill all in frame",
                f"pills={pill_count}, dividers={divider_count}, consolidate_status={consolidate_status}",
            )
            print(
                f"[OK] 09c_web_memory_pills_and_compaction_reload.png (pills={pill_count}, dividers={divider_count})"
            )

            # 15c_web_compact_error.png
            composer_c = page_c.locator(".composer-input")
            composer_c.fill("/new")
            composer_c.press("Enter")
            page_c.wait_for_timeout(600)
            seed_web_compact_turns(page_c)
            composer_c.fill(f"/compact {COMPACT_FAIL_MARKER}")
            composer_c.press("Enter")
            slash_card_err = page_c.locator(".slash-result-card", has_text="摘要失敗")
            slash_card_err.wait_for(
                state="visible", timeout=15000
            )
            page_c.wait_for_timeout(350)
            compact_err_text = (
                slash_card_err.inner_text().replace("\n", " | ").strip()
            )
            page_c.screenshot(path=str(out_dir / "15c_web_compact_error.png"), full_page=False)
            record(
                "15c_web_compact_error.png",
                "Web /compact Failure & Fallback",
                "web",
                "1280x840",
                "SlashResultCard showing compaction summary failure response when summary endpoint errors",
                compact_err_text[:160],
            )
            print(f"[OK] 15c_web_compact_error.png ({compact_err_text[:60]})")

            # 11_web_plugins_wide_toast.png
            click_nav(page_c, "插件")
            install_input = page_c.locator("input[placeholder*='本機路徑']")
            install_input.wait_for(state="visible", timeout=10000)
            install_input.fill(str(plugin_src))
            page_c.get_by_role("button", name="安裝").click()
            approve_btn = page_c.get_by_role("button", name="核准 Hooks/MCP").first
            approve_btn.wait_for(state="visible", timeout=15000)
            approve_btn.click()
            page_c.get_by_role("button", name="已核准執行").first.wait_for(state="visible", timeout=10000)
            page_c.wait_for_timeout(4600)
            make_plugin_pack(plugin_src, version="1.1.0", hook_msg="hook-v2-modified")
            page_c.locator(".flat-row").first.get_by_role("button", name="更新").click()
            page_c.locator(".toast").last.wait_for(state="visible", timeout=10000)
            page_c.wait_for_timeout(300)
            page_c.screenshot(path=str(out_dir / "11_web_plugins_wide_toast.png"), full_page=False)
            record(
                "11_web_plugins_wide_toast.png",
                "Web Plugins Wide + Toast",
                "web",
                "1280x840",
                "PluginsPanel after upgrading dogfood-pack v1.0.0 -> v1.1.0 with concise re-approval toast",
                "Captured live",
            )
            print("[OK] 11_web_plugins_wide_toast.png")

            # 12_web_plugins_narrow_600.png
            page_c.wait_for_timeout(4200)
            page_c.set_viewport_size({"width": 600, "height": 800})
            page_c.wait_for_timeout(400)
            page_c.screenshot(path=str(out_dir / "12_web_plugins_narrow_600.png"), full_page=False)
            record(
                "12_web_plugins_narrow_600.png",
                "Web Plugins Narrow (600px)",
                "web",
                "600x800",
                "PluginsPanel responsive layout at 600px narrow viewport with zero horizontal overflow",
                "Captured live",
            )
            print("[OK] 12_web_plugins_narrow_600.png")

            ctx_c.close()
            stop_proc(web_c_proc, web_c_log)
            web_c_proc = None
            web_c_log = None

            # ----------------------------------------------------------
            # Server B: untrusted workspace trust downgrade banner
            # ----------------------------------------------------------
            home_b = tmp_root / "home_b"
            penna_home_b = home_b / ".penna"
            penna_home_b.mkdir(parents=True, exist_ok=True)
            work_b = tmp_root / "workspace_b"
            init_git_repo(work_b)
            proj_cfg_dir = work_b / ".penna"
            proj_cfg_dir.mkdir(exist_ok=True)
            (proj_cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "permissions": {
                            "allow": ["Bash(pytest *)", "Bash(git status)"],
                            "defaultMode": "acceptEdits",
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            write_settings(penna_home_b, llm.base_url, permission_mode="default")

            web_b_proc, web_b_url, web_b_log = launch_penna_web(
                work_b, make_web_env(home_b, penna_home_b), tmp_root / "web_b.log"
            )
            ctx_b = browser.new_context(viewport={"width": 1280, "height": 820}, locale="zh-TW")
            page_b = ctx_b.new_page()
            page_b.on("console", lambda m: console_errors.append(f"[web_b] {m.text}") if m.type == "error" else None)
            page_b.on("pageerror", lambda e: page_errors.append(f"[web_b] {e}"))

            page_b.goto(web_b_url, wait_until="domcontentloaded", timeout=30000)
            wait_for_app_ready(page_b)
            keep_restricted_btn = page_b.get_by_role("button", name="保持受限模式")
            if keep_restricted_btn.count() > 0 and keep_restricted_btn.first.is_visible():
                keep_restricted_btn.first.click()
                page_b.wait_for_timeout(400)
            banner = page_b.locator(".trust-downgrade-banner")
            try:
                banner.wait_for(state="visible", timeout=10000)
            except Exception:
                issues.append("Trust downgrade banner did not appear automatically on untrusted workspace")
            banner_text = banner.inner_text().replace("\n", " | ").strip() if banner.count() else "MISSING"
            page_b.screenshot(path=str(out_dir / "14_web_trust_downgrade_banner.png"), full_page=False)
            record(
                "14_web_trust_downgrade_banner.png",
                "Web Trust Downgrade Banner",
                "web",
                "1280x820",
                "Untrusted workspace displaying TrustDowngradeBanner explaining stripped allow rules and clamped mode",
                banner_text,
            )
            print(f"[OK] 14_web_trust_downgrade_banner.png ({banner_text[:80]})")

            ctx_b.close()
            stop_proc(web_b_proc, web_b_log)
            web_b_proc = None
            web_b_log = None

            # ----------------------------------------------------------
            # Live PTY/ConPTY TUI captures rendered at 2x scale
            # ----------------------------------------------------------
            tui_ctx = browser.new_context(viewport={"width": 1280, "height": 820}, device_scale_factor=2)
            tui_page = tui_ctx.new_page()

            home_t1 = tmp_root / "home_t1"
            work_t1 = tmp_root / "work_t1"
            home_t1.mkdir()
            work_t1.mkdir()
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t1)],
                make_tui_env(home_t1, llm.base_url),
                work_t1,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "15_tui_welcome_idle.png",
                    title="Penna TUI — Welcome & Idle Composer",
                )
                record(
                    "15_tui_welcome_idle.png",
                    "TUI Welcome Idle",
                    "tui",
                    "100x30 @2x",
                    "Fullscreen PTY TUI welcome banner, idle composer prompt, and bottom status bar",
                    "Rendered directly from live pyte screen buffer with ANSI attributes",
                )
                print("[OK] 15_tui_welcome_idle.png")

                term.send("SLOW_TEST" + ENTER)
                term.wait_until(
                    lambda: any(
                        k in term.screen_text() for k in ("思考中", "檢查步驟", "回覆中", "Esc 中斷")
                    ),
                    timeout=20.0,
                    what="TUI live thinking/streaming activity bar",
                )
                time.sleep(0.9)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "16_tui_streaming_live.png",
                    title="Penna TUI — Active Thinking & Streaming",
                )
                scr_now = term.screen_text()
                has_streaming_bar = any(k in scr_now for k in ("思考中", "回覆中", "Esc 中斷"))
                record(
                    "16_tui_streaming_live.png",
                    "TUI Thinking & Streaming Live",
                    "tui",
                    "100x30 @2x",
                    "Active TUI streaming emitting real delta.reasoning_content chunks",
                    f"activity_bar_visible={has_streaming_bar}",
                )
                print(f"[OK] 16_tui_streaming_live.png (indicator={has_streaming_bar})")

                term.send(ESC)
                time.sleep(1.0)
                term.send("FOLLOWUP_TEST" + ENTER)
                term.wait_for("已收到後續指令", timeout=30.0)
                term.wait_stable(0.5, timeout=15.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "17_tui_interrupted_and_followup.png",
                    title="Penna TUI — Interrupted & Follow-up",
                )
                has_interrupted = "已中斷" in term.screen_text()
                record(
                    "17_tui_interrupted_and_followup.png",
                    "TUI Interrupted & Follow-up",
                    "tui",
                    "100x30 @2x",
                    "After pressing Esc mid-stream followed by a completed subsequent turn",
                    f"interrupted_marker_visible={has_interrupted}",
                )
                print(f"[OK] 17_tui_interrupted_and_followup.png (interrupted={has_interrupted})")
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            home_t2 = tmp_root / "home_t2"
            work_t2 = tmp_root / "work_t2"
            home_t2.mkdir()
            work_t2.mkdir()
            mem_dir = home_t2 / "projects" / sanitize_path_key(str(git_repo_root(work_t2))) / "memory"
            mem_dir.mkdir(parents=True, exist_ok=True)
            index_lines = ["# Project Memory", ""]
            for i in range(1, 31):
                fname = f"topic_{i:02d}.md"
                (mem_dir / fname).write_text(
                    f"---\nname: Topic {i:02d}\ndescription: Preview memory entry {i:02d}\ntype: project\n---\n\nNote {i:02d}\n",
                    encoding="utf-8",
                )
                index_lines.append(f"- [Topic {i:02d}]({fname}) — Preview memory entry {i:02d}")
            (mem_dir / "MEMORY.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")

            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t2)],
                make_tui_env(home_t2, llm.base_url),
                work_t2,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send("/memory" + ENTER)
                term.wait_for("記憶管理", timeout=15.0)
                term.wait_stable(0.5, timeout=10.0)
                for _ in range(28):
                    term.send(DOWN)
                    time.sleep(0.04)
                term.wait_stable(0.4, timeout=10.0)
                m = re.search(r"第\s*\d+[–-]\d+\s*/\s*\d+\s*筆", term.screen_text())
                indicator = m.group(0) if m else "NOT FOUND"
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "18_tui_memory_panel_scroll.png",
                    title="Penna TUI — /memory Panel (Scrolled 30 Topics)",
                )
                record(
                    "18_tui_memory_panel_scroll.png",
                    "TUI Memory Panel Scrolled",
                    "tui",
                    "100x30 @2x",
                    "TUI /memory panel with 30 topics scrolled down showing pagination range indicator",
                    f"Range indicator: {indicator}",
                )
                print(f"[OK] 18_tui_memory_panel_scroll.png (indicator={indicator})")
                term.send(ESC)
                time.sleep(0.4)
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            home_t3 = tmp_root / "home_t3"
            work_t3 = tmp_root / "work_t3"
            home_t3.mkdir()
            work_t3.mkdir()
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t3)],
                make_tui_env(home_t3, llm.base_url),
                work_t3,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send(f"/model add badnode {llm.base_url} fake --timeout inf" + ENTER)
                term.wait_for("--timeout", timeout=15.0)
                term.wait_stable(0.4, timeout=10.0)
                term.send("/config set temperature 100" + ENTER)
                time.sleep(0.8)
                term.wait_stable(0.5, timeout=10.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "19_tui_model_param_guard.png",
                    title="Penna TUI — /model & /config Parameter Guard",
                )
                record(
                    "19_tui_model_param_guard.png",
                    "TUI Parameter Guard",
                    "tui",
                    "100x30 @2x",
                    "TUI rejecting invalid `/model add --timeout inf` and `/config set temperature 100` cleanly",
                    "Validation errors rendered inline without crashing session",
                )
                print("[OK] 19_tui_model_param_guard.png")
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            # 20_tui_subagent_live_dock.png + 21_tui_jobs_panel.png
            home_t4 = tmp_root / "home_t4"
            penna_home_t4 = home_t4 / ".penna"
            penna_home_t4.mkdir(parents=True, exist_ok=True)
            work_t4 = tmp_root / "work_t4"
            work_t4.mkdir()
            write_settings(penna_home_t4, llm.base_url, permission_mode="bypassPermissions")
            llm.state.reset_subagents()
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t4)],
                make_tui_settings_env(home_t4, penna_home_t4),
                work_t4,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send(f"Spawn subagents ({SPAWN_SUBAGENTS_ALL_MARKER})" + ENTER)
                llm.state.sub_fast_done.wait(timeout=20.0)
                llm.state.sub_slow_started.wait(timeout=20.0)
                llm.state.sub_fail_done.wait(timeout=20.0)
                term.wait_until(
                    lambda: "● main" in term.screen_text() and "◯" in term.screen_text(),
                    timeout=20.0,
                    what="TUI Live Task Dock (● main + ◯ running subagent)",
                )
                time.sleep(0.4)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "20_tui_subagent_live_dock.png",
                    title="Penna TUI — Live Subagent & Task Dock",
                )
                dock_vis = "● main" in term.screen_text() and "◯" in term.screen_text()
                record(
                    "20_tui_subagent_live_dock.png",
                    "TUI Live Subagent & Task Dock",
                    "tui",
                    "100x30 @2x",
                    "TUI showing AgentCard in transcript, Live Task Dock footer (● main + running subagent), and status bar agent count",
                    f"dock_visible={dock_vis}",
                )
                print(f"[OK] 20_tui_subagent_live_dock.png (dock={dock_vis})")

                term.send("/jobs" + ENTER)
                term.wait_until(
                    lambda: "背景活動檢視" in term.screen_text() and "General" in term.screen_text(),
                    timeout=15.0,
                    what="TUI /jobs Activity Panel",
                )
                time.sleep(0.4)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "21_tui_jobs_panel.png",
                    title="Penna TUI — /jobs Background Activity Panel",
                )
                record(
                    "21_tui_jobs_panel.png",
                    "TUI /jobs Activity Panel",
                    "tui",
                    "100x30 @2x",
                    "TUI /jobs Activity Panel displaying running, completed, and failed subagents",
                    "Captured live while Slow analyzer is active",
                )
                print("[OK] 21_tui_jobs_panel.png")
                term.send(ESC)
                llm.state.sub_slow_release.set()
                llm.state.sub_slow_done.wait(timeout=10.0)
                time.sleep(0.3)
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            # 22_tui_memory_integrity_issues.png + 22b_tui_memory_status.png
            home_t5 = tmp_root / "home_t5"
            penna_home_t5 = home_t5 / ".penna"
            penna_home_t5.mkdir(parents=True, exist_ok=True)
            work_t5 = tmp_root / "work_t5"
            work_t5.mkdir()
            write_settings(penna_home_t5, llm.base_url, permission_mode="bypassPermissions")
            mem_root_t5 = populate_memory_store(penna_home_t5, work_t5, count=12)
            tamper_memory_store(mem_root_t5)
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t5)],
                make_tui_settings_env(home_t5, penna_home_t5),
                work_t5,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send("/memory" + ENTER)
                term.wait_for("外部修改", timeout=15.0)
                term.wait_stable(0.4, timeout=10.0)
                # Focus toolbar [驗證] and press Enter so missing files (遺失) are also surfaced in-panel.
                term.send(UP)
                time.sleep(0.15)
                term.send(ENTER)
                term.wait_for("遺失", timeout=15.0)
                term.wait_stable(0.4, timeout=10.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "22_tui_memory_integrity_issues.png",
                    title="Penna TUI — /memory Integrity Anomalies",
                )
                scr_mem = term.screen_text()
                record(
                    "22_tui_memory_integrity_issues.png",
                    "TUI /memory Integrity Issues",
                    "tui",
                    "100x30 @2x",
                    "TUI /memory panel displaying external modification (red), untracked (yellow), and missing (red) anomalies",
                    f"modified={'外部修改' in scr_mem}, untracked={'未追蹤' in scr_mem}, missing={'遺失' in scr_mem}",
                )
                print("[OK] 22_tui_memory_integrity_issues.png")
                term.send(ESC)
                wait_for_prompt(term, timeout=15.0)

                seed_tui_compact_turns(term)
                term.send(f"/compact {COMPACT_OK_MARKER}" + ENTER)
                term.wait_for("上下文已壓縮", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                term.send("/memory status" + ENTER)
                term.wait_for("記憶運作狀態", timeout=15.0)
                term.wait_stable(0.5, timeout=10.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "22b_tui_memory_status.png",
                    title="Penna TUI — /memory status",
                )
                scr_st = term.screen_text()
                record(
                    "22b_tui_memory_status.png",
                    "TUI /memory status",
                    "tui",
                    "100x30 @2x",
                    "TUI /memory status table showing recall mode, extraction route (tier -> local-fast), watermark, and recent pre_compact outcome",
                    f"has_route={'local-fast' in scr_st}, has_recent={'最近一次萃取' in scr_st}",
                )
                print("[OK] 22b_tui_memory_status.png")
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            # 22c_tui_memory_lifecycle_markers.png
            home_t5b = tmp_root / "home_t5b"
            penna_home_t5b = home_t5b / ".penna"
            penna_home_t5b.mkdir(parents=True, exist_ok=True)
            work_t5b = tmp_root / "work_t5b"
            work_t5b.mkdir()
            write_settings(penna_home_t5b, llm.base_url, permission_mode="bypassPermissions")
            populate_memory_store(penna_home_t5b, work_t5b, count=6)
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t5b)],
                make_tui_settings_env(home_t5b, penna_home_t5b),
                work_t5b,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                term.send(
                    f"請參照 Topic 01 Note 與 Topic 02 Note 檢核架構邊界 ({MEMORY_RECALL_MARKER})"
                    + ENTER
                )
                term.wait_for("MemoryRecall(", timeout=30.0)
                term.wait_for("完成模組邊界檢核", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                term.send("/memory consolidate" + ENTER)
                term.wait_for("整併完成", timeout=20.0)
                wait_for_prompt(term, timeout=15.0)
                scr_ml = term.screen_text()
                has_recall = "MemoryRecall(" in scr_ml
                has_consolidate = "整併完成" in scr_ml
                if not has_recall:
                    issues.append("22c_tui_memory_lifecycle_markers.png missing MemoryRecall(")
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "22c_tui_memory_lifecycle_markers.png",
                    title="Penna TUI — Memory Lifecycle Markers (Recall & Consolidate)",
                )
                record(
                    "22c_tui_memory_lifecycle_markers.png",
                    "TUI Memory Lifecycle Markers",
                    "tui",
                    "100x30 @2x",
                    "TUI single-line `· MemoryRecall(...)` transcript marker on auto recall followed by `/memory consolidate`",
                    f"has_recall={has_recall}, has_consolidate={has_consolidate}",
                )
                print(
                    f"[OK] 22c_tui_memory_lifecycle_markers.png (recall={has_recall}, consolidate={has_consolidate})"
                )
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            # 23_tui_compaction_success.png
            home_t6 = tmp_root / "home_t6"
            penna_home_t6 = home_t6 / ".penna"
            penna_home_t6.mkdir(parents=True, exist_ok=True)
            work_t6 = tmp_root / "work_t6"
            work_t6.mkdir()
            write_settings(penna_home_t6, llm.base_url, permission_mode="bypassPermissions")
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t6)],
                make_tui_settings_env(home_t6, penna_home_t6),
                work_t6,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                seed_tui_compact_turns(term)
                term.send(f"/compact {COMPACT_OK_MARKER}" + ENTER)
                term.wait_for("上下文已壓縮", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "23_tui_compaction_success.png",
                    title="Penna TUI — /compact Success",
                )
                record(
                    "23_tui_compaction_success.png",
                    "TUI Compaction Success",
                    "tui",
                    "100x30 @2x",
                    "TUI /compact showing purple summarizing + compacted token reduction lines and updated status bar ctx gauge",
                    "Captured live",
                )
                print("[OK] 23_tui_compaction_success.png")
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            # 24_tui_compaction_problem.png
            home_t7 = tmp_root / "home_t7"
            penna_home_t7 = home_t7 / ".penna"
            penna_home_t7.mkdir(parents=True, exist_ok=True)
            work_t7 = tmp_root / "work_t7"
            work_t7.mkdir()
            write_settings(penna_home_t7, llm.base_url, permission_mode="bypassPermissions")
            llm.state.reset_compaction()
            with TerminalSession.start(
                [sys.executable, "-m", "penna", "--trust", "--workdir", str(work_t7)],
                make_tui_settings_env(home_t7, penna_home_t7),
                work_t7,
                rows=30,
                cols=100,
            ) as term:
                wait_for_prompt(term, timeout=60.0)
                seed_tui_compact_turns(term)
                term.send(f"/compact {COMPACT_FAIL_MARKER}" + ENTER)
                term.wait_for("摘要失敗", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                term.send(f"/compact {COMPACT_INFLATE_MARKER}" + ENTER)
                term.wait_for("摘要膨脹", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                term.send(OVERFLOW_TURN_MARKER + ENTER)
                term.wait_for("溢位壓縮恢復", timeout=30.0)
                wait_for_prompt(term, timeout=15.0)
                screenshot_terminal(
                    tui_page,
                    term,
                    out_dir / "24_tui_compaction_problem.png",
                    title="Penna TUI — Compaction Failures & Overflow Recovery",
                )
                scr_prob = term.screen_text()
                record(
                    "24_tui_compaction_problem.png",
                    "TUI Compaction Problems & Recovery",
                    "tui",
                    "100x30 @2x",
                    "TUI displaying summary failure (摘要失敗), summary inflation pointer fallback (摘要膨脹), and HTTP 400 overflow recovery (伺服器回報上下文超長)",
                    f"fail={'摘要失敗' in scr_prob}, inflate={'摘要膨脹' in scr_prob}, overflow={'上下文超長' in scr_prob}",
                )
                print("[OK] 24_tui_compaction_problem.png")
                term.send("/exit" + ENTER)
                term.wait_exit(timeout=20.0)

            tui_ctx.close()
            browser.close()
    finally:
        stop_proc(web_a_proc, web_a_log)
        stop_proc(web_b_proc, web_b_log)
        stop_proc(web_c_proc, web_c_log)
        llm.close()
        shutil.rmtree(tmp_root, ignore_errors=True)

    manifest_path = out_dir / "manifest.json"
    summary: dict[str, object] = {
        "total": len(manifest),
        "console_errors": console_errors,
        "page_errors": page_errors,
        "issues": issues,
        "screenshots": manifest,
    }
    manifest_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "total": len(manifest),
                "console_errors": console_errors,
                "page_errors": page_errors,
                "issues": issues,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not console_errors and not page_errors and not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())
