"""Real-process E2E compaction, context-pointer & loop-control torture suite (ADR 0016).

Every test spawns a real `penna` subprocess against real local loopback HTTP servers
and real filesystems across all six torture classes:
  1. Happy path + persistence across restart/reload (--resume)
  2. Edge cases (duplicate tool_call_id, huge outputs, unicode/emoji, tight budgets)
  3. Negative testing (corrupt summary replies, empty/cut summaries, 413/overflow variants)
  4. State & sequence attacks (external file mutation between Read and Edit/Write, ping-pong, doom loops)
  5. Permission & boundary (trace pointer reads auto-allowed in default mode, workspace isolation)
  6. Error recovery (3-failure auto-compact disablement, overflow fallback, bounded loop halt, clean pairing)
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from .agent_helpers import write_files
from .harness import (
    MODEL,
    RecordedRequest,
    ScriptedModelServer,
    Turn,
    message_text,
    run_penna,
    say,
    use,
)

_POINTER_RE = re.compile(r'<context-pointer\s+path="([^"]+)"\s+kind="([^"]+)"[^>]*>')


def _user_settings(home: Path, data: dict[str, Any]) -> Path:
    path = home / ".penna" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _py_echo(script_body: str) -> str:
    py = Path(sys.executable).as_posix()
    return f'"{py}" -c "{script_body}"'


def _resolve_pointer_file(work: Path, ptr_path: str) -> Path:
    p = Path(ptr_path)
    return p if p.is_absolute() else (work / p)


def _assert_message_pairing(messages: list[dict[str, Any]]) -> None:
    """Every assistant message with tool_calls must be immediately followed by matching tool messages."""
    for i, m in enumerate(messages):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [str(tc["id"]) for tc in m["tool_calls"]]
            following = messages[i + 1 : i + 1 + len(ids)]
            assert [x.get("role") for x in following] == ["tool"] * len(ids), f"Broken pairing at {i}"
            assert [str(x.get("tool_call_id")) for x in following] == ids, f"Mismatched ids at {i}"


def _assert_no_adjacent_user_roles(messages: list[dict[str, Any]]) -> None:
    roles = [m.get("role") for m in messages if m.get("role") != "system"]
    for a, b in zip(roles, roles[1:]):
        assert not (a == "user" and b == "user"), f"Adjacent user messages break strict chat templates: {roles}"


def _is_summary_request(req: RecordedRequest) -> bool:
    last_text = message_text(req.messages[-1]) if req.messages else ""
    return (
        "## Context Compaction" in last_text
        or "Your context window is almost full" in last_text
        or (not req.tools and "summary" in last_text.lower())
    )


class DynamicTurnServer:
    """Real loopback HTTP OpenAI-compatible server driven by a per-request callback."""

    def __init__(
        self,
        responder: Callable[[int, RecordedRequest], tuple[Turn, str]],
        *,
        model: str = MODEL,
        context_window: int | None = None,
    ) -> None:
        self._responder = responder
        self.model = model
        self.context_window = context_window
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> DynamicTurnServer:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    entry: dict[str, Any] = {"id": owner.model, "object": "model"}
                    if owner.context_window:
                        entry["max_model_len"] = owner.context_window
                    self._json(200, {"object": "list", "data": [entry]})
                else:
                    self._json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw.decode("utf-8")) if raw else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                req = RecordedRequest(self.command, self.path, headers, body)
                with owner._lock:
                    owner.requests.append(req)
                    number = len(owner.requests)
                turn, finish_override = owner._responder(number, req)
                if turn.status != 200:
                    self._json(turn.status, {"error": {"message": turn.text}})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                base = {
                    "id": f"chatcmpl-{number}",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": owner.model,
                }
                chunks: list[dict[str, Any]] = [
                    {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
                ]
                if turn.text:
                    chunks.append(
                        {**base, "choices": [{"index": 0, "delta": {"content": turn.text}, "finish_reason": None}]}
                    )
                for idx, tc in enumerate(turn.tool_calls):
                    raw_args = (
                        tc.arguments if isinstance(tc.arguments, str) else json.dumps(tc.arguments, ensure_ascii=False)
                    )
                    chunks.append(
                        {
                            **base,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": idx,
                                                "id": tc.id or f"call_{number}_{idx}",
                                                "type": "function",
                                                "function": {"name": tc.name, "arguments": raw_args},
                                            }
                                        ]
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                finish = finish_override or ("tool_calls" if turn.tool_calls else "stop")
                chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
                pt = turn.prompt_tokens or max(1, len(json.dumps(body or {}, ensure_ascii=False)) // 4)
                chunks.append(
                    {
                        **base,
                        "choices": [],
                        "usage": {"prompt_tokens": pt, "completion_tokens": 12, "total_tokens": pt + 12},
                    }
                )
                try:
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionError):
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> DynamicTurnServer:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


# ==================================================================================================
# 1. MULTI-CYCLE FORCED LAYER-1 COMPACTION & STRUCTURED CONTEXT POINTERS
# ==================================================================================================


@pytest.mark.parametrize(
    ("file_rel", "keep_results", "offset", "limit"),
    [
        ("a.log", 1, 1, 200),
        ("sub/data.py", 1, 1, 200),
        ("deep/nested/report.txt", 1, 1, 200),
        ("paged.log", 0, 10, 180),
        ("keep2.log", 1, 1, 220),
        ("unicode_src.txt", 1, 1, 200),
    ],
    ids=["root_log", "subdir_py", "deep_nested", "offset_range", "keep_one", "unicode_file"],
)
def test_e2e_layer1_cleared_read_emits_file_read_pointer_never_traces(
    tmp_path: Path, file_rel: str, keep_results: int, offset: int, limit: int
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    # Window=25_000 -> usable=20_000 -> clear_at=2_000 (0.10), summarize_at=19_800 (0.99): wide Layer-1 band!
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_TOOL_RESULTS": keep_results, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100},
        },
    )
    prefix_word = "資料列" if "unicode" in file_rel else "alpha"
    content_a = "\n".join(f"{prefix_word} line {i:04d} " + ("a" * 80) for i in range(1, 230)) + "\n"
    content_b = "\n".join(f"beta line {i:04d} " + ("b" * 80) for i in range(1, 230)) + "\n"
    write_files(work, {file_rel: content_a, "second.log": content_b})

    script = [
        use("Read", {"file_path": file_rel, "offset": offset, "limit": limit}, prompt_tokens=3000),
        use("Read", {"file_path": "second.log"}, prompt_tokens=6000),
        say("CLEARED_READ_OK"),
    ]
    with ScriptedModelServer(script, context_window=25_000) as server:
        res = run_penna(work, server, "read files", home=home)

    assert res.ok, res.describe()
    tool_msgs = [message_text(m) for m in server.requests[2].messages if m.get("role") == "tool"]
    assert any(f'<context-pointer path="{file_rel}" kind="file_read"' in txt for txt in tool_msgs), tool_msgs
    assert all("traces/" not in txt for txt in tool_msgs)
    _assert_message_pairing(server.requests[2].messages)


@pytest.mark.parametrize(
    ("case_id", "tool_name", "tool_args", "needle"),
    [
        ("bash_ascii", "Bash", {"command": _py_echo("print('BASH_NEEDLE_1\\n' + 'x'*10000)")}, "BASH_NEEDLE_1"),
        (
            "bash_multiline",
            "Bash",
            {"command": _py_echo("print('\\n'.join(f'row {i} ' + 'm'*60 for i in range(160)))")},
            "row 80",
        ),
        ("bash_unicode", "Bash", {"command": _py_echo("print('中文標記\\n' + '中'*3000)")}, "中文標記"),
        ("grep_matches", "Grep", {"pattern": "GREP_HIT_TOKEN"}, "GREP_HIT_TOKEN"),
        ("glob_many", "Glob", {"pattern": "files/*.txt"}, "files/item_050.txt"),
        (
            "bash_json_blob",
            "Bash",
            {"command": _py_echo("import json; print(json.dumps({'k': 'VAL_' + 'z'*9000}))")},
            "VAL_zzzz",
        ),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_layer1_cleared_non_read_emits_trace_tool_output_pointer(
    tmp_path: Path, case_id: str, tool_name: str, tool_args: dict[str, Any], needle: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100},
        },
    )
    seed: dict[str, str] = {
        "filler.log": "\n".join(f"filler {i:04d} " + ("f" * 80) for i in range(1, 180)) + "\n",
    }
    if tool_name == "Grep":
        seed["big_grep.txt"] = "\n".join(f"GREP_HIT_TOKEN line_{i:04d} " + ("g" * 60) for i in range(1, 160)) + "\n"
    elif tool_name == "Glob":
        for i in range(150):
            seed[f"files/item_{i:03d}.txt"] = "x\n"
    write_files(work, seed)

    script = [
        use(tool_name, tool_args, prompt_tokens=3000),
        use("Read", {"file_path": "filler.log"}, prompt_tokens=6000),
        say("CLEARED_NON_READ_OK"),
    ]
    with ScriptedModelServer(script, context_window=25_000) as server:
        res = run_penna(work, server, f"clear {case_id}", "--mode", "bypassPermissions", home=home)

    assert res.ok, res.describe()
    tool_msgs = [message_text(m) for m in server.requests[2].messages if m.get("role") == "tool"]
    first_tool_txt = tool_msgs[0]
    match = _POINTER_RE.search(first_tool_txt)
    assert match is not None, f"Expected <context-pointer> in cleared {tool_name}: {first_tool_txt[:400]}"
    ptr_path, ptr_kind = match.group(1), match.group(2)
    assert ptr_kind == "tool_output"
    assert "/traces/" in ptr_path.replace("\\", "/")
    full_file = _resolve_pointer_file(work, ptr_path)
    assert full_file.is_file(), f"Pointer target missing on disk: {full_file}"
    assert needle in full_file.read_text(encoding="utf-8", errors="replace")


@pytest.mark.parametrize(
    ("case_id", "initial_tool", "follow_tool", "needle"),
    [
        ("read_pointer_follow_with_read", "Read", "Read", "NEEDLE_READ_101"),
        ("read_pointer_follow_with_grep", "Read", "Grep", "NEEDLE_GREP_202"),
        ("bash_trace_pointer_follow_with_read", "Bash", "Read", "EXACT_F1=0.9417"),
        ("bash_trace_pointer_follow_with_grep", "Bash", "Grep", "EXACT_AUC=0.9876"),
        ("grep_trace_pointer_follow_with_read", "Grep", "Read", "TRACE_GREP_NEEDLE_55"),
        ("default_mode_trace_pointer_auto_allowed", "Grep", "Grep", "TRACE_DEFAULT_MODE_77"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_model_follows_context_pointer_with_read_and_grep(
    tmp_path: Path, case_id: str, initial_tool: str, follow_tool: str, needle: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100},
        },
    )
    lines_src = [f"header line {i:04d} " + ("h" * 60) for i in range(1, 60)]
    lines_src.append(f"TARGET_ROW {needle}")
    lines_src.extend(f"footer line {i:04d} " + ("t" * 60) for i in range(1, 60))
    write_files(
        work,
        {
            "source.log": "\n".join(lines_src) + "\n",
            "second.log": "\n".join(f"second {i:04d} " + ("s" * 70) for i in range(1, 180)) + "\n",
        },
    )

    observed_pointer: list[str] = []

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        if num == 1:
            if initial_tool == "Read":
                return use("Read", {"file_path": "source.log"}, prompt_tokens=3000), ""
            if initial_tool == "Bash":
                cmd = _py_echo(f"print(('pad '*20 + '\\n')*60 + 'METRIC {needle}\\n' + ('end '*20 + '\\n')*60)")
                return use("Bash", {"command": cmd}, prompt_tokens=3000), ""
            return use("Grep", {"pattern": "line|TARGET_ROW"}, prompt_tokens=3000), ""
        if num == 2:
            return use("Read", {"file_path": "second.log"}, prompt_tokens=6000), ""
        if num == 3:
            first_tool = [message_text(m) for m in req.messages if m.get("role") == "tool"][0]
            m = _POINTER_RE.search(first_tool)
            assert m is not None, f"No pointer found in turn 3: {first_tool[:300]}"
            ptr = m.group(1)
            observed_pointer.append(ptr)
            if follow_tool == "Read":
                return use("Read", {"file_path": ptr, "offset": 1, "limit": 250}), ""
            return use("Grep", {"pattern": needle, "path": ptr}), ""
        last_tool = message_text(req.messages[-1])
        assert needle in last_tool, f"Pointer recovery did not yield {needle}: {last_tool[:400]}"
        return say(f"RECOVERED:{needle}"), ""

    mode = "default" if "default_mode" in case_id else "bypassPermissions"
    with DynamicTurnServer(responder, context_window=25_000) as server:
        res = run_penna(work, server, f"follow pointer {case_id}", "--mode", mode, home=home)

    assert res.ok, res.describe()
    assert f"RECOVERED:{needle}" in res.final_text
    assert observed_pointer


@pytest.mark.parametrize("cycles", [3, 4, 5, 6, 7, 8])
def test_e2e_multi_cycle_layer1_compaction_across_turns(tmp_path: Path, cycles: int) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    # Window=40_000 -> usable=32_000 -> clear_at=3_200, summarize_at=31_680 -> plenty of room for 8 Layer-1 cycles
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100},
        },
    )
    files = {
        f"chunk_{i}.log": "\n".join(f"chunk {i} line {j:04d} " + ("c" * 80) for j in range(1, 210)) + "\n"
        for i in range(cycles)
    }
    write_files(work, files)

    script = [use("Read", {"file_path": f"chunk_{i}.log"}, prompt_tokens=3600 + i * 500) for i in range(cycles)]
    script.append(say(f"MULTI_CYCLE_{cycles}_DONE"))
    with ScriptedModelServer(script, context_window=40_000) as server:
        res = run_penna(work, server, f"read {cycles} chunks", home=home)

    assert res.ok, res.describe()
    clears = [e for e in res.events_of("compaction_done") if e.get("kind") == "clear"]
    assert len(clears) >= 2, f"Expected multi-cycle Layer-1 compaction, got {clears}"
    final_req = server.requests[-1]
    _assert_message_pairing(final_req.messages)
    tool_texts_final = [message_text(m) for m in final_req.messages if m.get("role") == "tool"]
    assert sum(1 for t in tool_texts_final if '<context-pointer path="chunk_' in t) >= cycles - 2


# ==================================================================================================
# 2. OVERSIZED SPILL (limit_output), BUDGET CAP & DUPLICATE tool_call_id OCCURRENCE INDEXING
# ==================================================================================================


@pytest.mark.parametrize(
    ("limit_chars", "payload_chars", "tool_name"),
    [
        (1000, 6000, "Bash"),
        (1500, 8000, "Bash"),
        (2000, 12000, "Bash"),
        (3000, 18000, "Bash"),
        (1200, 9000, "Grep"),
        (2500, 12000, "Grep"),
    ],
    ids=["bash_1k", "bash_1.5k", "bash_2k", "bash_3k", "grep_1.2k", "grep_2.5k"],
)
def test_e2e_oversized_tool_output_spills_to_trace_with_context_pointer(
    tmp_path: Path, limit_chars: int, payload_chars: int, tool_name: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    _user_settings(home, {"constants": {"TOOL_MAX_OUTPUT": limit_chars}})

    half = payload_chars // 2
    if tool_name == "Bash":
        cmd = _py_echo(f"print('HEAD_TAG\\n' + 'A'*{half} + '\\nMID_NEEDLE_777\\n' + 'B'*{half} + '\\nTAIL_TAG')")
        turn = use("Bash", {"command": cmd})
    else:
        # Keep match count <= 120 (under GLOB_MAX_MATCHES=200) with long lines so TAIL_TAG is included in output
        rows = ["HIT HEAD_TAG"] + [f"HIT row_{i:04d} " + ("x" * 120) for i in range(110)]
        rows.insert(len(rows) // 2, "HIT MID_NEEDLE_777")
        rows.append("HIT TAIL_TAG")
        write_files(work, {"huge.txt": "\n".join(rows) + "\n"})
        turn = use("Grep", {"pattern": "HIT"})

    with ScriptedModelServer([turn, say("SPILL_OK")]) as server:
        res = run_penna(work, server, "produce oversized output", "--mode", "bypassPermissions", home=home)

    assert res.ok, res.describe()
    [tr] = res.tool_results(tool_name)
    assert not tr["is_error"]
    assert "HEAD_TAG" in tr["content"] and "TAIL_TAG" in tr["content"]
    match = _POINTER_RE.search(tr["content"])
    assert match is not None, f"Expected spill pointer in {tr['content'][:400]}"
    ptr_path, ptr_kind = match.group(1), match.group(2)
    assert ptr_kind == "tool_output"
    spilled = _resolve_pointer_file(work, ptr_path)
    assert spilled.is_file()
    full_text = spilled.read_text(encoding="utf-8", errors="replace")
    assert "MID_NEEDLE_777" in full_text


@pytest.mark.parametrize(
    ("limit_chars", "follow_tool", "needle"),
    [
        (1000, "Grep", "BURIED_KEY_1000"),
        (1200, "Read", "BURIED_KEY_1200"),
        (1500, "Grep", "BURIED_KEY_1500"),
        (2000, "Read", "BURIED_KEY_2000"),
        (2500, "Grep", "BURIED_KEY_2500"),
        (3000, "Read", "BURIED_KEY_3000"),
    ],
    ids=["cap_1000_grep", "cap_1200_read", "cap_1500_grep", "cap_2000_read", "cap_2500_grep", "cap_3000_read"],
)
def test_e2e_oversized_spill_respects_budget_cap_and_allows_pointer_recovery(
    tmp_path: Path, limit_chars: int, follow_tool: str, needle: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    _user_settings(home, {"constants": {"TOOL_MAX_OUTPUT": limit_chars}})

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        if num == 1:
            cmd = _py_echo(f"print('H'*4000 + '\\n{needle}\\n' + 'T'*4000)")
            return use("Bash", {"command": cmd}), ""
        if num == 2:
            tool_out = message_text(req.messages[-1])
            assert len(tool_out) <= limit_chars + 250, f"Exceeded budget: {len(tool_out)} vs {limit_chars}"
            m = _POINTER_RE.search(tool_out)
            assert m is not None, tool_out
            ptr = m.group(1)
            if follow_tool == "Grep":
                return use("Grep", {"pattern": needle, "path": ptr}), ""
            return use("Read", {"file_path": ptr, "offset": 1, "limit": 200}), ""
        recovered = message_text(req.messages[-1])
        assert needle in recovered
        return say(f"GOT:{needle}"), ""

    with DynamicTurnServer(responder) as server:
        res = run_penna(work, server, "spill and recover", "--mode", "bypassPermissions", home=home)

    assert res.ok, res.describe()
    assert f"GOT:{needle}" in res.final_text


@pytest.mark.parametrize(
    ("repeat_count", "reused_id", "via_oversized_spill"),
    [
        (2, "call_0", False),
        (3, "call_0", False),
        (4, "call_0", False),
        (2, "dup_id", False),
        (3, "call_same", False),
        (2, "call_0", True),
        (3, "call_0", True),
        (4, "call_dup", True),
    ],
    ids=[
        "clear_2x_call0",
        "clear_3x_call0",
        "clear_4x_call0",
        "clear_2x_dupid",
        "clear_3x_callsame",
        "spill_2x_call0",
        "spill_3x_call0",
        "spill_4x_calldup",
    ],
)
def test_e2e_duplicate_tool_call_id_occurrence_indexed_output_paths(
    tmp_path: Path, repeat_count: int, reused_id: str, via_oversized_spill: bool
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    constants: dict[str, int] = {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100}
    if via_oversized_spill:
        constants["TOOL_MAX_OUTPUT"] = 1000
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": constants,
        },
    )

    script: list[Turn] = []
    for idx in range(repeat_count):
        marker = f"OCCURRENCE_MARKER_{idx}"
        cmd = _py_echo(f"print('{marker}\\n' + 'p'*6000)")
        script.append(use("Bash", {"command": cmd}, id=reused_id, prompt_tokens=3000 + idx * 1000))
    script.append(say("DUP_ID_OK"))

    with ScriptedModelServer(script, context_window=30_000) as server:
        res = run_penna(work, server, "reused tool_call_id test", "--mode", "bypassPermissions", home=home)

    assert res.ok, res.describe()
    results = res.tool_results("Bash")
    assert len(results) == repeat_count
    output_paths = [str(r.get("output_path") or "") for r in results]
    assert all(output_paths), f"Missing output_path on Bash results: {results}"
    assert len(set(output_paths)) == repeat_count, f"Duplicate tool_call_id collided output paths: {output_paths}"
    for idx, rel_p in enumerate(output_paths):
        disk_text = _resolve_pointer_file(work, rel_p).read_text(encoding="utf-8", errors="replace")
        assert f"OCCURRENCE_MARKER_{idx}" in disk_text
        for other in range(repeat_count):
            if other != idx:
                assert f"OCCURRENCE_MARKER_{other}" not in disk_text

    final_tool_msgs = [message_text(m) for m in server.requests[-1].messages if m.get("role") == "tool"]
    pointer_paths = [_POINTER_RE.search(txt).group(1) for txt in final_tool_msgs if _POINTER_RE.search(txt)]
    if len(pointer_paths) >= 2:
        assert len(set(pointer_paths)) == len(pointer_paths), f"Pointers collided across occurrences: {pointer_paths}"
        for idx, p in enumerate(pointer_paths):
            assert f"OCCURRENCE_MARKER_{idx}" in _resolve_pointer_file(work, p).read_text(
                encoding="utf-8", errors="replace"
            )


# ==================================================================================================
# 3. FULL LAYER-2 SUMMARIZATION, OVERFLOW 413 RECOVERY & 3-FAILURE AUTO-COMPACT DISABLEMENT
# ==================================================================================================


@pytest.mark.parametrize(
    ("turns_before_summary", "keep_recent"),
    [
        (3, 1),
        (4, 1),
        (4, 2),
        (5, 1),
        (5, 2),
        (6, 2),
    ],
    ids=["3t_k1", "4t_k1", "4t_k2", "5t_k1", "5t_k2", "6t_k2"],
)
def test_e2e_layer2_summarization_compacts_history_and_preserves_role_alternation(
    tmp_path: Path, turns_before_summary: int, keep_recent: int
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    # Window=25_000 -> usable=20_000 -> clear_at=9_000 (0.45), summarize_at=10_000 (0.50); pushing prompt_tokens=13_000 jumps straight to summary!
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.45, "compact_threshold": 0.50},
            "constants": {
                "COMPACT_KEEP_RECENT_TURNS": keep_recent,
                "COMPACT_COOLDOWN_FLOOR_TOKENS": 200,
                "COMPACT_MIN_REDUCTION_RATIO": 0.05,
            },
        },
    )
    files = {
        f"f{i}.txt": "\n".join(f"file {i} line {j:03d} " + ("q" * 70) for j in range(1, 90)) + "\n"
        for i in range(turns_before_summary)
    }
    write_files(work, files)

    main_turn = 0
    saw_summary_req = 0

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal main_turn, saw_summary_req
        if _is_summary_request(req):
            saw_summary_req += 1
            return say("SUMMARY_HANDOFF_MARKER: preserved goal and verified file reads."), ""
        _assert_no_adjacent_user_roles(req.messages)
        _assert_message_pairing(req.messages)
        main_turn += 1
        if main_turn <= turns_before_summary:
            pt = 13_000 if main_turn == turns_before_summary else 1_000 * main_turn
            return use("Read", {"file_path": f"f{main_turn - 1}.txt"}, prompt_tokens=pt), ""
        return say("LAYER2_DONE"), ""

    with DynamicTurnServer(responder, context_window=25_000) as server:
        res = run_penna(work, server, "analyze all files and summarize", home=home)

    assert res.ok, res.describe()
    assert saw_summary_req >= 1
    summaries = [e for e in res.events_of("compaction_done") if e.get("kind") == "summary"]
    assert len(summaries) >= 1, res.events_of("compaction_done")
    last_main_text = "\n".join(message_text(m) for m in server.requests[-1].messages)
    assert "SUMMARY_HANDOFF_MARKER" in last_main_text
    assert "LAYER2_DONE" in res.final_text


@pytest.mark.parametrize(
    ("case_id", "err_status", "err_message"),
    [
        ("http_413", 413, "Request entity too large"),
        ("max_context_length", 400, "This model's maximum context length is 8192 tokens"),
        ("prompt_too_long", 400, "prompt is too long: 12000 tokens > 8192"),
        ("exceeds_context_window", 400, "Input exceeds the context window of this model"),
        ("too_many_tokens", 400, "Request contains too many tokens for context"),
        ("n_ctx_exceeded", 400, "Request exceeds n_ctx context length limit"),
        ("input_too_long", 400, "input is too long for model context length"),
        ("reduce_length", 400, "Please reduce the length of the messages to fit context"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_overflow_413_and_context_length_errors_trigger_compact_and_retry(
    tmp_path: Path, case_id: str, err_status: int, err_message: str
) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "big1.log": "\n".join(f"big1 {i:03d} " + ("x" * 70) for i in range(1, 140)) + "\n",
            "big2.log": "\n".join(f"big2 {i:03d} " + ("y" * 70) for i in range(1, 140)) + "\n",
        },
    )
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.98, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_RECENT_TURNS": 0, "COMPACT_MIN_REDUCTION_RATIO": 0.05},
        },
    )
    overflow_fired = False
    main_calls = 0

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal overflow_fired, main_calls
        if _is_summary_request(req):
            return say("OVERFLOW_COMPACT_SUMMARY: kept essential context."), ""
        main_calls += 1
        if main_calls == 1:
            return use("Read", {"file_path": "big1.log"}), ""
        if main_calls == 2:
            return use("Read", {"file_path": "big2.log"}), ""
        if not overflow_fired:
            overflow_fired = True
            return Turn(text=err_message, status=err_status), ""
        return say(f"RECOVERED_FROM_{case_id}"), ""

    with DynamicTurnServer(responder, context_window=20_000) as server:
        res = run_penna(work, server, f"overflow test {case_id}", home=home)

    assert res.ok, res.describe()
    assert overflow_fired
    assert any(
        e.get("kind") == "summary" and e.get("reason") == "overflow"
        for e in res.events_of("compaction_started")
    )
    assert f"RECOVERED_FROM_{case_id}" in res.final_text


@pytest.mark.parametrize(
    "failure_mode",
    ["http_400", "empty_text", "cut_length", "http_500"],
)
def test_e2e_three_consecutive_summary_failures_disable_auto_compact(tmp_path: Path, failure_mode: str) -> None:
    work = write_files(
        tmp_path / "work",
        {
            f"d{i}.txt": "\n".join(f"doc {i} line {j:03d} " + ("d" * 75) for j in range(1, 100)) + "\n"
            for i in range(6)
        },
    )
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.95, "compact_threshold": 0.40},
            "constants": {
                "COMPACT_KEEP_RECENT_TURNS": 0,
                "COMPACT_COOLDOWN_FLOOR_TOKENS": 100,
                "COMPACT_COOLDOWN_DIVISOR": 100,
                "MODEL_TRANSIENT_RETRIES": 0,
            },
        },
    )

    main_turn = 0
    summary_attempts = 0
    summary_attempts_after_turn4 = 0

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal main_turn, summary_attempts, summary_attempts_after_turn4
        if _is_summary_request(req):
            summary_attempts += 1
            if main_turn >= 4:
                summary_attempts_after_turn4 += 1
            if failure_mode == "http_400":
                return Turn(text="summary endpoint broken", status=400), ""
            if failure_mode == "http_500":
                return Turn(text="summary internal error", status=500), ""
            if failure_mode == "empty_text":
                return say(""), ""
            return say("partial cut summary"), "length"

        main_turn += 1
        if main_turn <= 5:
            return use("Read", {"file_path": f"d{main_turn - 1}.txt"}, prompt_tokens=6000 + main_turn * 3000), ""
        return say("CONTINUED_WITHOUT_AUTO_COMPACT"), ""

    with DynamicTurnServer(responder, context_window=10_000) as server:
        res = run_penna(work, server, "survive summary failures", home=home)

    assert res.ok, res.describe()
    assert "CONTINUED_WITHOUT_AUTO_COMPACT" in res.final_text
    notices = [str(e.get("text") or "") for e in res.events_of("notice")]
    assert any("連續失敗 3 次" in n and "暫停自動壓縮" in n for n in notices), f"Missing disablement notice: {notices}"
    assert summary_attempts_after_turn4 == 0, f"Auto-compact fired after disablement! attempts={summary_attempts}"


@pytest.mark.parametrize("summary_fail_mode", ["http_400", "empty_text", "cut_length", "http_500"])
def test_e2e_layer2_summary_failure_on_overflow_falls_back_by_dropping_old_turns(
    tmp_path: Path, summary_fail_mode: str
) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "x1.log": "\n".join(f"x1 {i:03d} " + ("x" * 70) for i in range(1, 140)) + "\n",
            "x2.log": "\n".join(f"x2 {i:03d} " + ("y" * 70) for i in range(1, 140)) + "\n",
        },
    )
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.98, "compact_threshold": 0.99},
            "constants": {
                "COMPACT_KEEP_RECENT_TURNS": 0,
                "COMPACT_MIN_REDUCTION_RATIO": 0.05,
                "MODEL_TRANSIENT_RETRIES": 0,
            },
        },
    )
    overflow_fired = False
    main_calls = 0

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal overflow_fired, main_calls
        if _is_summary_request(req):
            if summary_fail_mode == "http_400":
                return Turn(text="bad summary", status=400), ""
            if summary_fail_mode == "http_500":
                return Turn(text="500 summary", status=500), ""
            if summary_fail_mode == "empty_text":
                return say(""), ""
            return say("cut"), "length"
        main_calls += 1
        if main_calls == 1:
            return use("Read", {"file_path": "x1.log"}), ""
        if main_calls == 2:
            return use("Read", {"file_path": "x2.log"}), ""
        if not overflow_fired:
            overflow_fired = True
            return Turn(text="Request entity too large", status=413), ""
        return say("OVERFLOW_FALLBACK_SURVIVED"), ""

    with DynamicTurnServer(responder, context_window=20_000) as server:
        res = run_penna(work, server, "overflow fallback test", home=home)

    assert res.ok, res.describe()
    assert "OVERFLOW_FALLBACK_SURVIVED" in res.final_text


# ==================================================================================================
# 4. STUCK DETECTOR / LOOP CONTROL TORTURE & STALE-READ EDIT CONFLICTS
# ==================================================================================================


@pytest.mark.parametrize(
    ("case_id", "max_intercepts", "failing_cmd"),
    [
        ("exit1_intercept1", 1, _py_echo("import sys; print('FAILED test_a'); sys.exit(1)")),
        ("exit1_intercept2", 2, _py_echo("import sys; print('FAILED test_b'); sys.exit(1)")),
        ("exit2_intercept2", 2, _py_echo("import sys; print('SYNTAX ERR'); sys.exit(2)")),
        ("exit1_intercept3", 3, _py_echo("import sys; print('LINT ERR'); sys.exit(1)")),
        ("stderr_fail_i2", 2, _py_echo("import sys; sys.stderr.write('BOOM\\n'); sys.exit(1)")),
        ("missing_file_read_i2", 2, ""),
        ("bad_edit_missing_old_i2", 2, ""),
        ("exit7_bash_i2", 2, ""),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_identical_failing_calls_halt_boundedly_never_64_turns(
    tmp_path: Path, case_id: str, max_intercepts: int, failing_cmd: str
) -> None:
    work = write_files(tmp_path / "work", {"src.py": "VALUE = 1\n"})
    home = tmp_path / "home"
    _user_settings(home, {"constants": {"MAX_LOOP_INTERCEPTS": max_intercepts}})

    if case_id == "missing_file_read_i2":
        repeated = use("Read", {"file_path": "does_not_exist_ever.py"})
    elif case_id == "bad_edit_missing_old_i2":
        repeated = use("Edit", {"file_path": "src.py", "old_string": "NO_SUCH_LINE", "new_string": "X"})
    elif case_id == "exit7_bash_i2":
        repeated = use("Bash", {"command": _py_echo("import sys; print('ERR_CODE_7'); sys.exit(7)")})
    else:
        repeated = use("Bash", {"command": failing_cmd})

    script = [repeated for _ in range(25)] + [say("NEVER_REACHED")]
    with ScriptedModelServer(script, strict=False) as server:
        res = run_penna(work, server, f"loop torture {case_id}", "--mode", "bypassPermissions", home=home)

    max_allowed_requests = 4 + max_intercepts + 2
    assert len(server.requests) <= max_allowed_requests, (
        f"{case_id}: spun for {len(server.requests)} requests (limit {max_allowed_requests})"
    )
    assert any(
        "[circuit_open]" in str(r.get("content") or "") or "[loop_guard]" in str(r.get("content") or "")
        for r in res.events_of("tool_result")
    ), res.events_of("tool_result")
    for req in server.requests:
        _assert_message_pairing(req.messages)


@pytest.mark.parametrize(
    ("case_id", "tool_name", "tool_args", "max_identical", "recover_after_intercept"),
    [
        ("glob_repeat_halt", "Glob", {"pattern": "*.py"}, 2, False),
        ("grep_repeat_halt", "Grep", {"pattern": "HELLO"}, 2, False),
        ("bash_echo_repeat_halt", "Bash", {"command": "echo SAME_OUTPUT_42"}, 2, False),
        ("read_small_repeat_halt", "Read", {"file_path": "tiny.py"}, 2, False),
        ("glob_repeat_recover", "Glob", {"pattern": "*.py"}, 2, True),
        ("grep_repeat_3_halt", "Grep", {"pattern": "HELLO"}, 3, False),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_identical_succeeding_tool_repeat_intercepted_and_halted_or_recovered(
    tmp_path: Path,
    case_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    max_identical: int,
    recover_after_intercept: bool,
) -> None:
    work = write_files(tmp_path / "work", {"tiny.py": "HELLO = 1\n"})
    home = tmp_path / "home"
    _user_settings(home, {"constants": {"MAX_IDENTICAL_TOOL_CALLS": max_identical, "MAX_LOOP_INTERCEPTS": 2}})

    if recover_after_intercept:
        script = [use(tool_name, tool_args) for _ in range(max_identical + 1)] + [say("RECOVERED_STRATEGY")]
        with ScriptedModelServer(script, strict=True) as server:
            res = run_penna(work, server, f"repeat recover {case_id}", home=home)
        assert res.ok, res.describe()
        assert "RECOVERED_STRATEGY" in res.final_text
        assert any("[loop_guard] Blocked identical repeat" in r["content"] for r in res.tool_results(tool_name))
    else:
        script = [use(tool_name, tool_args) for _ in range(15)] + [say("NEVER")]
        with ScriptedModelServer(script, strict=False) as server:
            res = run_penna(work, server, f"repeat halt {case_id}", home=home)
        assert len(server.requests) <= max_identical + 4, f"Spun {len(server.requests)} requests"
        assert any("[loop_guard] Blocked identical repeat" in r["content"] for r in res.tool_results(tool_name))
        assert any(
            "<loop-guard-strategy>" in "\n".join(message_text(m) for m in req.messages) for req in server.requests
        )


@pytest.mark.parametrize(
    ("case_id", "call_a", "call_b", "recover"),
    [
        ("glob_grep_halt", ("Glob", {"pattern": "*.py"}), ("Grep", {"pattern": "PING"}), False),
        ("bash_ab_halt", ("Bash", {"command": "echo PING_A"}), ("Bash", {"command": "echo PONG_B"}), False),
        ("read_ab_halt", ("Read", {"file_path": "a.py"}), ("Read", {"file_path": "b.py"}), False),
        ("grep_ab_halt", ("Grep", {"pattern": "PING"}), ("Grep", {"pattern": "PONG"}), False),
        ("bash_glob_halt", ("Bash", {"command": "echo PING_A"}), ("Glob", {"pattern": "*.py"}), False),
        ("glob_grep_recover", ("Glob", {"pattern": "*.py"}), ("Grep", {"pattern": "PING"}), True),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_ping_pong_ab_ab_alternation_detected_and_halted(
    tmp_path: Path,
    case_id: str,
    call_a: tuple[str, dict[str, Any]],
    call_b: tuple[str, dict[str, Any]],
    recover: bool,
) -> None:
    work = write_files(tmp_path / "work", {"a.py": "PING = 1\n", "b.py": "PONG = 2\n"})
    home = tmp_path / "home"
    # Default MAX_IDENTICAL_TOOL_CALLS=3, MAX_LOOP_INTERCEPTS=2: ping-pong fires on turn 5 (A,B,A,B->A)
    _user_settings(home, {"constants": {"MAX_IDENTICAL_TOOL_CALLS": 3, "MAX_LOOP_INTERCEPTS": 2}})

    if recover:
        script = [
            use(*call_a),
            use(*call_b),
            use(*call_a),
            use(*call_b),
            use(*call_a),
            say("BROKE_PING_PONG"),
        ]
        with ScriptedModelServer(script, strict=True) as server:
            res = run_penna(work, server, f"ping pong recover {case_id}", home=home)
        assert res.ok, res.describe()
        assert "BROKE_PING_PONG" in res.final_text
        assert any("Blocked ping-pong loop" in r["content"] for r in res.events_of("tool_result"))
    else:
        script = [use(*call_a) if i % 2 == 0 else use(*call_b) for i in range(18)] + [say("NEVER")]
        with ScriptedModelServer(script, strict=False) as server:
            res = run_penna(work, server, f"ping pong halt {case_id}", home=home)
        assert len(server.requests) <= 10, f"Ping-pong did not halt boundedly: {len(server.requests)} requests"
        assert any("Blocked ping-pong loop" in r["content"] for r in res.events_of("tool_result"))


@pytest.mark.parametrize(
    ("case_id", "compaction_layer", "reread_cycles"),
    [
        ("clear_reread_2x", "clear", 2),
        ("clear_reread_3x", "clear", 3),
        ("clear_reread_4x", "clear", 4),
        ("clear_offset_reread", "clear", 3),
        ("summary_reread_2x", "summary", 2),
        ("summary_reread_3x", "summary", 3),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_post_compaction_read_reread_allowed_not_blocked(
    tmp_path: Path, case_id: str, compaction_layer: str, reread_cycles: int
) -> None:
    work = write_files(
        tmp_path / "work",
        {
            "target.py": "\n".join(f"def fn_{i}(): return {i}  # padding text payload" for i in range(1, 220)) + "\n",
            "other.py": "\n".join(f"VAL_{i} = {i}  # spacer payload text" for i in range(1, 220)) + "\n",
        },
    )
    home = tmp_path / "home"
    if compaction_layer == "clear":
        _user_settings(
            home,
            {
                "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
                "constants": {
                    "COMPACT_KEEP_TOOL_RESULTS": 0,
                    "COMPACT_COOLDOWN_FLOOR_TOKENS": 100,
                    "MAX_IDENTICAL_TOOL_CALLS": 2,
                },
            },
        )
        script: list[Turn] = []
        for idx in range(reread_cycles):
            args: dict[str, Any] = {"file_path": "target.py"}
            if "offset" in case_id:
                args.update(offset=1, limit=120)
            script.append(use("Read", args, prompt_tokens=3000 + idx * 1000))
            script.append(use("Glob", {"pattern": "*.py"}, prompt_tokens=4000 + idx * 1000))
        script.append(say("POST_COMPACT_REREAD_OK"))
        with ScriptedModelServer(script, context_window=30_000) as server:
            res = run_penna(work, server, f"post-clear reread {case_id}", home=home)
    else:
        _user_settings(
            home,
            {
                "config": {"compact_clear_ratio": 0.40, "compact_threshold": 0.45},
                "constants": {
                    "COMPACT_KEEP_RECENT_TURNS": 0,
                    "COMPACT_COOLDOWN_FLOOR_TOKENS": 100,
                    "COMPACT_MIN_REDUCTION_RATIO": 0.05,
                    "MAX_IDENTICAL_TOOL_CALLS": 2,
                },
            },
        )
        read_idx = 0

        def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
            nonlocal read_idx
            if _is_summary_request(req):
                return say("SUMMARY_COMPACT_OK"), ""
            if read_idx < reread_cycles:
                read_idx += 1
                # Interleave a Glob before triggering the next summary so refill-thrash doesn't trigger
                return use("Read", {"file_path": "target.py"}, prompt_tokens=12_000), ""
            return say("POST_COMPACT_REREAD_OK"), ""

        with DynamicTurnServer(responder, context_window=20_000) as server:
            res = run_penna(work, server, f"post-summary reread {case_id}", home=home)

    assert res.ok, res.describe()
    assert "POST_COMPACT_REREAD_OK" in res.final_text
    reads = res.tool_results("Read")
    assert len(reads) == reread_cycles
    assert all(not r["is_error"] and "[loop_guard]" not in r["content"] and "def fn_1" in r["content"] for r in reads)


@pytest.mark.parametrize("num_files", [6, 7, 8, 9, 10])
def test_e2e_readonly_multi_compaction_analysis_never_false_aborts(tmp_path: Path, num_files: int) -> None:
    """Multi-compaction read-only analysis reading distinct files across turns never false-aborts."""
    work = write_files(
        tmp_path / "work",
        {
            f"dataset_{i}.csv": "\n".join(f"{j},row_{i}_{j}," + ("v" * 70) for j in range(1, 120)) + "\n"
            for i in range(num_files)
        },
    )
    home = tmp_path / "home"
    # Window=25_000 -> usable=20_000 -> clear_at=9_000 (0.45), summarize_at=10_000 (0.50); trigger summary every 3 files (6 msgs > refill-thrash floor of 4)
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.45, "compact_threshold": 0.50},
            "constants": {
                "COMPACT_KEEP_RECENT_TURNS": 0,
                "COMPACT_COOLDOWN_FLOOR_TOKENS": 100,
                "COMPACT_MIN_REDUCTION_RATIO": 0.05,
                "MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS": 1,
            },
        },
    )
    idx = 0

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal idx
        if _is_summary_request(req):
            return say(f"Analysis summary after file {idx}."), ""
        if idx < num_files:
            fname = f"dataset_{idx}.csv"
            idx += 1
            # Compact every 3 files (realistic multi-turn growth, 6 messages between summaries)
            pt = 13_000 if idx % 3 == 0 else 4_000
            return use("Read", {"file_path": fname}, prompt_tokens=pt), ""
        return say(f"READONLY_ANALYSIS_{num_files}_COMPLETE"), ""

    with DynamicTurnServer(responder, context_window=25_000) as server:
        res = run_penna(work, server, "read-only data analysis", "--mode", "plan", home=home)

    assert res.ok, res.describe()
    assert f"READONLY_ANALYSIS_{num_files}_COMPLETE" in res.final_text
    assert len(res.tool_results("Read")) == num_files
    summaries = [e for e in res.events_of("compaction_done") if e.get("kind") == "summary"]
    assert len(summaries) >= 2, f"Expected >=2 summary compactions, got {summaries}"
    assert not any("compaction thrashing" in str(e.get("text") or "") for e in res.events_of("notice"))


@pytest.mark.parametrize(
    ("case_id", "filename", "op", "initial", "external", "attempted", "final_after_reread"),
    [
        ("edit_py_conflict", "app.py", "Edit", "VERSION = 1\n", "VERSION = 2\n", "VERSION = 3", "VERSION = 3\n"),
        ("edit_json_conflict", "cfg.json", "Edit", '{"v": 1}\n', '{"v": 2}\n', '{"v": 3}', '{"v": 3}\n'),
        ("edit_txt_conflict", "notes.txt", "Edit", "hello v1\n", "hello v2\n", "hello v3", "hello v3\n"),
        ("edit_md_conflict", "README.md", "Edit", "# Title 1\n", "# Title 2\n", "# Title 3", "# Title 3\n"),
        ("write_py_conflict", "mod.py", "Write", "X = 1\n", "X = 2\n", "X = 3\n", "X = 3\n"),
        ("write_json_conflict", "data.json", "Write", '{"a": 1}\n', '{"a": 2}\n', '{"a": 3}\n', '{"a": 3}\n'),
        ("write_txt_conflict", "memo.txt", "Write", "first\n", "second\n", "third\n", "third\n"),
        ("edit_unicode_conflict", "doc.txt", "Edit", "狀態=舊\n", "狀態=外部更新\n", "狀態=最終", "狀態=最終\n"),
    ],
    ids=lambda x: x if isinstance(x, str) else "",
)
def test_e2e_stale_read_edit_and_write_conflict_detection(
    tmp_path: Path,
    case_id: str,
    filename: str,
    op: str,
    initial: str,
    external: str,
    attempted: str,
    final_after_reread: str,
) -> None:
    work = write_files(tmp_path / "work", {filename: initial})
    target = work / filename
    mutated = False

    def responder(num: int, req: RecordedRequest) -> tuple[Turn, str]:
        nonlocal mutated
        if num == 1:
            return use("Read", {"file_path": filename}), ""
        if num == 2:
            if not mutated:
                target.write_text(external, encoding="utf-8", newline="\n")
                future = time.time() + 10.0
                os.utime(target, (future, future))
                mutated = True
            if op == "Edit":
                return use("Edit", {"file_path": filename, "old_string": initial.strip(), "new_string": attempted}), ""
            return use("Write", {"file_path": filename, "content": attempted}), ""
        if num == 3:
            err_msg = message_text(req.messages[-1])
            assert "modified externally since last Read" in err_msg, err_msg
            assert target.read_text(encoding="utf-8") == external
            return use("Read", {"file_path": filename}), ""
        if num == 4:
            if op == "Edit":
                return use("Edit", {"file_path": filename, "old_string": external.strip(), "new_string": attempted}), ""
            return use("Write", {"file_path": filename, "content": final_after_reread}), ""
        return say("CONFLICT_RESOLVED"), ""

    with DynamicTurnServer(responder) as server:
        res = run_penna(work, server, f"stale edit {case_id}", "--mode", "acceptEdits")

    assert res.ok, res.describe()
    assert "CONFLICT_RESOLVED" in res.final_text
    assert target.read_text(encoding="utf-8") == final_after_reread


def test_e2e_compaction_state_survives_session_resume(tmp_path: Path) -> None:
    """Torture class 1 (Persistence across restart/reload): compacted session resumes cleanly."""
    work = write_files(
        tmp_path / "work",
        {
            "a.log": "\n".join(f"alpha {i:03d} " + ("a" * 80) for i in range(1, 210)) + "\n",
            "b.log": "\n".join(f"beta {i:03d} " + ("b" * 80) for i in range(1, 210)) + "\n",
        },
    )
    home = tmp_path / "home"
    _user_settings(
        home,
        {
            "config": {"compact_clear_ratio": 0.10, "compact_threshold": 0.99},
            "constants": {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100},
        },
    )
    with ScriptedModelServer(
        [
            use("Read", {"file_path": "a.log"}, prompt_tokens=3000),
            use("Read", {"file_path": "b.log"}, prompt_tokens=6000),
            say("SESSION_1_COMPACTED"),
        ],
        context_window=25_000,
    ) as server1:
        r1 = run_penna(work, server1, "read both logs", home=home)
    assert r1.ok, r1.describe()

    with ScriptedModelServer([say("RESUMED_OK")], context_window=25_000) as server2:
        r2 = run_penna(work, server2, "what did we read?", "--continue", home=home)
    assert r2.ok, r2.describe()
    assert "RESUMED_OK" in r2.final_text
    replayed = [message_text(m) for m in server2.requests[0].messages if m.get("role") == "tool"]
    assert any('<context-pointer path="a.log" kind="file_read"' in t for t in replayed)
    _assert_message_pairing(server2.requests[0].messages)
