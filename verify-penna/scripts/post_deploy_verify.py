#!/usr/bin/env python3
"""Post-deploy verification of `penna web` (src/penna/cli/web.py) with real HTTP requests.

penna's only network service is `penna web`: one server per user, on 127.0.0.1, protected by a random token (header
X-Penna-Token or ?t=), a Host check and an Origin check. Routes:
  GET /            page (no token needed)          GET /files       visible files of the workdir
  GET /download    ?name=<plain file name>         POST /upload     body = bytes, header X-Filename
  POST /ask        {"prompt": ...} -> NDJSON event stream; 409 while a run is going
  POST /answer     {"id", "allow", "always"} for a permission card, {"id", "answers": [{selected, text, skipped}]}
                   (one entry per question) for an AskUser question
  POST /stop       cancels the run and every pending card

Two modes:
  self-hosted (default)  starts `python -m penna web` in a temp workdir with a scripted stub model
                         (scripts/stub_model.py), seeds test data, runs every test, stops it and removes the temp dir.
  attach                 --url 'http://127.0.0.1:<port>/?t=<token>' --workdir <dir>: tests an instance that is
                         already running. Only tests that need no scripted model run; test files carry a unique
                         prefix and are removed at the end.

Standard library only. Prints a summary, writes JSON results (--out), exit code 0 when every check passed, else 1.
"""

from __future__ import annotations

import argparse
import collections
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
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit, parse_qs

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
from stub_model import StubModel  # noqa: E402

URL_RX = re.compile(r"http://127\.0\.0\.1:(\d+)/\?t=([A-Za-z0-9_\-]+)")
SCRUB = ("AGENT_", "OPENAI_", "PENNA_", "PYTHONPATH", "PYTHONHOME")


# ============================================================================ raw HTTP (full control of Host/Origin)

class Resp:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8"))
        except ValueError:
            return None

    def __repr__(self) -> str:
        return f"<{self.status} {self.body[:120]!r}>"


def _request_bytes(method: str, path: str, host: str, headers: dict | None, body: bytes | None,
                   content_length: int | str | None = None) -> bytes:
    h = {"Host": host, "Connection": "close", **(headers or {})}
    if body is not None or content_length is not None:
        h["Content-Length"] = str(content_length if content_length is not None else len(body or b""))
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"
    return head.encode("latin-1") + (body or b"")


def _read_head(sock: socket.socket) -> tuple[int, dict, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    try:
        status = int(lines[0].split(" ")[1])
    except (IndexError, ValueError):
        status = 0
    headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:]) if k}
    return status, headers, rest


def _read_rest(sock: socket.socket, rest: bytes) -> bytes:
    data = rest
    while True:
        try:
            chunk = sock.recv(65536)
        except (socket.timeout, OSError):
            break
        if not chunk:
            break
        data += chunk
    return data


class Target:
    """Where penna web listens, and how to build authenticated or deliberately broken requests."""

    def __init__(self, port: int, token: str):
        self.port, self.token = port, token
        self.host = f"127.0.0.1:{port}"
        self.status_log: collections.Counter = collections.Counter()

    def connect(self, timeout: float = 60) -> socket.socket:
        s = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        return s

    def auth(self, extra: dict | None = None) -> dict:
        return {"X-Penna-Token": self.token, **(extra or {})}

    def send(self, method: str, path: str, *, headers: dict | None = None, body: bytes | None = None,
             host: str | None = None, content_length: int | str | None = None, sock: socket.socket | None = None,
             barrier: threading.Barrier | None = None, timeout: float = 60) -> Resp:
        s = sock or self.connect(timeout)
        try:
            data = _request_bytes(method, path, host or self.host, headers, body, content_length)
            if barrier is not None:
                barrier.wait(timeout=30)
            s.sendall(data)
            status, h, rest = _read_head(s)
            resp = Resp(status, h, _read_rest(s, rest))
        except OSError as e:
            resp = Resp(0, {}, f"{type(e).__name__}: {e}".encode())
        finally:
            s.close()
        self.status_log[resp.status] += 1
        return resp

    def get(self, path: str, **kw) -> Resp:
        return self.send("GET", path, headers=self.auth(kw.pop("headers", None)), **kw)

    def post_json(self, path: str, obj, **kw) -> Resp:
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
        return self.send("POST", path, headers=self.auth({"Content-Type": "application/json", **kw.pop("headers", {})}),
                         body=body, **kw)

    def upload(self, name: str, data: bytes, **kw) -> Resp:
        return self.send("POST", "/upload", headers=self.auth({"X-Filename": quote(name), **kw.pop("headers", {})}),
                         body=data, **kw)


class AskStream:
    """POST /ask and keep reading its NDJSON events in a thread."""

    def __init__(self, target: Target, prompt: str, *, sock: socket.socket | None = None,
                 barrier: threading.Barrier | None = None):
        self.target, self.events, self.status, self.body = target, [], None, b""
        self.closed = threading.Event()
        self.started = threading.Event()
        self._cond = threading.Condition()
        self._sock = sock or target.connect(120)
        self._data = _request_bytes("POST", "/ask", target.host,
                                    target.auth({"Content-Type": "application/json"}),
                                    json.dumps({"prompt": prompt}).encode("utf-8"))
        self._barrier = barrier
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        s = self._sock
        try:
            if self._barrier is not None:
                self._barrier.wait(timeout=30)
            s.sendall(self._data)
            self.status, _, rest = _read_head(s)
            self.target.status_log[self.status] += 1
            self.started.set()
            if self.status != 200:
                self.body = _read_rest(s, rest)
                return
            buf = rest
            while True:
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        with self._cond:
                            try:
                                self.events.append(json.loads(line))
                            except ValueError:
                                self.events.append({"type": "_unparsable", "raw": line[:200].decode("utf-8", "replace")})
                            self._cond.notify_all()
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except OSError:
            pass
        finally:
            self.started.set()
            s.close()
            with self._cond:
                self.closed.set()
                self._cond.notify_all()

    def wait_for(self, etype: str, timeout: float = 60) -> dict | None:
        end = time.monotonic() + timeout
        with self._cond:
            while True:
                for e in self.events:
                    if e.get("type") == etype:
                        return e
                left = end - time.monotonic()
                if left <= 0 or self.closed.is_set():
                    return None
                self._cond.wait(min(left, 0.5))

    def wait_closed(self, timeout: float = 60) -> bool:
        return self.closed.wait(timeout)


def burst(n: int, fn) -> list:
    """Run fn(i, barrier) in n threads that release their requests together (threading.Barrier)."""
    barrier = threading.Barrier(n)
    out: list = [None] * n

    def work(i: int) -> None:
        try:
            out[i] = fn(i, barrier)
        except Exception as e:  # noqa: BLE001
            out[i] = e

    ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    return out


# ============================================================================ results

class Results:
    def __init__(self):
        self.tests: list[dict] = []
        self.cur: dict | None = None

    def test(self, name: str, purpose: str) -> None:
        self.cur = {"test": name, "purpose": purpose, "checks": [], "skipped": None}
        self.tests.append(self.cur)
        print(f"\n## {name}: {purpose}")

    def skip(self, name: str, purpose: str, why: str) -> None:
        self.tests.append({"test": name, "purpose": purpose, "checks": [], "skipped": why})
        print(f"\n## {name}: SKIPPED ({why})")

    def check(self, label: str, ok: bool, detail="", known: str | None = None) -> bool:
        """known: the id of a known, still open finding this check proves. A failing known check is reported as KNOWN and does not
        change the exit code unless --strict; once the product is fixed it simply passes."""
        self.cur["checks"].append({"check": label, "ok": bool(ok), "detail": str(detail)[:600], "known": known})
        tag = "PASS" if ok else (f"KNOWN {known}" if known else "FAIL")
        print(f"  {tag}  {label}" + (f"  [{str(detail)[:200]}]" if detail and not ok else ""))
        return ok

    def summary(self, strict: bool = False) -> dict:
        rows = [(t["test"], c) for t in self.tests for c in t["checks"]]
        bad = [(t, c) for t, c in rows if not c["ok"] and (strict or not c["known"])]
        known = [(t, c) for t, c in rows if not c["ok"] and c["known"] and not strict]
        return {"tests": len(self.tests), "skipped": sum(1 for t in self.tests if t["skipped"]),
                "checks": len(rows), "failed": len(bad), "known_open": len(known), "strict": strict,
                "failed_checks": [f"{t}: {c['check']}" for t, c in bad],
                "known_open_checks": [f"{c['known']} {t}: {c['check']}" for t, c in known]}


# ============================================================================ environment: self-hosted or attached

class Env:
    """Test data, the target, and (self-hosted) the penna web process and stub model it owns."""

    def __init__(self, args):
        self.args = args
        self.self_hosted = not args.url
        self.run_id = uuid.uuid4().hex[:8]
        self.prefix = "vh-" if self.self_hosted else f"vh-{self.run_id}-"
        self.created: set[str] = set()     # names this run expects to exist in the workdir at the end
        self.proc: subprocess.Popen | None = None
        self.stub: StubModel | None = None
        self.root: Path | None = None
        self.workdir: Path | None = None   # set by setup(); teardown() must work before that too
        self.outside: Path | None = None
        self.out_lines: list[str] = []

    # ---------------------------------------------------------------- setup
    def setup(self) -> Target:
        if not self.self_hosted:
            u = urlsplit(self.args.url)
            token = parse_qs(u.query).get("t", [""])[0]
            if not (u.hostname == "127.0.0.1" and u.port and token):
                raise SystemExit("--url must look like http://127.0.0.1:<port>/?t=<token> (as penna web prints it)")
            self.workdir = Path(self.args.workdir).resolve()
            if not self.workdir.is_dir():
                raise SystemExit("--workdir must be the folder that penna web serves")
            self.outside = None
            self.penna_home = None
            self.seed = f"{self.prefix}seed.txt"
            (self.workdir / self.seed).write_bytes(b"seed\n")
            self.created.add(self.seed)
            return Target(u.port, token)
        self.root = Path(tempfile.mkdtemp(prefix="verify-penna-")).resolve()
        self.workdir = self.root / "work"
        self.workdir.mkdir()
        home = self.root / "home"
        home.mkdir()
        self.outside = self.root / "outside.txt"           # traversal target next to the workdir
        self.outside.write_bytes(b"outside, must never be served or overwritten\n")
        self.seed = f"{self.prefix}seed.txt"
        seeds = {self.seed: b"seed\n", f"{self.prefix}private-notes.txt": b"secret\n", ".hidden.txt": b"h\n",
                 "~$lock.xlsx": b"lock\n"}
        for name, data in seeds.items():
            (self.workdir / name).write_bytes(data)
        self.created |= set(seeds)
        (self.workdir / ".penna").mkdir()
        # deny rules: the web routes must honour them (web.py _check, _visible)
        (self.workdir / ".penna" / "settings.json").write_text(json.dumps(
            {"permissions": {"deny": [f"Write({self.prefix}blocked*)", f"Read({self.prefix}private*)"]}}),
            encoding="utf-8")
        self.penna_home = self.root / "penna_home"
        self.stub = StubModel().start()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(SCRUB)}
        env.update({"OPENAI_BASE_URL": self.stub.base_url, "OPENAI_API_KEY": "stub-key", "AGENT_MODEL": "stub",
                     "AGENT_CONTEXT_TOKENS": "128000", "AGENT_BROWSER": "false", "PENNA_HOME": str(self.penna_home),
                     "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(self.args.penna_root),
                     "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "AGENT_MODE": "default", "NO_COLOR": "1"})
        env.pop("HOMEDRIVE", None)
        env.pop("HOMEPATH", None)
        cmd = [str(self.args.python), "-m", "penna", "web", "--no-browser", "--trust",
               "--workdir", str(self.workdir), "--mode", "default"]
        self.proc = subprocess.Popen(cmd, cwd=str(self.workdir), env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=os.name != "nt")
        found: dict = {}

        def pump() -> None:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace")
                self.out_lines.append(line)
                m = URL_RX.search(line)
                if m and not found:
                    found["port"], found["token"] = int(m.group(1)), m.group(2)

        threading.Thread(target=pump, daemon=True).start()
        end = time.monotonic() + self.args.start_timeout
        while not found and time.monotonic() < end and self.proc.poll() is None:
            time.sleep(0.2)
        if not found:
            self.teardown()
            raise SystemExit("penna web did not print its URL in time. Output:\n" + "".join(self.out_lines)[-2000:])
        return Target(found["port"], found["token"])

    # ---------------------------------------------------------------- teardown
    def teardown(self) -> dict:
        report = {}
        if self.proc is not None and self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
            else:
                import signal
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            report["penna_web_stopped"] = self.proc.poll() is not None
        if self.stub is not None:
            self.stub.stop()
            self.stub = None      # teardown may run twice (setup failure path); stop the stub once
        if self.root is not None:
            for _ in range(5):
                shutil.rmtree(self.root, ignore_errors=True)
                if not self.root.exists():
                    break
                time.sleep(1)
            report["temp_removed"] = not self.root.exists()
        elif not self.self_hosted and self.workdir is not None and self.workdir.is_dir():
            removed = []
            for p in self.workdir.iterdir():
                if p.name.startswith(self.prefix) and p.is_file():
                    p.unlink()
                    removed.append(p.name)
            report["removed_test_files"] = removed
        return report

    def main_session_events(self) -> list[dict]:
        sys.path.insert(0, str(self.args.penna_root))
        from penna.context.config import sanitize_path_key
        home = Path(self.penna_home or os.environ.get("PENNA_HOME") or Path.home() / ".penna")
        sdir = home / "projects" / sanitize_path_key(str(self.workdir.resolve()))
        out = []
        for p in sorted(sdir.glob("*.jsonl")) if sdir.is_dir() else []:
            if "." in p.stem:
                continue
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") == "event":
                    out.append(rec["event"])
        return out


# ============================================================================ tests

def t_auth(R: Results, T: Target, E: Env) -> None:
    R.test("auth_matrix", "every route refuses a missing or wrong token, a foreign Host and a foreign Origin (403), "
                          "with no side effect")
    n_model = len(E.stub.requests) if E.stub else None
    routes = [("GET", "/files", None), ("GET", f"/download?name={quote(E.seed)}", None), ("POST", "/upload", b"x"),
              ("POST", "/ask", b'{"prompt": "hi"}'), ("POST", "/answer", b'{"id": "x", "allow": true}'),
              ("POST", "/stop", b"{}")]
    variants = {
        "no_token": ({}, None),
        "wrong_token": ({"X-Penna-Token": "A" * len(T.token)}, None),
        "foreign_host": ({"X-Penna-Token": T.token}, f"evil.example:{T.port}"),
        "other_port_host": ({"X-Penna-Token": T.token}, f"127.0.0.1:{T.port + 1}"),
        "foreign_origin": ({"X-Penna-Token": T.token, "Origin": "http://evil.example"}, None),
        "null_origin": ({"X-Penna-Token": T.token, "Origin": "null"}, None),
    }
    probes = []
    for vname, (hdrs, host) in variants.items():
        for method, path, body in routes:
            h = dict(hdrs)
            if path == "/upload":
                name = f"{E.prefix}authprobe-{vname}.txt"
                probes.append(name)
                h["X-Filename"] = name
            r = T.send(method, path, headers=h, body=body, host=host)
            R.check(f"{vname} {method} {path.split('?')[0]} -> 403", r.status == 403, r)
    R.check("no upload probe file was created", not any((E.workdir / p).exists() for p in probes),
            [p for p in probes if (E.workdir / p).exists()])
    if E.stub:
        R.check("no refused /ask reached the model", len(E.stub.requests) == n_model,
                f"{len(E.stub.requests) - n_model} model request(s)")
    r = T.send("GET", "/", headers={})
    R.check("GET / without token -> 200 (the page holds no secret, by design)", r.status == 200, r)
    r = T.send("GET", "/files", headers={"X-Penna-Token": T.token})
    R.check("token in header -> 200", r.status == 200, r)
    r = T.send("GET", f"/files?t={T.token}", headers={})
    R.check("token in ?t= -> 200", r.status == 200, r)


def t_routes(R: Results, T: Target, E: Env) -> None:
    R.test("route_matrix", "unknown paths are 404, wrong methods on known paths are 405")
    for method, path, want in [("GET", "/ask", 405), ("POST", "/files", 405), ("PUT", "/upload", 405),
                               ("DELETE", "/answer", 405), ("GET", "/admin", 404), ("POST", "/../files", 404)]:
        r = T.send(method, path, headers=T.auth(), body=b"{}" if method != "GET" else None)
        R.check(f"{method} {path} -> {want}", r.status == want, r)


def t_race_upload(R: Results, T: Target, E: Env, n: int) -> None:
    R.test("race_upload_same_name", f"{n} uploads of one new file name released together: exactly one wins (200), "
                                    "the others get 409, none 500, the file holds one complete body")
    name = f"{E.prefix}race-upload.bin"
    bodies = [bytes([65 + i % 26]) * 200_000 for i in range(n)]
    res = burst(n, lambda i, b: T.upload(name, bodies[i], barrier=b))
    codes = collections.Counter(r.status if isinstance(r, Resp) else "exc" for r in res)
    R.check("exactly one 200", codes.get(200) == 1, dict(codes))
    R.check("all others 409", codes.get(409) == n - 1, dict(codes))
    R.check("no 500 and no exception", not codes.get(500) and not codes.get("exc"), dict(codes))
    p = E.workdir / name
    winner = next((i for i, r in enumerate(res) if isinstance(r, Resp) and r.status == 200), None)
    ok = p.is_file() and winner is not None and p.read_bytes() == bodies[winner]
    R.check("file content == the winner's whole body (no interleaving, no truncation)", ok,
            f"size={p.stat().st_size if p.exists() else None}")
    E.created.add(name)
    r = T.upload(name, b"replay")
    R.check("replayed upload of the same name -> 409, file unchanged",
            r.status == 409 and p.read_bytes() == bodies[winner if winner is not None else 0], r)


def _tool_turn(call_id: str, name: str, args: dict) -> dict:
    return {"tool_calls": [{"id": call_id, "name": name, "arguments": args}]}


def t_race_ask_and_answer(R: Results, T: Target, E: Env, n: int) -> None:
    R.test("race_ask", f"{n} POST /ask released together while idle: exactly one run starts (200), the rest get "
                       "409")
    raced = f"{E.prefix}raced.md"   # a doc file: the turn-end gate asks for no check, so the model runs exactly twice
    E.stub.push(_tool_turn("call_race_1", "Write", {"file_path": raced, "content": "raced-content\n"}),
                {"text": "Finished."})
    n_model = len(E.stub.requests)
    barrier = threading.Barrier(n)
    streams = [AskStream(T, f"Write {raced}.", barrier=barrier) for _ in range(n)]
    for s in streams:
        s.started.wait(60)
    codes = collections.Counter(s.status for s in streams)
    R.check("exactly one 200", codes.get(200) == 1, dict(codes))
    R.check("all others 409", codes.get(409) == n - 1, dict(codes))
    R.check("no 500", not codes.get(500), dict(codes))
    winners = [s for s in streams if s.status == 200]
    if not winners:
        R.check("a run started", False, dict(codes))
        return
    win = winners[0]
    card = win.wait_for("permission_request", 60)
    R.check("the run asks for permission to write (default mode)", card is not None, win.events[-3:])
    if card is None:
        return
    cid = card.get("tool_call_id")

    R.test("race_answer", f"{n} POST /answer for one card released together, half allow and half deny: exactly one "
                          "is accepted (200), the rest 404, the tool runs at most once and follows the accepted answer")
    res = burst(n, lambda i, b: T.post_json("/answer", {"id": cid, "allow": i % 2 == 0}, barrier=b))
    codes = collections.Counter(r.status if isinstance(r, Resp) else "exc" for r in res)
    R.check("exactly one 200", codes.get(200) == 1, dict(codes))
    R.check("all others 404 (card already answered)", codes.get(404) == n - 1, dict(codes))
    R.check("no 500 and no exception", not codes.get(500) and not codes.get("exc"), dict(codes))
    acc = next((i for i, r in enumerate(res) if isinstance(r, Resp) and r.status == 200), None)
    done = win.wait_for("done", 60)
    R.check("the run ends with a done event", done is not None, win.events[-3:])
    allowed = acc is not None and acc % 2 == 0
    p = E.workdir / raced
    if allowed:
        R.check("accepted answer was allow -> file written once with the scripted content",
                p.is_file() and p.read_bytes().replace(b"\r\n", b"\n") == b"raced-content\n",
                p.read_bytes() if p.exists() else None)   # Write uses text mode: CRLF on Windows (tools/files.py:99)
        E.created.add(raced)
    else:
        R.check("accepted answer was deny -> file not written", not p.exists())
    for k in range(3):
        r = T.post_json("/answer", {"id": cid, "allow": True})
        R.check(f"replay {k + 1} of the answer after the run -> 404", r.status == 404, r)
    results = [e for e in E.main_session_events() if e.get("type") == "tool_result" and e.get("tool_call_id") == cid]
    R.check("session log holds exactly one tool_result for the card's call", len(results) == 1, len(results))
    model_calls = [q for q in E.stub.requests[n_model:] if not q["aux"]]
    R.check("the model was called exactly twice (tool turn + final turn), not once per /ask",
            len(model_calls) == 2, len(model_calls))
    R.check("no scripted turn left over", E.stub.pending_turns() == 0, E.stub.pending_turns())


def t_stop(R: Results, T: Target, E: Env) -> None:
    R.test("stop_cancels_card", "POST /stop while a card waits: the card dies (later answer 404), the tool never "
                                "runs, the server returns to idle and accepts the next /ask")
    target = f"{E.prefix}stopped.txt"
    E.stub.push(_tool_turn("call_stop_1", "Write", {"file_path": target, "content": "x\n"}), {"text": "unused"})
    s = AskStream(T, f"Write {target}.")
    card = s.wait_for("permission_request", 60)
    R.check("card shown", card is not None, s.events[-3:])
    r = T.post_json("/stop", {})
    R.check("/stop during a run -> 200 {stopped: true}", r.status == 200 and (r.json() or {}).get("stopped") is True, r)
    R.check("the stream closes", s.wait_closed(30))
    if card:
        r = T.post_json("/answer", {"id": card.get("tool_call_id"), "allow": True})
        R.check("answer after stop -> 404", r.status == 404, r)
    time.sleep(0.5)
    R.check("the tool never ran (file absent)", not (E.workdir / target).exists())
    r = T.post_json("/stop", {})
    R.check("/stop when idle -> 200 {stopped: false}", r.status == 200 and (r.json() or {}).get("stopped") is False, r)
    with E.stub.lock:
        E.stub.turns.clear()      # the cancelled run never consumed its final turn
    E.stub.push({"text": "after stop"})
    s2 = AskStream(T, "Say something.")
    R.check("next /ask is accepted (200) and finishes", s2.wait_for("done", 60) is not None and s2.status == 200,
            (s2.status, s2.events[-2:]))


def t_ask_user(R: Results, T: Target, E: Env) -> None:
    R.test("ask_user_answer_shape", "an AskUser question accepts only {id, answers: [...]}: a permission-shaped answer, "
                                    "a blank entry or an option that is not offered is 400, the first real answer wins, "
                                    "a second is 404")
    E.stub.push(_tool_turn("call_q_1", "AskUser", {"questions": [{
        "header": "Colour", "question": "Which colour?",
        "options": [{"label": "red", "description": "warm"}, {"label": "blue", "description": "cool"}]}]}),
                {"text": "Noted."})
    n_model = len(E.stub.requests)
    s = AskStream(T, "Ask me a colour.")
    q = s.wait_for("user_question", 60)
    R.check("question shown", q is not None, s.events[-3:])
    if q is None:
        return
    qid = q.get("tool_call_id")
    def pick(*labels: str) -> dict:
        return {"id": qid, "answers": [{"selected": list(labels), "text": None, "skipped": False}]}

    for label, payload, want in [("permission shape {allow: true}", {"id": qid, "allow": True}, 400),
                                 ("blank answer", {"id": qid, "answers": [{"selected": [], "text": "   ",
                                                                           "skipped": False}]}, 400),
                                 ("non-list answers", {"id": qid, "answers": 7}, 400),
                                 ("option that is not offered", pick("green"), 400),
                                 ("real answer", pick("blue"), 200),
                                 ("second answer", pick("red"), 404)]:
        r = T.post_json("/answer", payload)
        R.check(f"{label} -> {want}", r.status == want, r)
    R.check("run finishes", s.wait_for("done", 60) is not None, s.events[-2:])
    after = [x for x in E.stub.requests[n_model:] if not x["aux"]]
    R.check("the model received the accepted answer 'blue', not 'red'",
            any("blue" in x["last_text"] for x in after) and not any("red" in x["last_text"] and "blue" not in
                                                                      x["last_text"] for x in after),
            [x["last_text"][:80] for x in after])


def t_edges(R: Results, T: Target, E: Env) -> None:
    R.test("boundary_inputs", "malformed names, sizes and bodies are refused (400/404/413) without side effects; "
                              "deny rules hold on the web routes (403)")
    before = sorted(p.name for p in E.workdir.iterdir())
    outside_before = E.outside.read_bytes() if E.outside else None
    bad_names = [".env", "../escape.txt", "..\\escape.txt", "sub/escape.txt", "C:escape.txt", "CON", "con.txt",
                 "NUL.txt", "COM1", "~$escape.xlsx", "escape.", "escape. ", "", "   ", "x" * 201, "a\tb.txt",
                 "%2e%2e%2fescape.txt"]
    for nm in bad_names:
        hdr_name = nm if nm.startswith("%") else quote(nm)
        r = T.send("POST", "/upload", headers=T.auth({"X-Filename": hdr_name}), body=b"evil")
        R.check(f"upload name {nm[:30]!r} -> 400", r.status == 400, r)
    new = set(p.name for p in E.workdir.iterdir()) - set(before)
    if not E.self_hosted:   # a real user may be saving files meanwhile: only names these uploads could produce count
        new = {n for n in new if "escape" in n.lower() or n.strip() in {b.strip() for b in bad_names}
               or n.upper().startswith(("CON", "NUL", "COM1", "X" * 20, "A\tB"))}
    R.check("no file appeared in the workdir", not new, sorted(new))
    if E.root:
        R.check("nothing escaped next to the workdir", not (E.root / "escape.txt").exists())
    r = T.upload(f"  {E.prefix}trimmed.txt  ", b"t")
    R.check("surrounding spaces are trimmed, not refused -> 200 under the trimmed name",
            r.status == 200 and (r.json() or {}).get("name") == f"{E.prefix}trimmed.txt", r)
    E.created.add(f"{E.prefix}trimmed.txt")
    uni = f"{E.prefix}報表 2026.txt"
    r = T.upload(uni, "金額 1,234\n".encode("utf-8"))
    R.check("positive control: a Unicode name with a space -> 200", r.status == 200, r)
    E.created.add(uni)
    r = T.send("POST", "/upload", headers=T.auth({"X-Filename": f"{E.prefix}neg.txt"}), body=None, content_length=-1)
    R.check("Content-Length -1 -> 400", r.status == 400, r)
    r = T.send("POST", "/upload", headers=T.auth({"X-Filename": f"{E.prefix}big.txt"}), body=None,
               content_length=50 * 1024 * 1024 + 1)
    R.check("Content-Length 50 MiB + 1 -> 413, refused before the body is read", r.status == 413, r)
    r = T.send("POST", "/upload", headers=T.auth({"X-Filename": f"{E.prefix}nan.txt"}), body=None, content_length=None,
               )
    R.check("upload with no body -> creates an empty file or refuses, never 500", r.status in (200, 400), r)
    if r.status == 200:
        E.created.add(f"{E.prefix}nan.txt")
    n_model = len(E.stub.requests) if E.stub else None
    for label, body, want in [("not JSON", b"{oops", 400), ("JSON array", b"[1]", 400), ("empty prompt", b'{"prompt": ""}', 400),
                              ("blank prompt", b'{"prompt": "   "}', 400), ("invalid UTF-8", b'{"prompt": "\xff"}', 400)]:
        r = T.post_json("/ask", body)
        R.check(f"/ask {label} -> {want}", r.status == want, r)
    if E.stub:
        R.check("no refused /ask reached the model", len(E.stub.requests) == n_model)
    for label, body, want in [("empty object", {}, 404), ("unknown id", {"id": "call_nope", "allow": True}, 404),
                              ("not JSON", b"nope", 400)]:
        r = T.post_json("/answer", body)
        R.check(f"/answer {label} -> {want}", r.status == want, r)
    for label, name, want in [("traversal", "../outside.txt", 400), ("encoded traversal", "%2e%2e%2foutside.txt", 400),
                              ("dot file", ".hidden.txt", 400), ("Office lock file", "~$lock.xlsx", 400),
                              ("missing file", f"{E.prefix}nope.txt", 404), ("absolute path", "C:/Windows/win.ini", 400)]:
        q = name if name.startswith("%") else quote(name)
        r = T.get(f"/download?name={q}")
        R.check(f"download {label} -> {want}", r.status == want and b"outside, must never" not in r.body, r)
    if E.outside:
        R.check("file next to the workdir unchanged", E.outside.read_bytes() == outside_before)
    r = T.get(f"/download?name={quote(E.seed)}")
    R.check("positive control: download the seed file -> 200 with its bytes", r.status == 200 and r.body == b"seed\n", r)
    if E.self_hosted:
        blocked = f"{E.prefix}blocked-1.txt"
        r = T.upload(blocked, b"x")
        R.check("deny rule Write(vh-blocked*) -> upload 403, not created", r.status == 403 and not (E.workdir / blocked).exists(), r)
        r = T.get(f"/download?name={quote(E.prefix + 'private-notes.txt')}")
        R.check("deny rule Read(vh-private*) -> download 403", r.status == 403 and b"secret" not in r.body, r)


def _card_for_write(T: Target, E: Env, call_id: str, name: str) -> tuple[AskStream, dict | None]:
    E.stub.push(_tool_turn(call_id, "Write", {"file_path": name, "content": "k\n"}), {"text": "ok"})
    s = AskStream(T, f"Write {name}.")
    return s, s.wait_for("permission_request", 60)


def t_security_regressions(R: Results, T: Target, E: Env) -> None:
    R.test("security_regressions", "inputs that once slipped through are refused or ignored: malformed Content-Length, "
                                   "chunked bodies, a body behind a bad token, a bad request target, device names, "
                                   "deny-ruled names, and non-boolean answers")
    for value in ("1_0", "+5", "-1"):
        name = f"{E.prefix}cl-{value.strip('+-')}.txt"
        r = T.send("POST", "/upload", headers=T.auth({"X-Filename": name}), body=b"0123456789", content_length=value)
        R.check(f"Content-Length {value!r} -> 400", r.status == 400, r)
        if (E.workdir / name).exists():
            E.created.add(name)
    name = f"{E.prefix}chunked.txt"
    r = T.send("POST", "/upload", headers=T.auth({"X-Filename": name, "Transfer-Encoding": "chunked"}),
               body=b"a\r\n0123456789\r\n0\r\n\r\n")
    R.check("chunked upload -> 400, nothing stored", r.status == 400 and not (E.workdir / name).exists(), r)
    if (E.workdir / name).exists():
        E.created.add(name)
    r = T.send("POST", "/upload", headers={"X-Penna-Token": "A" * len(T.token), "X-Filename": f"{E.prefix}nobody.txt"},
               body=None, content_length=10 * 1024 * 1024, timeout=10)
    R.check("wrong token with a 10 MiB body that never arrives -> 403 without waiting for it", r.status == 403, r)
    r = T.send("GET", "//[", headers=T.auth())
    R.check("malformed request target -> 400, not 500", r.status == 400, r)
    if os.name == "nt":
        r = T.upload("COM¹.txt", b"x")
        R.check("upload 'COM¹.txt' -> 400 with the device-name message", r.status == 400, r)
    if not E.self_hosted:
        return
    r_missing = T.get(f"/download?name={quote(E.prefix + 'private-missing.txt')}")
    R.check("deny-ruled name that does not exist -> 403 like one that exists", r_missing.status == 403, r_missing)
    refused = f"{E.prefix}allow-string-false.txt"
    s, card = _card_for_write(T, E, "call_string_allow", refused)
    if R.check("card shown for the string-allow probe", card is not None, s.events[-3:]):
        T.post_json("/answer", {"id": card["tool_call_id"], "allow": "false"})
        s.wait_for("done", 60)
        R.check('{"allow": "false"} does not run the tool', not (E.workdir / refused).exists())
    if (E.workdir / refused).exists():
        E.created.add(refused)
    for label, always in (("false", False), ("the string 'false'", "false")):
        target = f"{E.prefix}always-{'bool' if always is False else 'string'}-false.txt"
        s, card = _card_for_write(T, E, f"call_always_{label[:3].strip()}_1", target)
        if R.check(f"card shown for always={label}", card is not None, s.events[-3:]):
            T.post_json("/answer", {"id": card["tool_call_id"], "allow": True, "always": always})
            s.wait_for("done", 60)
            E.created.add(target)
            s2, card2 = _card_for_write(T, E, f"call_always_{label[:3].strip()}_2", target)
            asked_again = card2 is not None
            if asked_again:
                T.post_json("/answer", {"id": card2["tool_call_id"], "allow": False})
            s2.wait_for("done", 60)
            R.check(f"after always={label} the same write asks again (nothing remembered)", asked_again,
                    "no permission_request: the grant was remembered")
    with E.stub.lock:
        E.stub.turns.clear()


def t_invariants(R: Results, T: Target, E: Env) -> None:
    R.test("post_burst_invariants", "after every test: the server is healthy, the workdir holds exactly the expected "
                                    "files, /files shows exactly the visible ones, no response was 500")
    r = T.get("/files")
    R.check("GET /files -> 200 (server healthy)", r.status == 200, r)
    listed = sorted(f["name"] for f in (r.json() or []) if isinstance(f, dict))
    on_disk = sorted(p.name for p in E.workdir.iterdir() if p.is_file())
    if E.self_hosted:
        R.check("workdir holds exactly the seeded and accepted files", set(on_disk) == E.created,
                {"unexpected": sorted(set(on_disk) - E.created), "missing": sorted(E.created - set(on_disk))})
        hidden = {".hidden.txt", "~$lock.xlsx", f"{E.prefix}private-notes.txt"}
        R.check("/files == visible files (no dot file, no ~$ lock file, no deny-ruled file)",
                listed == sorted(set(on_disk) - hidden), {"listed": listed})
    else:
        mine = sorted(n for n in on_disk if n.startswith(E.prefix))
        R.check("workdir holds exactly this run's accepted files", set(mine) == {n for n in E.created},
                {"unexpected": sorted(set(mine) - E.created), "missing": sorted(E.created - set(mine))})
        R.check("/files lists this run's files", all(n in listed for n in E.created if not n.startswith(".")))
    if E.self_hosted:   # never in attach mode: /stop would cancel a real user's run
        r = T.post_json("/stop", {})
        R.check("no run is left going (/stop -> stopped false)",
                r.status == 200 and (r.json() or {}).get("stopped") is False, r)
    R.check("no request of the whole run got 500 or a broken connection",
            not T.status_log.get(500) and not T.status_log.get(0), dict(T.status_log))
    if E.self_hosted:
        ev = E.main_session_events()
        per_call = collections.Counter(e.get("tool_call_id") for e in ev if e.get("type") == "tool_result")
        R.check("every tool call has at most one tool_result in the session log", all(v == 1 for v in per_call.values()),
                dict(per_call))


# ============================================================================ main

def default_python() -> Path:
    for cand in (REPO / ".venv" / "Scripts" / "python.exe", REPO / ".venv" / "bin" / "python"):
        if cand.is_file():
            return cand
    return Path(sys.executable)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", help="attach to a running penna web: http://127.0.0.1:<port>/?t=<token>")
    ap.add_argument("--workdir", help="attach mode: the folder that penna web serves (for file checks and teardown)")
    ap.add_argument("--python", default=str(default_python()), help="self-hosted: interpreter that has penna's deps")
    ap.add_argument("--penna-root", default=str(REPO / "src"), help="self-hosted: folder that contains the penna package")
    ap.add_argument("--concurrency", type=int, default=16, help="requests per burst")
    ap.add_argument("--start-timeout", type=float, default=90)
    ap.add_argument("--out", default=str(HERE.parent / "out" / "post_deploy_results.json"))
    ap.add_argument("--strict", action="store_true", help="also fail (exit 1) on the known findings that are still open")
    args = ap.parse_args(argv)
    if args.url and not args.workdir:
        ap.error("--url needs --workdir")
    E = Env(args)
    R = Results()
    try:
        T = E.setup()
    except BaseException:
        E.teardown()          # a half-done setup must not leave the stub, penna web or the temp dir behind
        raise
    t0 = time.time()
    teardown: dict = {}
    try:
        print(f"target: http://127.0.0.1:{T.port}/ ({'self-hosted, stub model' if E.self_hosted else 'attached'}); "
              f"workdir: {E.workdir}")
        t_auth(R, T, E)
        t_routes(R, T, E)
        t_race_upload(R, T, E, args.concurrency)
        if E.self_hosted:
            t_race_ask_and_answer(R, T, E, args.concurrency)
            t_stop(R, T, E)
            t_ask_user(R, T, E)
        else:
            why = "needs the scripted stub model; run without --url (self-hosted) for this test"
            for name in ("race_ask", "race_answer", "stop_cancels_card", "ask_user_answer_shape"):
                R.skip(name, "model-driven state machine test", why)
        t_edges(R, T, E)
        t_security_regressions(R, T, E)
        t_invariants(R, T, E)
    finally:
        teardown = E.teardown()
    summary = R.summary(strict=args.strict)
    out = {"mode": "self-hosted" if E.self_hosted else "attach", "port": T.port, "seconds": round(time.time() - t0, 1),
           "summary": summary, "teardown": teardown, "tests": R.tests,
           "penna_web_output_tail": "".join(E.out_lines)[-1500:] if summary["failed"] else ""}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    passed = summary["checks"] - summary["failed"] - summary["known_open"]
    open_note = f", {summary['known_open']} known finding(s) still open (listed below as KNOWN)" if summary["known_open"] else ""
    print(f"\n{passed}/{summary['checks']} checks passed{open_note}, {summary['skipped']} test(s) skipped; "
          f"teardown {teardown}; results: {args.out}")
    for f in summary["known_open_checks"]:
        print(f"KNOWN:  {f}")
    for f in summary["failed_checks"]:
        print(f"FAILED: {f}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
