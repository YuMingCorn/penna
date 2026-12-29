"""End-to-end harness: the real `penna` program against a scripted model server over HTTP, with real tools.

Three pieces:

- `ScriptedModelServer`: a local OpenAI-compatible server on 127.0.0.1. You give it a script (a list of `Turn`s).
  Every chat request gets the next turn as a streamed SSE reply. The server records the full JSON of every request
  (messages, tools, sampling parameters). When the script runs out it answers HTTP 422 and the `with` block fails.
- `run_penna(...)`: `python -m penna -p <prompt> --output-format stream-json` as a subprocess with an isolated
  PENNA_HOME and a timeout. Returns a `Result` (exit code, parsed events, stderr, recorded requests).
- `start_tui(...)`: the same program inside a pseudo terminal (tests/terminal/driver.py), pointed at the same server.

Nothing here knows about penna internals. It only speaks the OpenAI wire format and reads the stream-json output,
so a test fails when behavior breaks and keeps passing when internals change.

    with ScriptedModelServer([use("Write", {"file_path": "a.txt", "content": "hi"}), say("done")]) as server:
        result = run_penna(workdir, server, "make a.txt")
    assert result.ok and (workdir / "a.txt").read_text() == "hi"
    assert "a.txt" in str(server.requests[1].messages[-1])      # the second request carries the tool result

Tests in tests/e2e are marked `e2e` automatically (tests/e2e/conftest.py).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import penna

from ..terminal.driver import TerminalSession
from ..terminal.penna_app import prompt_text

MODEL = "scripted-model"
API_KEY = "e2e-key"
_TEXT_PIECE = 16          # characters per streamed content delta: real servers stream small pieces
EXHAUSTED_STATUS = 422    # not retried by penna (it retries 408/409/429/5xx), so a missing turn fails at once
_KV_TEMPLATE_HEADER: tuple[str, ...] = ("<|im_start|>", "system", "\n", "template_v1", "<|im_sep|>")
_KV_TOKEN_RE = re.compile(r"\w+|[^\w\s]|\s+")


def _kv_chunk_tokens(text: str) -> list[str]:
    return _KV_TOKEN_RE.findall(text)


def _common_prefix_len(a: Sequence[str], b: Sequence[str]) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


# ---- the script ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any] | str      # a dict is sent as JSON; a str is sent as is (to script broken JSON)
    id: str = ""                         # empty: the server makes a unique id


@dataclass(frozen=True)
class Turn:
    """One model reply: optional reasoning, optional text, optional tool calls. No tool calls means the turn ends.

    `status` other than 200 makes the server answer that HTTP error instead (see `fail`); the request still uses up
    this turn, so a retry by penna takes the next one.

    `prompt_tokens` (when above 0) is what the server reports as the size of the prompt in its usage chunk, whatever
    the request really weighs. Penna decides to compact from this number, so a script can fill a small context
    window with one turn."""
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning: str = ""
    status: int = 200
    prompt_tokens: int = 0


def say(text: str, *, prompt_tokens: int = 0) -> Turn:
    return Turn(text=text, prompt_tokens=prompt_tokens)


def fail(status: int = 500, message: str = "scripted server error") -> Turn:
    """A turn where the server answers an HTTP error (500: penna retries, 4xx other than 408/409/429: it gives up)."""
    return Turn(text=message, status=status)


def use(name: str, arguments: dict[str, Any] | str, *, text: str = "", id: str = "", prompt_tokens: int = 0) -> Turn:
    return Turn(text=text, tool_calls=(ToolCall(name, arguments, id),), prompt_tokens=prompt_tokens)


def use_many(*calls: ToolCall, text: str = "") -> Turn:
    return Turn(text=text, tool_calls=calls)


# ---- the server ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, Any] | None

    @property
    def messages(self) -> list[dict[str, Any]]:
        return list((self.body or {}).get("messages") or [])

    @property
    def tools(self) -> list[dict[str, Any]]:
        return list((self.body or {}).get("tools") or [])

    @property
    def tool_names(self) -> list[str]:
        return [t["function"]["name"] for t in self.tools]

    def messages_of(self, role: str) -> list[dict[str, Any]]:
        return [m for m in self.messages if m.get("role") == role]


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def message_text(message: dict[str, Any]) -> str:
    """The text of one chat message, whether `content` is a string or a list of parts."""
    return _content_text(message.get("content"))


class _Handler(BaseHTTPRequestHandler):
    server: _HTTPServer

    def log_message(self, format: str, *args: Any) -> None:     # noqa: A002  keep pytest output quiet
        pass

    def _record(self, body: dict[str, Any] | None) -> RecordedRequest:
        headers = {k.lower(): v for k, v in self.headers.items()}
        return RecordedRequest(self.command, self.path, headers, body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        owner = self.server.owner
        owner._add_probe(self._record(None))
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/v1/models":
            entry: dict[str, Any] = {"id": owner.model, "object": "model"}
            if owner.context_window:
                entry["max_model_len"] = owner.context_window
            if owner.llamacpp_props is not None:
                entry["owned_by"] = "llamacpp"
            self._json(200, {"object": "list", "data": [entry]})
        elif path == "/props" and owner.llamacpp_props is not None:
            self._json(200, dict(owner.llamacpp_props))
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        owner = self.server.owner
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = None
        request = self._record(body)
        if not self.path.rstrip("/").endswith("/chat/completions"):
            owner._add_probe(request)
            self._json(404, {"error": {"message": "not found"}})
            return
        turn, number = owner._next_turn(request)
        if turn is None:
            self._json(EXHAUSTED_STATUS, {"error": {"message": f"ScriptedModelServer: the script has no turn for "
                                                               f"chat request #{number}"}})
            return
        if turn.status != 200:
            self._json(turn.status, {"error": {"message": turn.text}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for chunk in owner._chunks(turn, number, request):
                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionError):      # the client hung up (interrupted run): not an error here
            pass


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    owner: ScriptedModelServer


class ScriptedModelServer:
    """OpenAI-compatible chat server that replays a script, one `Turn` per chat request, and records every request."""

    def __init__(self, script: Sequence[Turn], *, model: str = MODEL, strict: bool = True,
                 context_window: int | None = None,
                 simulate_kv_cache: bool = False,
                 kv_slots: int = 1,
                 lcp_slot_routing: bool = True,
                 llamacpp_props: dict[str, object] | None = None) -> None:
        if kv_slots < 1:
            raise ValueError(f"kv_slots must be >= 1, got {kv_slots}")
        self.script = list(script)
        self.model = model
        self.context_window = context_window         # told to penna in the model list (vLLM's `max_model_len`)
        self.strict = strict                         # strict: leaving the `with` block checks the whole script ran
        self.simulate_kv_cache = simulate_kv_cache
        self.kv_slots = kv_slots
        self.lcp_slot_routing = lcp_slot_routing
        self.llamacpp_props = dict(llamacpp_props) if llamacpp_props is not None else None
        self.requests: list[RecordedRequest] = []    # chat completion requests, in arrival order
        self.probes: list[RecordedRequest] = []      # everything else (GET /v1/models, ...)
        self.exhausted: list[int] = []               # chat request numbers that arrived after the script ended
        self._lock = threading.Lock()
        self._kv_slot_tokens: list[list[str]] = [[] for _ in range(kv_slots)]
        self._kv_last_used: list[int] = [0] * kv_slots
        self._kv_tick = 0
        self._httpd: _HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    # -- lifecycle --

    def start(self) -> ScriptedModelServer:
        self._httpd = _HTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.owner = self
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="scripted-model", daemon=True)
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

    def __enter__(self) -> ScriptedModelServer:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
        if exc_type is None:
            self.assert_script_ran(unused_ok=not self.strict)

    # -- checks --

    @property
    def unused(self) -> int:
        return max(0, len(self.script) - len(self.requests))

    def assert_script_ran(self, *, unused_ok: bool = False) -> None:
        """Fail loudly when penna asked for more turns than scripted, or (unless unused_ok) asked for fewer."""
        if self.exhausted:
            raise AssertionError(f"script ran out: {len(self.script)} turn(s) scripted, penna sent "
                                 f"{len(self.requests)} chat requests (extra: #{self.exhausted})")
        if not unused_ok and self.unused:
            raise AssertionError(f"{self.unused} scripted turn(s) were never requested "
                                 f"({len(self.requests)} of {len(self.script)} used)")

    # -- used by the request handler (runs on server threads) --

    def _add_probe(self, request: RecordedRequest) -> None:
        with self._lock:
            self.probes.append(request)

    def _next_turn(self, request: RecordedRequest) -> tuple[Turn | None, int]:
        with self._lock:
            self.requests.append(request)
            number = len(self.requests)
            if number > len(self.script):
                self.exhausted.append(number)
                return None, number
            return self.script[number - 1], number

    def _tokenize_for_kv(self, request: RecordedRequest) -> list[str]:
        tokens: list[str] = list(_KV_TEMPLATE_HEADER)
        tools_json = json.dumps(request.tools, sort_keys=True, ensure_ascii=False)
        tokens.append("<|tools|>")
        tokens.extend(_kv_chunk_tokens(tools_json))
        for msg in request.messages:
            msg_json = json.dumps(msg, sort_keys=True, ensure_ascii=False)
            tokens.append("<|msg|>")
            tokens.extend(_kv_chunk_tokens(msg_json))
        return tokens

    def _update_kv_cache(self, tokens: list[str]) -> int:
        with self._lock:
            prefixes = [_common_prefix_len(slot, tokens) for slot in self._kv_slot_tokens]
            if self.lcp_slot_routing:
                # Real llama-server LCP routing: even a small chat-template header match can claim the lead slot.
                chosen = max(
                    range(self.kv_slots),
                    key=lambda idx: (prefixes[idx], -self._kv_last_used[idx], -idx),
                )
            else:
                header_len = len(_KV_TEMPLATE_HEADER)
                strong = [idx for idx, plen in enumerate(prefixes) if plen > header_len]
                if strong:
                    chosen = max(strong, key=lambda idx: (prefixes[idx], -self._kv_last_used[idx], -idx))
                else:
                    empty = [idx for idx, slot in enumerate(self._kv_slot_tokens) if not slot]
                    if empty:
                        chosen = empty[0]
                    else:
                        chosen = min(range(self.kv_slots), key=lambda idx: (self._kv_last_used[idx], idx))
            cached = prefixes[chosen]
            self._kv_tick += 1
            self._kv_slot_tokens[chosen] = tokens
            self._kv_last_used[chosen] = self._kv_tick
            return cached

    def _chunks(self, turn: Turn, number: int, request: RecordedRequest) -> list[dict[str, Any]]:
        base = {"id": f"chatcmpl-{number}", "object": "chat.completion.chunk", "created": 1700000000,
                "model": self.model}

        def choice(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

        out = [choice({"role": "assistant"})]
        if turn.reasoning:
            out.append(choice({"reasoning_content": turn.reasoning}))
        for i in range(0, len(turn.text), _TEXT_PIECE):
            out.append(choice({"content": turn.text[i:i + _TEXT_PIECE]}))
        for index, call in enumerate(turn.tool_calls):
            raw = call.arguments if isinstance(call.arguments, str) else json.dumps(call.arguments, ensure_ascii=False)
            half = len(raw) // 2
            head = {"index": index, "id": call.id or f"call_{number}_{index}", "type": "function",
                    "function": {"name": call.name, "arguments": raw[:half]}}
            out.append(choice({"tool_calls": [head]}))
            out.append(choice({"tool_calls": [{"index": index, "function": {"arguments": raw[half:]}}]}))
        out.append(choice({}, "tool_calls" if turn.tool_calls else "stop"))
        completion_tokens = max(1, (len(turn.text) + sum(len(str(c.arguments)) for c in turn.tool_calls)) // 4)
        if self.simulate_kv_cache:
            tokens = self._tokenize_for_kv(request)
            cached_tokens = self._update_kv_cache(tokens)
            prompt_tokens = turn.prompt_tokens or max(1, len(tokens))
            cached_tokens = min(cached_tokens, prompt_tokens)
            usage: dict[str, Any] = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
            }
        else:
            prompt_tokens = turn.prompt_tokens or max(1, len(json.dumps(request.body or {}, ensure_ascii=False)) // 4)
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            }
        out.append({**base, "choices": [], "usage": usage})
        return out


# ---- the real program ----------------------------------------------------------------------------------------------

def isolated_env(home: Path, server: ScriptedModelServer, *, tui: bool = False) -> dict[str, str]:
    """Environment for a penna subprocess: nothing from the developer machine changes its behavior.

    Variables that steer penna or a model provider are removed, HOME and PENNA_HOME point at `home` (so the
    trust list, settings, sessions and skills are never the developer's), and proxy variables are dropped so the
    request to 127.0.0.1 is never routed elsewhere. The code under test is this checkout, not an installed copy.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
           and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "TERM")}
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home), USERPROFILE=str(home), PENNA_HOME=str(home / ".penna"),
        OPENAI_BASE_URL=server.base_url, OPENAI_API_KEY=API_KEY, AGENT_MODEL=server.model,
        AGENT_BROWSER="false", PYTHONUTF8="1", NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]),
    )
    if tui:
        env["TERM"] = "xterm-256color"       # prompt_toolkit does no line editing when TERM is dumb or missing
    return env


def _default_home(workdir: Path) -> Path:
    return workdir.with_name(workdir.name + "-home")      # next to the workdir, never inside it


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str
    events: list[dict[str, Any]]                 # one dict per stream-json line on stdout
    requests: list[RecordedRequest]              # the server's chat requests when the process ended
    home: Path
    argv: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def events_of(self, type_: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("type") == type_]

    @property
    def text(self) -> str:
        """All streamed assistant text, in order."""
        return "".join(str(e.get("text") or "") for e in self.events_of("text_delta"))

    @property
    def done(self) -> dict[str, Any] | None:
        done = self.events_of("done")
        return done[-1] if done else None

    @property
    def final_text(self) -> str:
        return str((self.done or {}).get("final_text") or "")

    def tool_results(self, name: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.events_of("tool_result") if name is None or e.get("name") == name]

    def describe(self) -> str:
        return (f"exit {self.returncode}\n--- stdout ---\n{self.stdout[-4000:]}\n--- stderr ---\n{self.stderr[-4000:]}")


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    proc.kill()


def run_penna(workdir: Path, server: ScriptedModelServer, prompt: str | None, *args: str, home: Path | None = None,
              env: dict[str, str] | None = None, trust: bool = True, timeout: float = 90.0,
              stdin_text: str | None = None) -> Result:
    """Run `python -m penna -p [prompt] --output-format stream-json` in `workdir` against `server`.

    `args` are extra penna flags (`--mode plan`, `--resume ID`, ...); `env` adds or overrides environment variables.
    When `stdin_text` is given, it is piped into stdin; when `prompt` is None, bare `-p` is passed.
    A run that outlives `timeout` is killed (with its children) and the test fails with its output.
    """
    home = home or _default_home(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    p_args = ["-p"] if prompt is None else ["-p", prompt]
    argv = [sys.executable, "-m", "penna", *p_args, "--output-format", "stream-json",
            "--base-url", server.base_url, "--api-key", API_KEY, "--model", server.model,
            "--workdir", str(workdir), *(["--trust"] if trust else []), *args]
    proc = subprocess.Popen(argv, cwd=workdir, env={**isolated_env(home, server), **(env or {})},
                            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        stdout, stderr = proc.communicate(timeout=15)
        raise AssertionError(f"penna did not finish within {timeout:g} s; "
                             f"{len(server.requests)} chat request(s) reached the server\n"
                             f"--- stdout ---\n{stdout[-4000:]}\n--- stderr ---\n{stderr[-4000:]}") from None
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return Result(proc.returncode, stdout, stderr, events, list(server.requests), home, argv)


def start_tui(workdir: Path, server: ScriptedModelServer, *, home: Path | None = None, inline: bool = False,
              env: dict[str, str] | None = None, timeout: float = 60.0) -> TerminalSession:
    """Start penna in a pseudo terminal (full-screen UI; `inline=True` for the `--no-tui` line UI), talking to
    `server`. Returns once the welcome screen and an empty prompt line show. Use as `with start_tui(...) as term:`."""
    home = home or _default_home(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "penna", "--trust", "--workdir", str(workdir),
            "--base-url", server.base_url, "--api-key", API_KEY, "--model", server.model,
            *(["--no-tui"] if inline else [])]
    term = TerminalSession.start(argv, {**isolated_env(home, server, tui=True), **(env or {})}, workdir)
    try:
        term.wait_for("Welcome to penna", timeout)
        term.wait_until(lambda: prompt_text(term) == "", timeout, "an empty prompt line")
        term.wait_stable(0.5)       # the prompt is drawn before prompt_toolkit starts reading keys
    except BaseException:
        term.close()
        raise
    return term
